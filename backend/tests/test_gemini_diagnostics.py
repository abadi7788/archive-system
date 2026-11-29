"""Safe diagnostic contracts using real SDK exceptions, not real provider requests."""
import json
import socket
import ssl
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from google.genai.errors import ClientError, ServerError

from app.services.gemini_diagnostics import provider_diagnostic, safe_diagnostic
from app.services.gemini_service import GeminiOCRService, provider_failure

SECRET = 'DO_NOT_EXPOSE_this_API_key_or_document_text'


def api_error(reason=None, *, code=403, status='PERMISSION_DENIED', message=SECRET):
    body = {'error': {'code': code, 'status': status, 'message': message,
                      'details': [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'reason': reason,
                                   'metadata': {'key': SECRET, 'url': 'https://example.invalid/?key=' + SECRET}}]}}
    return ClientError(code, body)


class DiagnosticTests(unittest.TestCase):
    def test_structured_errorinfo_and_generic_forbidden_are_distinct(self):
        cases = {
            'API_KEY_INVALID': 'key_invalid', 'API_KEY_EXPIRED': 'key_invalid',
            'API_KEY_SERVICE_BLOCKED': 'key_restricted', 'API_KEY_HTTP_REFERRER_BLOCKED': 'key_restricted',
            'API_KEY_IP_ADDRESS_BLOCKED': 'key_restricted', 'SERVICE_DISABLED': 'api_disabled',
            'BILLING_DISABLED': 'billing_required', 'UNKNOWN_REASON_' + SECRET: 'permission_denied',
        }
        for reason, expected in cases.items():
            with self.subTest(reason=reason):
                diagnostic = provider_diagnostic(api_error(reason))
                self.assertEqual(diagnostic, {'http_status': 403, 'provider_status': 'PERMISSION_DENIED', 'reason': expected, 'stage': 'generate'})
                self.assertNotIn(SECRET, json.dumps(diagnostic))
                self.assertEqual(provider_failure(api_error(reason))[0], 'invalid_key' if expected == 'key_invalid' else 'provider_unavailable')

    def test_http_errors_do_not_imply_a_network_failure_or_always_invalid_key(self):
        for code, status, expected in [
            (400, 'INVALID_ARGUMENT', 'request_invalid'), (401, 'UNAUTHENTICATED', 'permission_denied'),
            (403, 'PERMISSION_DENIED', 'permission_denied'), (404, 'NOT_FOUND', 'model_unavailable'),
            (429, 'RESOURCE_EXHAUSTED', 'quota_exceeded'), (503, 'UNAVAILABLE', 'provider_error'),
        ]:
            with self.subTest(code=code):
                error = api_error(code=code, status=status)
                self.assertEqual(provider_diagnostic(error)['reason'], expected)
                self.assertNotEqual(provider_failure(error)[0], 'network_error')
        self.assertEqual(provider_diagnostic(ServerError(500, {'error': {'message': SECRET}}))['reason'], 'provider_error')

    def test_sdk_flat_error_and_region_message(self):
        error = ClientError(400, {'status': 'FAILED_PRECONDITION', 'message': 'User location is not supported for the API use. ' + SECRET})
        self.assertEqual(provider_diagnostic(error)['reason'], 'region_unsupported')
        self.assertEqual(provider_failure(error)[0], 'region_unsupported')

    def test_network_errors_and_wrapped_causes_are_distinct(self):
        errors = [
            (httpx.ReadTimeout(SECRET), 'timeout'), (TimeoutError(SECRET), 'timeout'),
            (socket.gaierror(SECRET), 'dns_error'), (ssl.SSLCertVerificationError(SECRET), 'tls_error'),
            (httpx.ConnectError(SECRET), 'connection_error'),
        ]
        for cause, expected in errors:
            wrapped = httpx.ConnectError(SECRET)
            wrapped.__cause__ = cause
            diagnostic = provider_diagnostic(wrapped)
            self.assertEqual(diagnostic['reason'], expected)
            self.assertNotIn('http_status', diagnostic)
            self.assertNotIn(SECRET, json.dumps(diagnostic))
        loop = RuntimeError(SECRET)
        loop.__cause__ = loop
        self.assertEqual(provider_diagnostic(loop)['reason'], 'unknown_error')

    def test_boundary_is_allowlist_not_message_redaction(self):
        unsafe = {'reason': 'timeout', 'http_status': 403, 'provider_status': SECRET, 'stage': SECRET,
                  'message': SECRET, 'response': SECRET, 'url': SECRET, 'key': SECRET}
        self.assertEqual(safe_diagnostic(unsafe), {'reason': 'timeout', 'http_status': 403})
        for value in [None, [], SECRET, {}, {'reason': []}, {'reason': SECRET}]:
            self.assertIsNone(safe_diagnostic(value))
        self.assertEqual(safe_diagnostic({'reason': 'timeout', 'http_status': True, 'provider_status': [], 'stage': {}}), {'reason': 'timeout'})
        error = RuntimeError(SECRET)
        error.status = SECRET
        error.code = SECRET
        self.assertEqual(provider_diagnostic(error), {'reason': 'unknown_error', 'stage': 'generate'})


class DiagnosticProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_returns_safe_error_and_closes_client(self):
        models = NS(generate_content=AsyncMock(side_effect=api_error('SERVICE_DISABLED')))
        client = NS(aio=NS(models=models, aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), \
             patch('app.services.gemini_service.reserve_request', AsyncMock(return_value=True)), \
             patch('app.services.gemini_service.preferred_model', AsyncMock(return_value='gemini-2.5-flash')), \
             patch('app.services.gemini_service.record_result', AsyncMock()) as record:
            result = await GeminiOCRService().check_key(SECRET)
        self.assertEqual(result['diagnostic']['reason'], 'api_disabled')
        self.assertEqual(result['diagnostic']['http_status'], 403)
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(record.call_args.kwargs['diagnostic'], result['diagnostic'])
        client.aio.aclose.assert_awaited_once()

    async def test_model_listing_failure_reports_stage_without_exposing_original_errors(self):
        models = NS(generate_content=AsyncMock(side_effect=api_error(code=404, status='NOT_FOUND')),
                    list=AsyncMock(side_effect=api_error('API_KEY_SERVICE_BLOCKED')))
        client = NS(aio=NS(models=models, aclose=AsyncMock()))
        with patch('app.services.gemini_service.genai.Client', return_value=client), \
             patch('app.services.gemini_service.reserve_request', AsyncMock(return_value=True)), \
             patch('app.services.gemini_service.preferred_model', AsyncMock(return_value='gemini-2.5-flash')), \
             patch('app.services.gemini_service.remember_model', AsyncMock()), \
             patch('app.services.gemini_service.record_result', AsyncMock()):
            result = await GeminiOCRService().check_key(SECRET)
        self.assertEqual(result['diagnostic']['stage'], 'model_list')
        self.assertEqual(result['diagnostic']['reason'], 'key_restricted')
        self.assertNotIn(SECRET, json.dumps(result))

    async def test_client_setup_failure_is_not_reported_as_google_http_rejection(self):
        with patch('app.services.gemini_service.genai.Client', side_effect=ValueError(SECRET)), \
             patch('app.services.gemini_service.reserve_request', AsyncMock(return_value=True)), \
             patch('app.services.gemini_service.record_result', AsyncMock()):
            result = await GeminiOCRService().check_key(SECRET)
        self.assertEqual(result['diagnostic']['stage'], 'client')
        self.assertNotIn('http_status', result['diagnostic'])
        self.assertNotIn(SECRET, json.dumps(result))


class OptionalAnalysisTests(unittest.IsolatedAsyncioTestCase):
    async def test_analysis_is_text_only_validated_and_bounded(self):
        service = GeminiOCRService()
        raw = {'summary': 'Summary', 'classification': 'report', 'keywords': ['term']}
        with patch.object(service, 'ask_document', AsyncMock(return_value={'answer': json.dumps(raw), 'processed_by_key': 'test'})) as ask:
            result = await service.analyze_document('Locally indexed text')
        self.assertEqual(result['summary'], 'Summary')
        self.assertEqual(result['analyzed_characters'], 20)
        self.assertEqual(ask.call_args.args[1], 'Locally indexed text')
        for value in ['not JSON', json.dumps({'summary': SECRET, 'classification': 'unexpected', 'keywords': []})]:
            with patch.object(service, 'ask_document', AsyncMock(return_value={'answer': value, 'processed_by_key': 'test'})):
                from app.services.gemini_service import GeminiRequestFailed
                with self.assertRaises(GeminiRequestFailed) as error:
                    await service.analyze_document('text')
                self.assertEqual(error.exception.reason, 'invalid_response')
                self.assertNotIn(SECRET, str(error.exception))
