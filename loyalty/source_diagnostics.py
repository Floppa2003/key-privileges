"""Bounded machine-readable failures; never include arbitrary exception text."""
from __future__ import annotations
import hashlib
import re
from urllib.parse import urlsplit

_CODE = re.compile(r'[a-z][a-z0-9_-]{0,159}')
_MARKER = re.compile(r'^(?:(?:Page|Frame)\.[A-Za-z]+:[ \t]*)?(?:net::)?(ERR_[A-Z_]{1,80})(?=$|[ \t])')
_OPERATIONS = {'public_request', 'response_body', 'public_read', 'context_open', 'context_close'}
_API_CODES = {
    'EAI_AGAIN': 'dns_temporary_failure', 'ENOTFOUND': 'dns_name_not_found',
    'ECONNRESET': 'connection_reset', 'ECONNREFUSED': 'connection_refused',
    'ETIMEDOUT': 'connection_timed_out', 'EPIPE': 'connection_broken_pipe',
    'EHOSTUNREACH': 'connection_host_unreachable', 'ENETUNREACH': 'connection_network_unreachable',
    'CERT_HAS_EXPIRED': 'certificate_expired', 'CERT_NOT_YET_VALID': 'certificate_not_yet_valid',
    'ERR_TLS_CERT_ALTNAME_INVALID': 'certificate_name_mismatch',
    'UNABLE_TO_VERIFY_LEAF_SIGNATURE': 'certificate_verification_failed',
    'UNABLE_TO_GET_ISSUER_CERT_LOCALLY': 'certificate_issuer_unavailable',
    'SELF_SIGNED_CERT_IN_CHAIN': 'certificate_self_signed_chain',
    'DEPTH_ZERO_SELF_SIGNED_CERT': 'certificate_self_signed',
}
_API_MESSAGES = {
    'socket hang up': 'connection_closed',
    'Client network socket disconnected before secure TLS connection was established': 'tls_connection_closed',
    'unable to verify the first certificate': 'certificate_verification_failed',
    'unable to get local issuer certificate': 'certificate_issuer_unavailable',
    'self-signed certificate': 'certificate_self_signed',
    'self-signed certificate in certificate chain': 'certificate_self_signed_chain',
    'certificate has expired': 'certificate_expired',
    'certificate is not yet valid': 'certificate_not_yet_valid',
}


def api_request_reason(message):
    """Return a bounded Node cause shared by diagnostics and read retry policy."""
    # Match the leading Node error only: URLs, headers and Call log are not causes.
    first_line = message.split('\n', 1)[0].rstrip('\r')
    match = re.fullmatch(r'APIRequestContext\.(?:fetch|get|post|head|put|patch|delete):[ \t]*(.*)', first_line)
    if not match:
        return None
    detail = match[1].strip()
    if detail in _API_MESSAGES:
        return _API_MESSAGES[detail]
    code = re.match(r'(?:(?:getaddrinfo|connect|read|write) )?([A-Z][A-Z_0-9]+)(?=$|[ \t])', detail)
    return _API_CODES.get(code[1]) if code else None


def api_request_http_status(message):
    """Keep a received API status even if reading its body reset or timed out."""
    if not message.startswith('APIRequestContext.'):
        return None
    # Playwright records this dedicated line when headers arrive. A URL/header
    # value containing a status number is not an HTTP status observation.
    statuses = re.findall(r'^[ \t]*-[ \t]+←[ \t]+([1-5][0-9]{2})(?:[ \t].*)?$', message, re.M)
    return int(statuses[-1]) if statuses else None


def _request_path(url):
    # The caller supplies its public URL; never recover URLs from exception text.
    if not isinstance(url, str) or not url:
        return None
    try:
        path = urlsplit(url).path or '/'
    except ValueError:
        return None
    if len(path) <= 512 and not re.search(r'[\x00-\x20\x7f]', path):
        return path
    return None


def mark_read_failure(exc, operation, *, status=None, url=None):
    """Add checked operation metadata without changing exception/retry identity."""
    if operation not in _OPERATIONS:
        raise ValueError('invalid_read_operation')
    diagnostic = dict(getattr(exc, 'diagnostic', {}))
    diagnostic.setdefault('operation', operation)
    if type(status) is int and 100 <= status <= 599:
        diagnostic.setdefault('http_status', status)
    path = _request_path(url)
    if path is not None:
        diagnostic.setdefault('request_path', path)
    exc.diagnostic = diagnostic


