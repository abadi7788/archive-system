"""Disposable PostgreSQL tests; all Google generation is mocked at the SDK edge."""
import asyncio
from datetime import timedelta
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import test_admin_audit_integration as fixtures


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), 'Disposable PostgreSQL required')
class AIPolicyIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.AdminAuditIntegrationTests.asyncSetUp(self)
        from app.models.ai_policy import AIPolicy
        from app.services.ai_budget import locked_policies
        async with self.Session() as db:
            installation, user = await locked_policies(db, self.admin)
            installation.daily_limit, installation.requests_used = 200, 0
            user.daily_limit = 20
            await db.commit()

    async def asyncTearDown(self):
        from app.models.ai_policy import AIPolicy
        async with self.Session() as db:
            row = await db.get(AIPolicy, 1)
            row.daily_limit, row.requests_used = 200, 0
            await db.commit()
        await fixtures.AdminAuditIntegrationTests.asyncTearDown(self)

    async def test_atomic_user_and_installation_budgets_reset_and_cannot_be_bypassed(self):
        from app.services.ai_budget import actor_scope, reserve_actor_attempt, AIUsageBlocked, locked_policies, today
        from app.models.ai_policy import AIPolicy, AIUserPolicy
        async with self.Session() as db:
            installation, user = await locked_policies(db, self.admin)
            installation.daily_limit, user.daily_limit = 5, 3
            await db.commit()
        async def attempt(actor):
            with actor_scope(actor.id):
                try:
                    await reserve_actor_attempt()
                    return 'ok'
                except AIUsageBlocked as error:
                    return error.code
        results = await asyncio.gather(*(attempt(self.admin) for _ in range(12)))
        self.assertEqual(results.count('ok'), 3)
        self.assertEqual(results.count('ai_user_limit'), 9)
        results = await asyncio.gather(*(attempt(self.viewer) for _ in range(6)))
        self.assertEqual(results.count('ok'), 2)
        self.assertEqual(results.count('ai_system_limit'), 4)
        async with self.Session() as db:
            installation = await db.get(AIPolicy, 1)
            self.assertEqual(installation.requests_used, 5)
            user = await db.get(AIUserPolicy, self.admin.id)
            installation.usage_day = user.usage_day = today() - timedelta(days=1)
            await db.commit()
        self.assertEqual(await attempt(self.admin), 'ok')
        async with self.Session() as db:
            self.assertEqual((await db.get(AIPolicy, 1)).requests_used, 1)
            self.assertEqual((await db.get(AIUserPolicy, self.admin.id)).requests_used, 1)

    async def test_policy_endpoints_are_admin_only_validated_and_audited(self):
        from app.models.audit_log import AuditLog
        from sqlalchemy import select
        path = '/api/v1/admin/ai-policy'
        self.assertEqual((await self.client.get(path, headers=self.viewer_headers)).status_code, 403)
        self.assertEqual((await self.client.patch(path, headers=self.viewer_headers, json={'daily_limit': 99})).status_code, 403)
        self.assertEqual((await self.client.patch(path, headers=self.headers, json={'daily_limit': -1})).status_code, 422)
        self.assertEqual((await self.client.patch(path, headers=self.headers, json={'daily_limit': 10})).status_code, 200)
        response = await self.client.patch(path + '/' + str(self.viewer.id), headers=self.headers,
            json={'daily_limit': 2, 'allow_system': True, 'enabled': False})
        self.assertEqual(response.status_code, 200, response.text)
        own = await self.client.get('/api/v1/ai/usage', headers=self.viewer_headers)
        self.assertEqual(own.json()['daily_limit'], 2)
        self.assertFalse(own.json()['enabled'])
        self.assertTrue(own.json()['allow_system'])
        self.assertNotIn('username', own.json())
        listing = await self.client.get(path, headers=self.headers)
        self.assertIn(str(self.viewer.id), [row['id'] for row in listing.json()['users']])
        self.assertNotIn('encrypted', listing.text)
        async with self.Session() as db:
            events = (await db.scalars(select(AuditLog.action).where(AuditLog.actor_id == self.admin.id))).all()
            self.assertIn('ai_policy.updated', events)
            self.assertIn('ai_user_policy.updated', events)

    async def test_system_permission_and_limits_prevent_any_cloud_generation(self):
        from app.services.gemini_service import GeminiOCRService
        from app.services.ai_budget import actor_scope, AIUsageBlocked
        async def ask():
            with actor_scope(self.viewer.id):
                return await GeminiOCRService().ask_document('Question', 'text', system_keys=[('primary', 'fake')])
        with patch('app.services.gemini_service.genai.Client') as client:
            with self.assertRaises(AIUsageBlocked) as error:
                await ask()
            self.assertEqual(error.exception.code, 'ai_system_denied')
            client.assert_not_called()
        await self.client.patch('/api/v1/admin/ai-policy/' + str(self.viewer.id), headers=self.headers, json={'allow_system': True, 'daily_limit': 0})
        with patch('app.services.gemini_service.genai.Client') as client:
            with self.assertRaises(AIUsageBlocked) as error:
                await ask()
            self.assertEqual(error.exception.code, 'ai_user_limit')
            client.assert_not_called()

    async def test_quota_stops_key_rotation_but_invalid_key_can_failover_and_every_attempt_counts(self):
        from app.services.gemini_service import GeminiOCRService, AllGeminiKeysExhausted
        from app.services.ai_budget import actor_scope
        from app.models.ai_policy import AIUserPolicy
        from app.core.security import encrypt_secret
        class Quota(Exception):
            code = 429
        keys = [('primary', 'main-' + self.prefix), ('backup', 'backup-' + self.prefix)]
        generate = AsyncMock(side_effect=Quota('daily quota'))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client):
            with actor_scope(self.admin.id), self.assertRaises(AllGeminiKeysExhausted):
                await GeminiOCRService().ask_document('question', 'text', system_keys=keys)
        self.assertEqual(generate.await_count, 1)
        generate.reset_mock(side_effect=True)
        class Invalid(Exception):
            code = 400
        generate.side_effect = [Invalid('API key not valid'), SimpleNamespace(text='Answer')]
        with patch('app.services.gemini_service.genai.Client', return_value=client):
            with actor_scope(self.admin.id):
                answer = await GeminiOCRService().ask_document('question', 'text', system_keys=keys)
        self.assertEqual(answer['answer'], 'Answer')
        self.assertEqual(generate.await_count, 2)
        async with self.Session() as db:
            self.assertEqual((await db.get(AIUserPolicy, self.admin.id)).requests_used, 3)

    async def test_model_fallback_reserves_each_attempt_and_stops_at_user_limit(self):
        from app.services.gemini_service import GeminiOCRService
        from app.services.ai_budget import actor_scope, AIUsageBlocked
        from app.models.ai_policy import AIUserPolicy
        await self.client.patch('/api/v1/admin/ai-policy/' + str(self.admin.id), headers=self.headers, json={'daily_limit': 1})
        class Missing(Exception):
            code = 404
        generate = AsyncMock(side_effect=Missing('model not found'))
        pager = SimpleNamespace(page=[SimpleNamespace(name='models/gemini-2.5-flash', supported_actions=['generateContent'])], config={})
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate, list=AsyncMock(return_value=pager)), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client):
            with actor_scope(self.admin.id), self.assertRaises(AIUsageBlocked) as error:
                await GeminiOCRService('missing-model').ask_document('Question', 'text', system_keys=[('primary', 'fake-key')])
        self.assertEqual(error.exception.code, 'ai_user_limit')
        self.assertEqual(generate.await_count, 1)

    async def test_analysis_cache_serializes_reuses_and_invalidates_without_touching_index(self):
        from app.models.document import Document
        from app.services.gemini_service import GeminiOCRService
        async with self.Session() as db:
            doc = Document(user_id=self.admin.id, file_name='Cache.txt', file_path='analysis-cache/' + self.prefix,
                           mime_type='text/plain', file_size=50, extracted_text='Original text', processing_status='completed')
            db.add(doc); await db.commit()
        result = {'summary': 'A saved summary', 'classification': 'report', 'keywords': ['saved'], 'analyzed_characters': 13}
        path = '/api/v1/documents/' + str(doc.id) + '/analyze'
        with patch.object(GeminiOCRService, 'analyze_document', AsyncMock(return_value=result)) as provider:
            responses = await asyncio.gather(*(self.client.post(path, headers=self.headers) for _ in range(4)))
            self.assertTrue(all(response.status_code in {200, 409} for response in responses), [r.text for r in responses])
            self.assertEqual(provider.await_count, 1)
            self.assertEqual(sum(r.status_code == 200 and not r.json()['cached'] for r in responses), 1)
            cached = await self.client.post(path, headers=self.headers)
            self.assertTrue(cached.json()['cached'])
            self.assertEqual(provider.await_count, 1)
            response = await self.client.post(path, headers=self.headers, json={'force': True})
            self.assertFalse(response.json()['cached'])
            self.assertEqual(provider.await_count, 2)
            async with self.Session() as db:
                saved = await db.get(Document, doc.id)
                saved.extracted_text = 'New local text'
                await db.commit()
            await self.client.post(path, headers=self.headers)
            self.assertEqual(provider.await_count, 3)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertEqual(saved.processing_status, 'completed')
            self.assertEqual(saved.extracted_text, 'New local text')
        response = await self.client.post(path, headers=self.viewer_headers)
        self.assertEqual(response.status_code, 403)

    async def test_chat_enforces_server_allowance_and_preserves_local_search(self):
        from app.models.document import Document
        async with self.Session() as db:
            doc = Document(user_id=self.viewer.id, file_name='quota-readable.txt', file_path='quota-readable/' + self.prefix,
                           mime_type='text/plain', file_size=10, extracted_text='Independent searchable local text', processing_status='completed')
            db.add(doc); await db.commit()
        path = '/api/v1/documents/' + str(doc.id) + '/chat'
        request = {'question': 'What text is available?'}
        response = await self.client.post(path, headers=self.viewer_headers, json=request)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['code'], 'ai_system_denied')
        await self.client.patch('/api/v1/admin/ai-policy/' + str(self.viewer.id), headers=self.headers, json={'allow_system': True, 'daily_limit': 1})
        generate = AsyncMock(return_value=SimpleNamespace(text='Grounded answer'))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
        with patch('app.services.gemini_service.load_active_db_gemini_keys', AsyncMock(return_value=[('db-primary', 'fake-api-key-' + self.prefix)])), patch('app.services.gemini_service.genai.Client', return_value=client):
            response = await self.client.post(path, headers=self.viewer_headers, json=request)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn('processed_by_key', response.json())
            response = await self.client.post(path, headers=self.viewer_headers, json=request)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json()['detail']['code'], 'ai_user_limit')
        self.assertEqual(generate.await_count, 1)
        response = await self.client.get('/api/v1/search', headers=self.viewer_headers, params={'q': 'Independent'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(doc.id), [row['id'] for row in response.json()])

    async def test_personal_key_works_without_system_permission_but_cannot_failover_to_system(self):
        from app.services.gemini_service import GeminiOCRService, AllGeminiKeysExhausted
        from app.services.ai_budget import actor_scope
        from app.core.security import encrypt_secret
        generate = AsyncMock(return_value=SimpleNamespace(text='Personal answer'))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client):
            with actor_scope(self.viewer.id):
                result = await GeminiOCRService().ask_document('Question', 'text', user_key_encrypted=encrypt_secret('personal-' + self.prefix), system_keys=[('primary', 'must-not-use')])
            self.assertEqual(result['answer'], 'Personal answer')
            class Invalid(Exception):
                code = 400
            generate.reset_mock(side_effect=True)
            generate.side_effect = Invalid('API key not valid')
            with actor_scope(self.viewer.id), self.assertRaises(AllGeminiKeysExhausted):
                await GeminiOCRService().ask_document('Question', 'text', user_key_encrypted=encrypt_secret('personal-' + self.prefix), system_keys=[('primary', 'must-not-use')])
            self.assertEqual(generate.await_count, 1)

    async def test_policy_migration_is_idempotent_and_edits_do_not_reset_spent_allowance(self):
        from pathlib import Path
        from sqlalchemy import text
        from app.services.ai_budget import reserve_actor_attempt, actor_scope
        sql = (Path(__file__).resolve().parents[1] / 'migrations/012_ai_policy.sql').read_text()
        async with self.Session() as db:
            # asyncpg allows one SQL command per prepared statement.
            for _ in range(2):
                for statement in sql.split(';'):
                    if statement.strip():
                        await db.execute(text(statement))
            await db.commit()
        with actor_scope(self.admin.id):
            await reserve_actor_attempt()
        path = '/api/v1/admin/ai-policy/' + str(self.admin.id)
        await self.client.patch(path, headers=self.headers, json={'enabled': False, 'daily_limit': 0})
        await self.client.patch(path, headers=self.headers, json={'enabled': True, 'daily_limit': 10})
        response = await self.client.get('/api/v1/ai/usage', headers=self.headers)
        self.assertEqual(response.json()['requests_today'], 1)
        self.assertEqual(response.json()['system']['requests_today'], 1)
