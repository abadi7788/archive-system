"""Allowlisted diagnostics only: never return messages, URLs, metadata or keys."""
import socket
import ssl

import httpx

REASONS = frozenset({
    'key_invalid', 'key_restricted', 'api_disabled', 'billing_required',
    'permission_denied', 'region_unsupported', 'quota_exceeded',
    'model_unavailable', 'request_invalid', 'provider_error', 'timeout',
    'dns_error', 'tls_error', 'connection_error', 'invalid_response', 'unknown_error',
})
STATUSES = frozenset({
    'INVALID_ARGUMENT', 'PERMISSION_DENIED', 'UNAUTHENTICATED', 'NOT_FOUND',
    'RESOURCE_EXHAUSTED', 'FAILED_PRECONDITION', 'INTERNAL', 'UNAVAILABLE',
    'DEADLINE_EXCEEDED', 'UNKNOWN', 'CANCELLED', 'OUT_OF_RANGE', 'UNIMPLEMENTED',
})
STAGES = frozenset({'client', 'generate', 'model_list'})
KEY_REASONS = {'API_KEY_INVALID', 'API_KEY_EXPIRED', 'API_KEY_NOT_FOUND'}
RESTRICTED_REASONS = {
    'API_KEY_SERVICE_BLOCKED', 'API_KEY_HTTP_REFERRER_BLOCKED', 'API_KEY_IP_ADDRESS_BLOCKED',
    'API_KEY_ANDROID_APP_BLOCKED', 'API_KEY_IOS_APP_BLOCKED',
}


def safe_diagnostic(value) -> dict | None:
    """Validate again at storage and API boundaries, including legacy/corrupt data."""
    if not isinstance(value, dict) or not isinstance(value.get('reason'), str) or value['reason'] not in REASONS:
        return None
    result = {'reason': value['reason']}
    code = value.get('http_status')
    if type(code) is int and 400 <= code <= 599:
        result['http_status'] = code
    if isinstance(value.get('provider_status'), str) and value['provider_status'] in STATUSES:
        result['provider_status'] = value['provider_status']
    if isinstance(value.get('stage'), str) and value['stage'] in STAGES:
        result['stage'] = value['stage']
    return result


def provider_diagnostic(exc: Exception, *, stage: str = 'generate') -> dict:
    # SDK APIError.details is either the error object or {"error": {...}}.
    payload = getattr(exc, 'details', None)
    error = payload.get('error', payload) if isinstance(payload, dict) else {}
    if not isinstance(error, dict):
        error = {}
    code = getattr(exc, 'code', None) or getattr(exc, 'status_code', None) or getattr(getattr(exc, 'response', None), 'status_code', None) or error.get('code')
    try:
        code = int(code) if not isinstance(code, bool) else None
    except (ValueError, TypeError):
        code = None
    status = getattr(exc, 'status', None) or error.get('status')
    # Read provider text only in memory; not even a redacted excerpt is exported.
    message = str(exc).lower()
    details = error.get('details', [])
    reasons = {item['reason'] for item in details[:20] if isinstance(item, dict) and isinstance(item.get('reason'), str)} if isinstance(details, list) else set()
    reason = 'unknown_error'
    if any(term in message for term in ('location is not supported', 'region is not supported', 'unsupported country', 'not available in your country')):
        reason = 'region_unsupported'
    elif reasons & KEY_REASONS or any(term in message for term in ('api_key_invalid', 'api key not valid', 'invalid api key', 'api key expired')):
        reason = 'key_invalid'
    elif reasons & RESTRICTED_REASONS:
        reason = 'key_restricted'
    elif 'SERVICE_DISABLED' in reasons or 'api has not been used in project' in message or 'service_disabled' in message:
        reason = 'api_disabled'
    elif 'BILLING_DISABLED' in reasons or any(term in message for term in ('billing is required', 'billing must be enabled', 'enable billing', 'billing_disabled')):
        reason = 'billing_required'
    elif code == 429 or status == 'RESOURCE_EXHAUSTED' or any(term in message for term in ('quota exceeded', 'resource_exhausted', 'rate limit')):
        reason = 'quota_exceeded'
    elif code in {401, 403} or status in ('UNAUTHENTICATED', 'PERMISSION_DENIED'):
        reason = 'permission_denied'
    elif code == 404 or status == 'NOT_FOUND' or any(term in message for term in ('model not found', 'not supported for generatecontent')):
        reason = 'model_unavailable'
    elif code in {400, 422} or status == 'INVALID_ARGUMENT':
        reason = 'request_invalid'
    elif code is not None and 500 <= code <= 599:
        reason = 'provider_error'
    else:
        # Follow bounded exception chains: SDK/httpx may wrap TLS and DNS errors.
        chain = []
        current = exc
        for _ in range(8):
            if current is None or any(current is item for item in chain):
                break
            chain.append(current)
            current = current.__cause__ or current.__context__
        if any(isinstance(item, ssl.SSLError) for item in chain) or 'certificate_verify_failed' in message:
            reason = 'tls_error'
        elif any(isinstance(item, socket.gaierror) for item in chain) or any(term in message for term in ('name or service not known', 'getaddrinfo failed', 'temporary failure in name resolution')):
            reason = 'dns_error'
        elif any(isinstance(item, (TimeoutError, httpx.TimeoutException)) or 'timeout' in type(item).__name__.lower() for item in chain):
            reason = 'timeout'
        elif any(isinstance(item, (ConnectionError, OSError, httpx.TransportError)) or any(term in type(item).__name__.lower() for term in ('connect', 'network')) for item in chain):
            reason = 'connection_error'
        elif isinstance(exc, ValueError):
            reason = 'invalid_response'
    return safe_diagnostic({'reason': reason, 'http_status': code, 'provider_status': status, 'stage': stage})