def safe_exception_chain(exc):
    """Bounded types and frame locations; no messages, source lines or locals."""
    chain, seen = [], set()
    while exc is not None and id(exc) not in seen and len(chain) < 3:
        seen.add(id(exc))
        frames, tb = [], exc.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            filename = re.split(r'[/\\]', code.co_filename)[-1]
            frames.append({'file': filename[:100], 'line': tb.tb_lineno,
                           'function': code.co_name[:100]})
            tb = tb.tb_next
        chain.append({'type': type(exc).__name__[:80], 'frames': frames[-8:]})
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return chain

class ParseError(ValueError):
    def __init__(self, code, *, selector=None, matches=None):
        if not _CODE.fullmatch(code):
            raise ValueError('invalid_diagnostic_code')
        super().__init__(code)
        self.diagnostic = {}
        # Selectors come from checked-in configuration, not a response body.
        if selector is not None and len(selector) <= 240 and '\n' not in selector:
            self.diagnostic['selector'] = selector
        if type(matches) is int and matches >= 0:
            self.diagnostic['matches'] = matches

class ReadError(RuntimeError):
    def __init__(self, code, *, status=None, body=None, error_type=None, url=None):
        if not _CODE.fullmatch(code):
            raise ValueError('invalid_diagnostic_code')
        super().__init__(code)
        self.diagnostic = {}
        if type(status) is int and 100 <= status <= 599:
            self.diagnostic['http_status'] = status
        if isinstance(body, str):
            raw = body.encode('utf-8')
            self.diagnostic.update(response_sha256=hashlib.sha256(raw).hexdigest(),
                                   response_bytes=len(raw))
        if error_type and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,79}', error_type):
            self.diagnostic['upstream_error_type'] = error_type
        path = _request_path(url)
        if path is not None:
            self.diagnostic['request_path'] = path


def category(reason):
    reason = str(reason)
    if 'authentication' in reason or 'auth_redirect' in reason:
        return 'authentication_required'
    if 'CERT_' in reason or 'certificate' in reason or 'ssl' in reason.lower():
        return 'tls_verification'
    if reason in ('no_reviewed_adapter', 'extraction_not_implemented'):
        return 'adapter_missing'
    if 'robots_disallow' in reason or 'outside' in reason or 'unexpected_redirect' in reason:
        return 'access_policy'
    if re.search(r'(?:http_|status_)(?:401|403|451)\b', reason) or 'challenge' in reason:
        return 'access_denied'
    if '429' in reason or 'rate_limit' in reason or 'retry_after' in reason:
        return 'rate_limited'
    if re.search(r'http_(?:404|410)\b', reason):
        return 'not_found'
    if reason.startswith('robots_'):
        return 'robots_unavailable'
    if 'Timeout' in reason or 'timeout' in reason.lower() or 'timed_out' in reason.lower() or 'time_budget' in reason:
        return 'timeout'
    if re.search(r'http_5\d\d\b', reason):
        return 'upstream_unavailable'
    if reason.startswith('dns_'):
        return 'transport'
    if any(v in reason.lower() for v in ('transport','connection','name_not_resolved','empty_response','network_changed')):
        return 'transport'
    return 'extraction'


def error_record(exc, phase, url=''):
    value = str(exc)
    # Browser-library messages are upstream text, even if they resemble a code.
    browser_error = type(exc).__module__.startswith('playwright.')
    reason = value if _CODE.fullmatch(value) and not browser_error else type(exc).__name__
    first_line = value.split('\n', 1)[0].rstrip('\r')
    if first_line.startswith('APIRequestContext.'):
        reason = api_request_reason(value) or type(exc).__name__
    else:
        marker = _MARKER.match(first_line)
        if marker:
            reason = marker[1]
    result = {'phase':phase, 'path':urlsplit(url).path, 'reason':reason,
              'error_type':type(exc).__name__, 'category':category(reason)}
    if reason == type(exc).__name__ and result['category'] == 'extraction':
        result['category'] = 'unknown'
    result.update(getattr(exc, 'diagnostic', {}))
    api_status = api_request_http_status(value)
    if api_status is not None:
        result.setdefault('http_status', api_status)
    result['exception_chain'] = safe_exception_chain(exc)
    status = re.search(r'(?:^|_)http_([1-5]\d\d)$', reason)
    if status:
        result['http_status'] = int(status[1])
    # A broken body does not erase the rate limit already received in headers.
    # Keep the original transport reason alongside the controlling HTTP status.
    if result.get('http_status') == 429:
        result['category'] = 'rate_limited'
    return result


def final_status(records, errors):
    if errors:
        return 'partial' if records else 'failed'
    return 'ok' if records else 'no_normalized_records'
