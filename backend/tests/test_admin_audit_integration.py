"""Opt-in PostgreSQL integration tests. Never point these at a production database.

Set DATABASE_URL and TEST_DATABASE_URL to the same disposable database ending in
_test, set normal application secrets, install httpx, and run unittest discovery.
Provider responses are mocked: no real Gemini credentials or charges are needed.
"""
import asyncio
import os
import uuid
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ENABLED = bool(os.environ.get('TEST_DATABASE_URL'))


@unittest.skipUnless(ENABLED, 'Requires an explicitly configured disposable PostgreSQL database')
class AdminAuditIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from sqlalchemy.engine import make_url
        from app.core.config import settings
        assert settings.sqlalchemy_database_url == os.environ['TEST_DATABASE_URL']
        assert make_url(settings.sqlalchemy_database_url).database.endswith('_test'), 'Refusing non-test database'
        from app.db import engine, SessionLocal
        from app.models import Base
        from app.models.user import User, UserRole
        from app.core.security import hash_password, create_access_token
        from app.main import app
        import httpx
        self.engine = engine
        self.Session = SessionLocal
        self.prefix = uuid.uuid4().hex
        self.password = 'Example-test-Password42'
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            self.admin = User(username='admin_' + self.prefix, full_name='Test administrator', password_hash=hash_password(self.password), role=UserRole.ADMIN)
            self.viewer = User(username='viewer_' + self.prefix, password_hash=hash_password(self.password), role=UserRole.VIEWER)
            db.add_all([self.admin, self.viewer])
            await db.commit()
        self.headers = {'Authorization': 'Bearer ' + create_access_token(str(self.admin.id))}
        self.viewer_headers = {'Authorization': 'Bearer ' + create_access_token(str(self.viewer.id))}
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('192.0.2.20', 45678)), base_url='http://test')

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def test_login_failure_success_logout_and_audit_filters(self):
        username = self.admin.username
        response = await self.client.post('/api/v1/auth/login', data={'username': username, 'password': 'wrong'})
        self.assertEqual(response.status_code, 401)
        response = await self.client.post('/api/v1/auth/login', data={'username': username, 'password': self.password})
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post('/api/v1/auth/logout', headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get('/api/v1/audit', params={'employee': 'Test administrator', 'action': 'auth.', 'from_date': datetime.now(timezone.utc).date().isoformat()}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        events = response.json()
        self.assertTrue({'auth.login_failed', 'auth.login', 'auth.logout'}.issubset({event['action'] for event in events}))
        for event in events:
            self.assertEqual(event['ip_address'], '192.0.2.20')
            self.assertEqual(event['actor_name'], 'Test administrator')
            self.assertNotIn(self.password, str(event))
        self.assertEqual((await self.client.get('/api/v1/audit', headers=self.viewer_headers)).status_code, 403)
        self.assertEqual((await self.client.get('/api/v1/audit', params={'from_date': '2026-12-01', 'to_date': '2026-01-01'}, headers=self.headers)).status_code, 422)

    async def test_key_crud_masking_authorization_and_concurrent_reservations(self):
        from app.services.gemini_usage import reserve_request
        key = 'test-secret-' + self.prefix
        response = await self.client.post('/api/v1/admin/gemini-keys', json={'label': self.prefix, 'api_key': key, 'daily_limit': 3}, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.text)
        key_id = response.json()['id']
        results = await asyncio.gather(*(reserve_request(key) for _ in range(12)))
        self.assertEqual(sum(results), 3, 'Concurrent callers must not overspend the shared budget')
        response = await self.client.get('/api/v1/admin/gemini-keys', headers=self.headers)
        self.assertNotIn(key, response.text)
        row = next(row for row in response.json() if row['id'] == key_id)
        self.assertEqual(row['requests_today'], 3)
        self.assertEqual(row['remaining_estimate'], 0)
        self.assertEqual(row['status'], 'limited')
        response = await self.client.patch('/api/v1/admin/gemini-keys/' + key_id, json={'daily_limit': 5, 'is_active': False}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get('/api/v1/admin/gemini-keys', headers=self.headers)
        self.assertEqual(next(row for row in response.json() if row['id'] == key_id)['status'], 'disabled')
        self.assertEqual((await self.client.post('/api/v1/admin/gemini-keys', json={'label': 'Denied', 'api_key': key}, headers=self.viewer_headers)).status_code, 403)
        response = await self.client.delete('/api/v1/admin/gemini-keys/' + key_id, headers=self.headers)
        self.assertEqual(response.status_code, 200)

    async def test_daily_reset_and_budget_failover(self):
        from app.core.security import encrypt_secret
        from app.services.gemini_usage import locked_usage, reserve_request, usage_snapshot
        from app.services.gemini_service import GeminiOCRService
        from app.models.system_api_key import SystemAPIKey
        from sqlalchemy import func, select
        personal = 'personal-' + self.prefix
        fallback = 'fallback-' + self.prefix
        async with self.Session() as db:
            usage = await locked_usage(db, personal)
            usage.daily_limit = 1
            usage.requests_used = 1
            usage.usage_day = datetime.now(timezone.utc).date() - timedelta(days=1)
            usage.quota_exhausted = True
            await db.commit()
        self.assertTrue(await reserve_request(personal), 'UTC day rollover must clear yesterday’s counters and quota flag')
        self.assertFalse(await reserve_request(personal))
        async with self.Session() as db:
            priority = int(await db.scalar(select(func.max(SystemAPIKey.priority))) or 0) + 1
            db.add(SystemAPIKey(label=self.prefix, key_encrypted=encrypt_secret(fallback), priority=priority, is_active=True))
            await db.commit()
        calls = []
        def client(api_key, **kwargs):
            calls.append(api_key)
            return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(return_value=SimpleNamespace(text='An answer'))), aclose=AsyncMock()))
        # Load only our database key, but leave real SQL budget accounting enabled.
        with patch('app.services.gemini_service.load_active_db_gemini_keys', AsyncMock(return_value=[('db-test', fallback)])), patch('app.services.gemini_service.genai.Client', side_effect=client):
            result = await GeminiOCRService().ask_document('Question', 'Document text', user_key_encrypted=encrypt_secret(personal))
        self.assertEqual(calls, [fallback])
        self.assertEqual(result['processed_by_key'], 'db-test')
        async with self.Session() as db:
            self.assertEqual((await usage_snapshot(db, fallback))['requests_today'], 1)

    async def test_user_key_and_print_permission_and_password_audit(self):
        from app.models.document import Document
        from app.core.security import decrypt_secret
        key = 'personal-test-' + self.prefix
        response = await self.client.patch('/api/v1/users/' + str(self.viewer.id), json={'gemini_api_key': key, 'can_print': False}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(key, response.text)
        async with self.Session() as db:
            from app.models.user import User
            self.viewer = await db.get(User, self.viewer.id)
            self.assertEqual(decrypt_secret(self.viewer.gemini_key_encrypted), key)
            doc = Document(user_id=self.viewer.id, file_name='Test.pdf', file_path='test/' + self.prefix, mime_type='application/pdf', file_size=10, processing_status='completed')
            db.add(doc)
            await db.commit()
        path = '/api/v1/documents/' + str(doc.id) + '/print'
        self.assertEqual((await self.client.post(path, headers=self.viewer_headers)).status_code, 403)
        self.assertEqual((await self.client.post(path, headers=self.headers)).status_code, 200)
        response = await self.client.post('/api/v1/auth/change-password', json={'current_password': self.password, 'new_password': self.password + 'Changed'}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get('/api/v1/audit', params={'action': 'document.print_requested'}, headers=self.headers)
        self.assertTrue(any(row['resource_id'] == str(doc.id) for row in response.json()))
        response = await self.client.patch('/api/v1/users/' + str(self.viewer.id), json={'gemini_api_key': ''}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        async with self.Session() as db:
            from app.models.user import User
            self.viewer = await db.get(User, self.viewer.id)
            self.assertIsNone(self.viewer.gemini_key_encrypted)

    async def test_quota_response_switches_keys_and_marks_provider_limit(self):
        from app.services.gemini_service import GeminiOCRService
        from app.services.gemini_usage import usage_snapshot
        first, second = 'quota-first-' + self.prefix, 'quota-second-' + self.prefix
        calls = []
        def client(api_key, **kwargs):
            async def generate(**kwargs):
                calls.append(api_key)
                if api_key == first:
                    raise RuntimeError('429 RESOURCE_EXHAUSTED')
                return SimpleNamespace(text='{"extracted_text":"Verified text"}')
            return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
        with patch('app.services.gemini_service.load_active_db_gemini_keys', AsyncMock(return_value=[('first', first), ('second', second)])), patch('app.services.gemini_service.genai.Client', side_effect=client):
            result = await GeminiOCRService().extract(b'fake-image', 'image/png')
        self.assertEqual(result['extracted_text'], 'Verified text')
        self.assertEqual(calls, [first, second])
        async with self.Session() as db:
            state = await usage_snapshot(db, first)
            self.assertEqual(state['status'], 'limited')
            self.assertEqual(state['requests_today'], 1)

    async def test_ocr_job_lock_prevents_duplicate_processing(self):
        from app.models.document import Document
        from app.api.documents import run_ocr_background
        async with self.Session() as db:
            doc = Document(user_id=self.admin.id, file_name='Queued.png', file_path='test-queued/' + self.prefix,
                           mime_type='image/png', file_size=10, processing_status='queued')
            db.add(doc)
            await db.commit()
        async def extraction(*args, **kwargs):
            await asyncio.sleep(0.05)
            return {'text': 'Indexed exactly once', 'method': 'local-image-ocr', 'pages': 1, 'ocr_pages': 1}
        provider = AsyncMock(side_effect=extraction)
        with patch('app.api.documents.extract_document_text', provider), patch('app.api.documents.get_storage', return_value=SimpleNamespace(get=AsyncMock(return_value=b'image'))):
            await asyncio.gather(*(run_ocr_background(doc.id, doc.file_path, doc.mime_type) for _ in range(3)))
        self.assertEqual(provider.await_count, 1)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertEqual(saved.processing_status, 'completed')
            self.assertEqual(saved.extracted_text, 'Indexed exactly once')

    async def test_safe_change_details_and_folder_mutation_fallback(self):
        from app.models.folder import Folder
        response = await self.client.patch('/api/v1/users/' + str(self.viewer.id), json={'full_name': 'Changed display name', 'can_print': True}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get('/api/v1/audit', params={'action': 'user.updated'}, headers=self.headers)
        event = next(item for item in response.json() if item['resource_id'] == str(self.viewer.id))
        self.assertTrue(event['detail']['changes'])
        self.assertIn('can_print', str(event['detail']))
        self.assertNotIn(self.password, str(event['detail']))
        response = await self.client.post('/api/v1/folders', json={'name': 'Audit folder ' + self.prefix}, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.text)
        events = (await self.client.get('/api/v1/audit', headers=self.headers)).json()
        self.assertTrue(any('Audit folder ' + self.prefix in str(item['detail']) for item in events))


    async def test_validation_never_echoes_submitted_secrets(self):
        secret = 'short-secret'
        response = await self.client.post('/api/v1/admin/gemini-keys', json={'label': 'Invalid', 'api_key': secret}, headers=self.headers)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(secret, response.text)
        self.assertNotIn('input', response.json()['detail'][0])

    async def test_automatic_retry_recovers_queued_and_abandoned_processing_jobs(self):
        from app.models.document import Document
        from app.services.ocr_retry import retry_pending_batch
        from app.core.config import settings
        from app.services.local_ocr import LocalExtractionError
        from app.api.documents import run_ocr_background
        for initial_status in ['queued', 'processing']:
            async with self.Session() as db:
                doc = Document(user_id=self.admin.id, file_name='Retry.png', file_path=f'retry/{self.prefix}/{initial_status}',
                               mime_type='image/png', file_size=10, processing_status=initial_status)
                db.add(doc)
                await db.commit()
            cursor_before = uuid.UUID(int=doc.id.int - 1)
            provider = AsyncMock(side_effect=[LocalExtractionError('ocr_dependency_unavailable'), LocalExtractionError('ocr_dependency_unavailable'), {'text': 'Automatically indexed', 'method': 'local-image-ocr', 'pages': 1, 'ocr_pages': 1}])
            with patch.object(settings, 'ocr_retry_batch_size', 1), patch('app.api.documents.extract_document_text', provider), patch('app.api.documents.get_storage', return_value=SimpleNamespace(get=AsyncMock(return_value=b'image'))):
                for expected in ['queued', 'queued', 'completed']:
                    cursor, acquired = await retry_pending_batch(cursor_before)
                    self.assertTrue(acquired)
                    self.assertEqual(cursor, doc.id)
                    async with self.Session() as db:
                        self.assertEqual((await db.get(Document, doc.id)).processing_status, expected)
                # A completed job is not indexed twice, even when an upload task races the worker.
                await run_ocr_background(doc.id, doc.file_path, doc.mime_type)
                self.assertEqual(provider.await_count, 3)
            async with self.Session() as db:
                saved = await db.get(Document, doc.id)
                self.assertEqual(saved.extracted_text, 'Automatically indexed')
                self.assertIsNone(saved.processing_error)

    async def test_gemini_key_changes_wake_automatic_indexing_after_commit(self):
        from app.models.system_api_key import SystemAPIKey
        async def confirm_committed():
            async with self.Session() as db:
                from sqlalchemy import select
                self.assertIsNotNone(await db.scalar(select(SystemAPIKey).where(SystemAPIKey.label == 'Wake ' + self.prefix)))
        # A synchronous notifier can only run after the request has committed.
        with patch('app.api.admin.request_ocr_retry') as wake:
            response = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                                             json={'label': 'Wake ' + self.prefix, 'api_key': 'AIzaTestWakeKey_' + self.prefix, 'daily_limit': 20})
            self.assertEqual(response.status_code, 201, response.text)
            wake.assert_called_once()
            await confirm_committed()
            response = await self.client.patch('/api/v1/admin/gemini-keys/' + response.json()['id'], headers=self.headers, json={'daily_limit': 40})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(wake.call_count, 2)

    async def test_health_reports_running_revision_without_cache(self):
        from app.core.config import settings
        with patch.object(settings, 'app_revision', 'a' * 40):
            for path in ['/health', '/api/v1/health']:
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'status': 'ok', 'revision': 'a' * 40})
                self.assertIn('no-store', response.headers['cache-control'])

    async def test_temporary_rate_limit_expires_without_waiting_for_utc_midnight(self):
        from app.services.gemini_usage import mark_exhausted, reserve_request, locked_usage, usage_snapshot
        value = 'cooldown-' + self.prefix
        await mark_exhausted(value, 30)
        self.assertFalse(await reserve_request(value))
        async with self.Session() as db:
            state = await usage_snapshot(db, value)
            self.assertEqual(state['reason'], 'rate_limited')
            self.assertIsNotNone(state['retry_at'])
            row = await locked_usage(db, value)
            self.assertFalse(row.quota_exhausted, 'Minute limits must not become day-long bans')
            row.retry_after = datetime.now(timezone.utc) - timedelta(seconds=1)
            await db.commit()
        self.assertTrue(await reserve_request(value))
        await mark_exhausted(value, daily=True)
        self.assertFalse(await reserve_request(value))
        async with self.Session() as db:
            self.assertEqual((await usage_snapshot(db, value))['reason'], 'provider_daily_limit')

    async def test_stored_key_probe_masks_errors_respects_budget_and_wakes_jobs(self):
        from app.services.gemini_usage import usage_snapshot
        secret = 'AIzaProbe_' + self.prefix
        created = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers, json={'label': self.prefix, 'api_key': secret, 'daily_limit': 2})
        path = '/api/v1/admin/gemini-keys/' + created.json()['id'] + '/test'
        self.assertEqual((await self.client.post(path, headers=self.viewer_headers)).status_code, 403)
        failure = RuntimeError('API_KEY_INVALID with private credential ' + secret)
        failure.code = 400
        provider = AsyncMock(side_effect=[failure, SimpleNamespace(text='OK')])
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=provider), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), patch('app.api.admin.request_ocr_retry') as wake:
            result = await self.client.post(path, headers=self.headers)
            self.assertEqual(result.json()['code'], 'invalid_key')
            self.assertNotIn(secret, result.text)
            self.assertNotIn('private credential', result.text)
            wake.assert_not_called()
            result = await self.client.post(path, headers=self.headers)
            self.assertTrue(result.json()['ok'])
            wake.assert_called_once()
            result = await self.client.post(path, headers=self.headers)
            self.assertEqual(result.json()['code'], 'daily_limit')
            self.assertEqual(provider.await_count, 2)
        async with self.Session() as db:
            state = await usage_snapshot(db, secret)
            self.assertEqual(state['requests_today'], 2)
            self.assertEqual(state['reason'], 'daily_limit')

    async def test_system_primary_order_is_saved_without_exposing_keys(self):
        from app.models.system_api_key import SystemAPIKey
        from sqlalchemy import select
        ids = []
        for name in ['first', 'second']:
            response = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                json={'label': name + self.prefix, 'api_key': name + '-primary-' + self.prefix})
            self.assertEqual(response.status_code, 201, response.text)
            ids.append(response.json()['id'])
        result = await self.client.patch('/api/v1/admin/gemini-keys/' + ids[1], headers=self.headers, json={'make_primary': True})
        self.assertEqual(result.status_code, 200, result.text)
        async with self.Session() as db:
            first = await db.scalar(select(SystemAPIKey).order_by(SystemAPIKey.priority))
            self.assertEqual(str(first.id), ids[1])
        result = await self.client.get('/api/v1/admin/gemini-keys', headers=self.headers)
        self.assertEqual(result.json()[0]['id'], ids[1])
        self.assertNotIn('second-primary-' + self.prefix, result.text)

    async def test_image_and_pdf_uploads_are_automatically_indexed_without_gemini(self):
        import base64, io, json
        from reportlab.pdfgen import canvas
        from app.models.document import Document
        payload = io.BytesIO()
        pdf = canvas.Canvas(payload); pdf.drawString(20, 100, 'PDF OCR test'); pdf.save()
        from app.services.gemini_service import PROBE_IMAGE
        png = PROBE_IMAGE
        provider = AsyncMock(return_value={'text': 'Verified OCR ' + self.prefix, 'method': 'local-image-ocr', 'pages': 1, 'ocr_pages': 1})
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=provider), aclose=AsyncMock()))
        key = 'OCR-provider-' + self.prefix
        with patch('app.api.documents.extract_document_text', provider), patch('app.services.gemini_service.genai.Client', side_effect=AssertionError('Local indexing must not use Gemini')):
            for index, (name, mime, content) in enumerate([('image.png', 'image/png', png), ('document.pdf', 'application/pdf', payload.getvalue())]):
                if index == 0:
                    response = await self.client.post('/api/v1/documents/upload', headers=self.headers, files={'file': (self.prefix + name, content, mime)})
                    self.assertEqual(response.status_code, 201, response.text)
                else:
                    session = await self.client.post('/api/v1/uploads', headers=self.headers, json={'file_name': self.prefix + name, 'file_size': len(content)})
                    uid = session.json()['id']
                    await self.client.put(f'/api/v1/uploads/{uid}?offset=0', headers=self.headers, content=content)
                    response = await self.client.post(f'/api/v1/uploads/{uid}/complete', headers=self.headers)
                    self.assertEqual(response.status_code, 200, response.text)
                async with self.Session() as db:
                    saved = await db.get(Document, uuid.UUID(response.json()['id']))
                    self.assertEqual(saved.processing_status, 'completed')
                    self.assertEqual(saved.extracted_text, 'Verified OCR ' + self.prefix)
                    self.assertIsNone(saved.processing_error)
        self.assertEqual(provider.await_count, 2)

    async def test_indexing_reasons_and_counts_are_safe_and_admin_only(self):
        from app.models.document import Document
        secret = 'provider-raw-secret-' + self.prefix
        async with self.Session() as db:
            for reason in ['missing_key', 'rate_limited', 'invalid_key', secret]:
                db.add(Document(user_id=self.admin.id, file_name=reason[:15] + self.prefix + '.png',
                    file_path=self.prefix + '/' + reason, mime_type='image/png', file_size=5, processing_status='queued', processing_error=reason))
            await db.commit()
        result = await self.client.get('/api/v1/admin/gemini-status', headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertGreaterEqual(result.json()['reasons']['missing_key'], 1)
        self.assertNotIn(secret, result.text)
        self.assertEqual((await self.client.get('/api/v1/admin/gemini-status', headers=self.viewer_headers)).status_code, 403)
        search = await self.client.get('/api/v1/search', headers=self.headers, params={'q': self.prefix})
        self.assertNotIn(secret, search.text)
        self.assertIn('"indexing_reason":"missing_key"', search.text)

    async def test_startup_recovers_legacy_all_day_flags_without_resetting_new_daily_limits(self):
        from app.services.gemini_usage import locked_usage
        from app.main import app
        legacy_key, daily_key = 'legacy-' + self.prefix, 'daily-' + self.prefix
        async with self.Session() as db:
            legacy = await locked_usage(db, legacy_key)
            legacy.quota_exhausted = True
            legacy.last_error_code = None
            daily = await locked_usage(db, daily_key)
            daily.quota_exhausted = True
            daily.last_error_code = 'provider_daily_limit'
            await db.commit()
        # No real retry/provider activity during the startup/migration check.
        with patch('app.services.ocr_retry.retry_queued_documents', AsyncMock()):
            for _ in range(2):
                async with app.router.lifespan_context(app):
                    async with self.Session() as db:
                        legacy = await locked_usage(db, legacy_key)
                        daily = await locked_usage(db, daily_key)
                        self.assertFalse(legacy.quota_exhausted)
                        self.assertEqual(legacy.last_error_code, 'rate_limited')
                        self.assertIsNotNone(legacy.retry_after)
                        self.assertTrue(daily.quota_exhausted)
                        self.assertEqual(daily.last_error_code, 'provider_daily_limit')

    async def test_model_discovery_probe_persists_selection_and_wakes_queue(self):
        from app.services.gemini_usage import usage_snapshot
        from app.services.gemini_service import GeminiOCRService
        secret = 'AIzaModel_' + self.prefix
        created = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                                         json={'label': self.prefix, 'api_key': secret, 'daily_limit': 4})
        error = RuntimeError('model not found private provider payload ' + secret)
        error.code = 404
        provider = AsyncMock(side_effect=[error, SimpleNamespace(text='OK'), SimpleNamespace(text='Answer')])
        listing = AsyncMock(return_value=SimpleNamespace(page=[SimpleNamespace(name='models/gemini-2.0-flash', supported_actions=['generateContent'])], config={}))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=provider, list=listing), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), patch('app.api.admin.request_ocr_retry') as wake:
            result = await self.client.post('/api/v1/admin/gemini-keys/' + created.json()['id'] + '/test', headers=self.headers)
            self.assertTrue(result.json()['ok'], result.text)
            self.assertEqual(result.json()['model'], 'gemini-2.0-flash')
            self.assertNotIn(secret, result.text)
            wake.assert_called_once()
            with patch('app.services.gemini_service.load_active_db_gemini_keys', AsyncMock(return_value=[('test', secret)])):
                answer = await GeminiOCRService().ask_document('Question?', 'Answer here')
                self.assertEqual(answer['answer'], 'Answer')
        self.assertEqual(provider.call_args.kwargs['model'], 'gemini-2.0-flash')
        listing.assert_awaited_once()
        self.assertEqual(client.aio.aclose.await_count, 2)
        async with self.Session() as db:
            snapshot = await usage_snapshot(db, secret)
            self.assertEqual(snapshot['requests_today'], 3)
            self.assertEqual(snapshot['resolved_model'], 'gemini-2.0-flash')
        rows = (await self.client.get('/api/v1/admin/gemini-keys', headers=self.headers)).json()
        row = next(row for row in rows if row['id'] == created.json()['id'])
        self.assertEqual(row['resolved_model'], 'gemini-2.0-flash')

    async def test_model_fallback_cannot_bypass_local_daily_budget(self):
        secret = 'AIzaModelLimit_' + self.prefix
        created = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                                         json={'label': self.prefix, 'api_key': secret, 'daily_limit': 1})
        error = RuntimeError('model not found')
        error.code = 404
        provider = AsyncMock(side_effect=error)
        listing = AsyncMock(return_value=SimpleNamespace(page=[SimpleNamespace(name='models/gemini-2.0-flash', supported_actions=['generateContent'])], config={}))
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=provider, list=listing), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), patch('app.api.admin.request_ocr_retry') as wake:
            result = await self.client.post('/api/v1/admin/gemini-keys/' + created.json()['id'] + '/test', headers=self.headers)
        self.assertEqual(result.json()['code'], 'daily_limit')
        provider.assert_awaited_once()
        wake.assert_not_called()

    async def test_safe_probe_diagnostics_persist_clear_and_stay_admin_only(self):
        from google.genai.errors import ClientError
        from app.models.audit_log import AuditLog
        from app.services.gemini_usage import locked_usage, usage_snapshot
        from sqlalchemy import select
        secret = 'AIzaDiagnostic_' + self.prefix
        created = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                                         json={'label': self.prefix, 'api_key': secret, 'daily_limit': 5})
        key_id = created.json()['id']
        path = '/api/v1/admin/gemini-keys/' + key_id + '/test'
        # Emulate an old blanket-403 permanent flag. An explicit new probe must
        # replace it with the current classification, without resetting counters.
        async with self.Session() as db:
            row = await locked_usage(db, secret)
            row.provider_disabled = True
            row.last_error_code = 'invalid_key'
            await db.commit()
        error = ClientError(403, {'error': {'status': 'PERMISSION_DENIED', 'message': 'private ' + secret,
                                           'details': [{'reason': 'SERVICE_DISABLED', 'metadata': {'key': secret}}]}})
        generate = AsyncMock(side_effect=[error, SimpleNamespace(text='OK')])
        client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), patch('app.api.admin.request_ocr_retry') as wake:
            self.assertEqual((await self.client.post(path, headers=self.viewer_headers)).status_code, 403)
            generate.assert_not_awaited()
            result = await self.client.post(path, headers=self.headers)
            diagnostic = result.json()['diagnostic']
            self.assertEqual(diagnostic, {'reason': 'api_disabled', 'http_status': 403, 'provider_status': 'PERMISSION_DENIED', 'stage': 'generate'})
            self.assertNotIn(secret, result.text)
            wake.assert_not_called()
            self.assertEqual((await self.client.get('/api/v1/admin/gemini-keys', headers=self.viewer_headers)).status_code, 403)
            listed = (await self.client.get('/api/v1/admin/gemini-keys', headers=self.headers)).json()
            saved = next(row for row in listed if row['id'] == key_id)
            self.assertEqual(saved['diagnostic'], diagnostic)
            self.assertEqual(saved['reason'], 'provider_unavailable')
            self.assertEqual(saved['requests_today'], 1)
            self.assertNotIn(secret, str(listed))
            async with self.Session() as db:
                row = await locked_usage(db, secret)
                self.assertFalse(row.provider_disabled)
                events = (await db.scalars(select(AuditLog).where(AuditLog.actor_id == self.admin.id))).all()
                self.assertNotIn(secret, str([event.detail for event in events]))
            result = await self.client.post(path, headers=self.headers)
            self.assertTrue(result.json()['ok'])
            wake.assert_called_once()
            async with self.Session() as db:
                state = await usage_snapshot(db, secret)
                self.assertIsNone(state['diagnostic'])
                self.assertEqual(state['requests_today'], 2)
                self.assertEqual(state['reason'], 'ready')

    async def test_background_failure_diagnostics_are_safe_at_both_db_boundaries(self):
        from app.services.gemini_service import persist_failure
        from app.services.gemini_usage import locked_usage, usage_snapshot, record_result
        from google.genai.errors import ClientError
        secret = 'AIzaBackgroundDiagnostic_' + self.prefix
        with self.assertNoLogs('app.services.gemini_service', level='WARNING'):
            await persist_failure(secret, ClientError(429, {'error': {'status': 'RESOURCE_EXHAUSTED', 'message': 'quota exceeded private ' + secret}}))
        async with self.Session() as db:
            state = await usage_snapshot(db, secret)
            self.assertEqual(state['diagnostic']['reason'], 'quota_exceeded')
            self.assertNotIn(secret, str(state))
        await record_result(secret, 'network_error', diagnostic={'reason': 'tls_error', 'message': secret, 'provider_status': secret, 'stage': 'generate'})
        async with self.Session() as db:
            row = await locked_usage(db, secret)
            self.assertEqual(row.last_diagnostic, {'reason': 'tls_error', 'stage': 'generate'})
            # A legacy/corrupt persisted object must not leak through GET either.
            row.last_diagnostic = {'reason': 'timeout', 'message': secret, 'provider_status': secret, 'stage': secret}
            await db.commit()
            state = await usage_snapshot(db, secret)
            self.assertEqual(state['diagnostic'], {'reason': 'timeout'})

    async def test_gemini_keys_never_become_login_passwords_or_overwrite_account_credentials(self):
        from app.models.user import User
        from app.models.system_api_key import SystemAPIKey
        from app.core.security import decrypt_secret, verify_password
        secret = 'AIzaSyntheticCredentialSeparation_' + self.prefix
        async with self.Session() as db:
            before = await db.get(User, self.admin.id)
            original_hash = before.password_hash
            original_username = before.username
        with patch('app.api.admin.request_ocr_retry'), patch('app.api.users.request_ocr_retry'):
            created = await self.client.post('/api/v1/admin/gemini-keys', headers=self.headers,
                                             json={'label': 'Primary fixture', 'api_key': secret})
            self.assertEqual(created.status_code, 201, created.text)
            # Updating even the logged-in administrator's personal key must not
            # change the account's name or password hash.
            updated = await self.client.patch('/api/v1/users/' + str(self.admin.id), headers=self.headers,
                                             json={'gemini_api_key': secret})
            self.assertEqual(updated.status_code, 200, updated.text)
            self.assertNotIn(secret, updated.text)
            async with self.Session() as db:
                saved = await db.get(User, self.admin.id)
                system = await db.get(SystemAPIKey, uuid.UUID(created.json()['id']))
                self.assertEqual(saved.username, original_username)
                self.assertEqual(saved.password_hash, original_hash)
                self.assertTrue(verify_password(self.password, saved.password_hash))
                self.assertFalse(verify_password(secret, saved.password_hash))
                self.assertEqual(decrypt_secret(saved.gemini_key_encrypted), secret)
                self.assertEqual(decrypt_secret(system.key_encrypted), secret)
            for candidate, expected in [(secret, 401), (self.password, 200)]:
                result = await self.client.post('/api/v1/auth/login', data={'username': original_username, 'password': candidate})
                self.assertEqual(result.status_code, expected, result.text)
                self.assertNotIn(secret, result.text)
            # An employee form sends both secrets, explicitly under different keys.
            employee_password = 'Employee-password42!'
            employee = await self.client.post('/api/v1/users', headers=self.headers,
                                              json={'username': 'separate_' + self.prefix, 'password': employee_password,
                                                    'gemini_api_key': secret, 'must_change_password': False})
            self.assertEqual(employee.status_code, 201, employee.text)
            self.assertNotIn(secret, employee.text)
            employee_id = uuid.UUID(employee.json()['id'])
            async with self.Session() as db:
                saved = await db.get(User, employee_id)
                self.assertTrue(verify_password(employee_password, saved.password_hash))
                self.assertFalse(verify_password(secret, saved.password_hash))
                self.assertEqual(decrypt_secret(saved.gemini_key_encrypted), secret)
            # Resetting an employee password does not reset its Gemini key either.
            replacement = 'Replacement-password99!'
            result = await self.client.patch('/api/v1/users/' + str(employee_id), headers=self.headers,
                                             json={'password': replacement, 'must_change_password': False})
            self.assertEqual(result.status_code, 200, result.text)
            async with self.Session() as db:
                saved = await db.get(User, employee_id)
                self.assertTrue(verify_password(replacement, saved.password_hash))
                self.assertEqual(decrypt_secret(saved.gemini_key_encrypted), secret)
            await self.client.patch('/api/v1/users/' + str(employee_id), headers=self.headers, json={'gemini_api_key': ''})
            async with self.Session() as db:
                saved = await db.get(User, employee_id)
                self.assertIsNone(saved.gemini_key_encrypted)
                self.assertTrue(verify_password(replacement, saved.password_hash))

    async def test_local_ocr_is_searchable_with_arabic_normalization_and_permissions(self):
        from app.models.document import Document
        from app.api.documents import run_ocr_background
        source = 'إِجازة أَحمد رقم ١٢٣\n' + ('نص محفوظ دون تغيير ' * 80) + 'نهاية المستند'
        async with self.Session() as db:
            doc = Document(user_id=self.admin.id, file_name='Scan-' + self.prefix + '.png', file_path='local-search/' + self.prefix,
                           mime_type='image/png', file_size=30, processing_status='queued', processing_error='missing_key')
            hidden = Document(user_id=self.viewer.id, file_name='Hidden-' + self.prefix + '.png', file_path='hidden-search/' + self.prefix,
                              mime_type='image/png', file_size=30, extracted_text=source, processing_status='completed')
            db.add_all([doc, hidden]); await db.commit()
        result = {'text': source, 'method': 'local-image-ocr', 'pages': 1, 'ocr_pages': 1}
        with patch('app.api.documents.extract_document_text', AsyncMock(return_value=result)), patch('app.api.documents.get_storage', return_value=SimpleNamespace(get=AsyncMock(return_value=b'local image'))), patch('app.services.gemini_service.genai.Client', side_effect=AssertionError('must not use cloud')):
            await run_ocr_background(doc.id, doc.file_path, doc.mime_type)
        for term in ['اجازة احمد', '123', 'نهاية المستند']:
            response = await self.client.get('/api/v1/search', headers=self.headers, params={'q': term})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn(str(doc.id), [row['id'] for row in response.json()])
            row = next(row for row in response.json() if row['id'] == str(doc.id))
            self.assertIn('⟦', row['snippet'])
            self.assertEqual(row['status'], 'completed')
        response = await self.client.get('/api/v1/search', headers=self.viewer_headers, params={'q': 'اجازة احمد'})
        self.assertNotIn(str(doc.id), [row['id'] for row in response.json()])
        details = await self.client.get('/api/v1/documents/' + str(doc.id), headers=self.headers)
        self.assertEqual(details.json()['extracted_text'], source)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertEqual(saved.extracted_text, source)
            self.assertEqual(saved.processed_by_key, 'local-image-ocr')
            self.assertIsNone(saved.processing_error)

    async def test_local_extraction_failure_preserves_prior_searchable_text(self):
        from app.models.document import Document
        from app.api.documents import run_ocr_background
        from app.services.local_ocr import LocalExtractionError
        for code, expected in [('ocr_no_text', 'stored'), ('ocr_limits', 'failed'), ('ocr_timeout', 'failed'), ('ocr_dependency_unavailable', 'queued')]:
            async with self.Session() as db:
                doc = Document(user_id=self.admin.id, file_name='Review.png', file_path='local-review/' + code + self.prefix,
                               mime_type='image/png', file_size=10, extracted_text='Previously searchable text', processing_status='queued')
                db.add(doc); await db.commit()
            with patch('app.api.documents.extract_document_text', AsyncMock(side_effect=LocalExtractionError(code))), patch('app.api.documents.get_storage', return_value=SimpleNamespace(get=AsyncMock(return_value=b'image'))):
                await run_ocr_background(doc.id, doc.file_path, doc.mime_type)
            async with self.Session() as db:
                saved = await db.get(Document, doc.id)
                self.assertEqual(saved.processing_status, expected)
                self.assertEqual(saved.processing_error, code)
                self.assertEqual(saved.extracted_text, 'Previously searchable text')

    async def test_optional_gemini_analysis_failure_cannot_block_or_erase_local_index(self):
        from app.models.document import Document
        from app.services.gemini_service import AllGeminiKeysExhausted
        text = 'Local OCR text remains searchable independently of Google.'
        async with self.Session() as db:
            doc = Document(user_id=self.admin.id, file_name='Local.pdf', file_path='optional-analysis/' + self.prefix,
                           mime_type='application/pdf', file_size=50, extracted_text=text, processing_status='completed',
                           classification='manual-classification', keywords=['manual'])
            db.add(doc); await db.commit()
        path = '/api/v1/documents/' + str(doc.id) + '/analyze'
        with patch('app.api.document_tools.GeminiOCRService.analyze_document', AsyncMock(side_effect=AllGeminiKeysExhausted([]))):
            response = await self.client.post(path, headers=self.headers)
            self.assertEqual(response.status_code, 503)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertEqual(saved.extracted_text, text)
            self.assertEqual(saved.processing_status, 'completed')
            self.assertIsNone(saved.processing_error)
        analysis = {'summary': 'Optional summary', 'classification': 'report', 'keywords': ['suggestion'], 'analyzed_characters': len(text)}
        with patch('app.api.document_tools.GeminiOCRService.analyze_document', AsyncMock(return_value=analysis)) as provider:
            response = await self.client.post(path, headers=self.viewer_headers)
            self.assertEqual(response.status_code, 403)
            provider.assert_not_awaited()
            response = await self.client.post(path, headers=self.headers)
            self.assertEqual(response.status_code, 200, response.text)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertEqual(saved.summary, 'Optional summary')
            self.assertEqual(saved.extracted_text, text)
            self.assertEqual(saved.classification, 'manual-classification')
            self.assertEqual(saved.keywords, ['manual'])
            self.assertEqual(saved.processing_status, 'completed')

    async def test_optional_analysis_rechecks_revoked_permissions_and_changed_text(self):
        from app.models.document import Document
        from app.models.user import UserRole
        from app.services.gemini_service import GeminiOCRService
        async with self.Session() as db:
            doc = Document(user_id=self.admin.id, file_name='Race.pdf', file_path='analysis-race/' + self.prefix,
                           mime_type='application/pdf', file_size=50, extracted_text='Before', processing_status='completed')
            db.add(doc); await db.commit()
        async def changed(*args, **kwargs):
            async with self.Session() as db:
                saved = await db.get(Document, doc.id)
                saved.extracted_text = 'New locally indexed version'
                await db.commit()
            return {'summary': 'Stale summary', 'classification': 'other', 'keywords': [], 'analyzed_characters': 6}
        path = '/api/v1/documents/' + str(doc.id) + '/analyze'
        with patch.object(GeminiOCRService, 'analyze_document', side_effect=changed):
            response = await self.client.post(path, headers=self.headers)
            self.assertEqual(response.status_code, 409, response.text)
        async def revoked(*args, **kwargs):
            async with self.Session() as db:
                user = await db.get(type(self.admin), self.admin.id)
                user.role = UserRole.VIEWER
                await db.commit()
            return {'summary': 'Unauthorized summary', 'classification': 'other', 'keywords': [], 'analyzed_characters': 10}
        with patch.object(GeminiOCRService, 'analyze_document', side_effect=revoked):
            response = await self.client.post(path, headers=self.headers)
            self.assertEqual(response.status_code, 403, response.text)
        async with self.Session() as db:
            saved = await db.get(Document, doc.id)
            self.assertIsNone(saved.summary)
            self.assertEqual(saved.extracted_text, 'New locally indexed version')
            self.assertEqual(saved.processing_status, 'completed')

    async def test_arabic_search_index_migration_is_idempotent_and_usable(self):
        from pathlib import Path
        from sqlalchemy import text
        sql = (Path(__file__).resolve().parents[1] / 'migrations/011_local_text_search.sql').read_text()
        async with self.Session() as db:
            await db.execute(text(sql))
            await db.execute(text(sql))
            await db.execute(text('SET LOCAL enable_seqscan = off'))
            expression = sql.split('USING gin (', 1)[1].rsplit(');', 1)[0]
            plan = await db.execute(text("EXPLAIN SELECT id FROM documents WHERE " + expression + " @@ websearch_to_tsquery('simple', 'اجازة')"))
            self.assertIn('ix_documents_normalized_fts', '\n'.join(row[0] for row in plan))
