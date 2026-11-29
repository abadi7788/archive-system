"""Model discovery contracts. No real credentials or provider calls."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from app.services.gemini_models import flash_candidates, cached_model
from app.services.gemini_service import GeminiOCRService, BudgetBlocked


def model(name, actions=None):
    return NS(name='models/' + name, supported_actions=actions if actions is not None else ['generateContent'])


def unavailable():
    error = RuntimeError('model not found private-provider-body')
    error.code = 404
    return error


class SelectionTests(unittest.TestCase):
    def test_only_listed_general_flash_with_generate_content(self):
        names = ['gemini-2.0-flash', 'gemini-2.5-flash', 'gemini-2.5-flash-lite',
                 'gemini-3-flash-preview', 'gemini-3-pro', 'gemini-2.5-flash-image',
                 'gemini-2.5-flash-native-audio', 'gemini-2.5-flash-tts',
                 'gemini-flash-live', '../gemini-flash', 'gemini-2.5-flash-exp']
        result = flash_candidates([model(n) for n in names] + [model('gemini-9-flash', ['embedContent'])], {'gemini-2.0-flash'})
        self.assertEqual(result, ['gemini-2.5-flash', 'gemini-2.5-flash-lite', 'gemini-3-flash-preview'])

    def test_cache_expires_and_configuration_change_invalidates(self):
        row = NS(model_preference='config', model_verified_at=datetime.now(timezone.utc), resolved_model='gemini-2.5-flash')
        self.assertEqual(cached_model(row, 'config'), row.resolved_model)
        self.assertIsNone(cached_model(row, 'changed'))
        row.model_verified_at -= timedelta(hours=25)
        self.assertIsNone(cached_model(row, 'config'))


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setup_client(self, effects, listed=None):
        pager = NS(page=listed or [model('gemini-2.0-flash')], config={}, next_page=AsyncMock())
        models = NS(generate_content=AsyncMock(side_effect=effects), list=AsyncMock(return_value=pager))
        return NS(aio=NS(models=models)), pager

    async def test_rejected_model_discovers_then_reserves_fallback(self):
        client, _ = self.setup_client([unavailable(), NS(text='OK')])
        with patch('app.services.gemini_service.preferred_model', AsyncMock(return_value='gemini-2.5-flash')), \
             patch('app.services.gemini_service.remember_model', AsyncMock()) as clear, \
             patch('app.services.gemini_service.reserve_request', AsyncMock(return_value=True)) as reserve:
            _, selected = await GeminiOCRService()._generate(client, 'secret', counted=True, probe=True, contents='test')
        self.assertEqual(selected, 'gemini-2.0-flash')
        reserve.assert_awaited_once_with('secret', probe=True)
        clear.assert_awaited_once_with('secret', 'gemini-2.5-flash', None)
        self.assertEqual(client.aio.models.generate_content.await_count, 2)

    async def test_no_discovery_on_non_model_errors(self):
        for message in ['429 quota exceeded', 'API_KEY_INVALID', 'location is not supported', 'network disconnected']:
            client, _ = self.setup_client([RuntimeError(message)])
            with self.assertRaises(RuntimeError):
                await GeminiOCRService()._generate(client, 'secret', counted=False, contents='test')
            client.aio.models.list.assert_not_awaited()

    async def test_no_candidate_never_guesses_or_uses_pro(self):
        client, _ = self.setup_client([unavailable()], [model('gemini-3-pro')])
        with self.assertRaises(RuntimeError):
            await GeminiOCRService()._generate(client, 'secret', counted=False, contents='test')
        self.assertEqual(client.aio.models.generate_content.await_count, 1)

    async def test_daily_budget_stops_fallback_generation(self):
        client, _ = self.setup_client([unavailable()])
        with patch('app.services.gemini_service.preferred_model', AsyncMock(return_value='gemini-2.5-flash')), \
             patch('app.services.gemini_service.remember_model', AsyncMock()), \
             patch('app.services.gemini_service.reserve_request', AsyncMock(return_value=False)), \
             patch('app.services.gemini_service.blocked_reason', AsyncMock(return_value='daily_limit')):
            with self.assertRaises(BudgetBlocked) as result:
                await GeminiOCRService()._generate(client, 'secret', counted=True, contents='test')
        self.assertEqual(result.exception.reason, 'daily_limit')
        self.assertEqual(client.aio.models.generate_content.await_count, 1)

    async def test_discovery_pages_and_generations_are_bounded(self):
        client, pager = self.setup_client([unavailable()] * 3, [model(f'gemini-{n}.0-flash') for n in range(1, 8)])
        pager.config = {'page_token': 'more'}
        with self.assertRaises(RuntimeError):
            await GeminiOCRService()._generate(client, 'secret', counted=False, contents='test')
        self.assertEqual(pager.next_page.await_count, 2)
        self.assertEqual(client.aio.models.generate_content.await_count, 3)

    async def test_caller_deadline_cancels_discovery(self):
        client, _ = self.setup_client([unavailable()])
        async def slow(**_):
            await asyncio.sleep(10)
        client.aio.models.list.side_effect = slow
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(GeminiOCRService()._generate(client, 'secret', counted=False, contents='test'), timeout=0.01)

    async def test_cached_selection_is_used_without_listing(self):
        client, _ = self.setup_client([NS(text='OK')])
        with patch('app.services.gemini_service.preferred_model', AsyncMock(return_value='gemini-2.0-flash')):
            _, selected = await GeminiOCRService()._generate(client, 'secret', counted=True, contents='test')
        self.assertEqual(selected, 'gemini-2.0-flash')
        client.aio.models.list.assert_not_awaited()
