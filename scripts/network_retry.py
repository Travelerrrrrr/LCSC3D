"""Retry transient network failures in release acceptance checks."""
from functools import partial
import gzip
import re
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
import zlib

try:
    from urllib3 import exceptions as urllib3_errors
except ImportError:
    urllib3_errors = None


_URLLIB3_NAMES = (
    'NewConnectionError', 'ConnectTimeoutError', 'ReadTimeoutError', 'MaxRetryError',
    'ProtocolError', 'SSLError', 'ProxyError', 'NameResolutionError',
)
_NETWORK_ERRORS = (ConnectionError, socket.gaierror, socket.herror, ssl.SSLError, URLError)
_NON_NETWORK_ERRORS = (TimeoutError, AssertionError, ValueError, LookupError, FileNotFoundError,
                       PermissionError, gzip.BadGzipFile, EOFError, zlib.error)
# On supported Python versions socket.timeout is an alias for the built-in TimeoutError.
if urllib3_errors is not None:
    _NETWORK_ERRORS += (urllib3_errors.TimeoutError,) + tuple(
        getattr(urllib3_errors, name) for name in _URLLIB3_NAMES if hasattr(urllib3_errors, name)
    )
    _NON_NETWORK_ERRORS += (urllib3_errors.HTTPError,)

_REPORT_TYPES = frozenset(_URLLIB3_NAMES + (
    'ConnectionError', 'ConnectionResetError', 'ConnectionAbortedError', 'ConnectionRefusedError',
    'BrokenPipeError', 'gaierror', 'herror', 'timeout', 'URLError',
))
_MIRROR_PREFIX = re.compile(r'(?:^|；)(?:国内接口|国际接口)：')


def _description(kind, message):
    return f'{kind}: ' + ' '.join(message.splitlines())


def _download_reason(message):
    if _MIRROR_PREFIX.match(message):
        # The model downloader aggregates failures from both mirrors.
        reasons = [_download_reason(part) for part in _MIRROR_PREFIX.split(message)[1:]]
        return reasons[-1] if all(reasons) else None
    codes = re.findall(r'HTTP (\d{3})(?!\d)', message)
    if codes:
        return f'HTTP {codes[0]}' if all(code == '429' or code.startswith('5') for code in codes) else None
    if message.startswith('网络请求失败'):
        return _description('DownloadError', message)
    return None


def classify(exc) -> str | None:
    """Find a network failure unless its chain contains a terminal failure."""
    reason = None
    request_cause = False
    seen = set()
    for _ in range(10):
        if exc is None or id(exc) in seen:
            break
        seen.add(id(exc))
        kind = type(exc).__name__
        request_failed = False
        if isinstance(exc, HTTPError):
            if exc.code != 429 and exc.code < 500:
                return None
            reason = reason or f'HTTP {exc.code}'
        elif kind == 'DownloadError':
            message = str(exc)
            candidate = _download_reason(message)
            if candidate is None:
                return None
            reason = reason or candidate
            request_failed = message.startswith('网络请求失败')
        elif isinstance(exc, _NETWORK_ERRORS) or (request_cause and isinstance(exc, TimeoutError)):
            reason = reason or _description(kind, str(exc))
        elif isinstance(exc, _NON_NETWORK_ERRORS):
            return None
        cause = exc.__cause__
        if cause is None and isinstance(exc, _NETWORK_ERRORS):
            wrapped = getattr(exc, 'reason', None) or getattr(exc, 'original_error', None)
            if isinstance(wrapped, BaseException):
                cause = wrapped
        request_cause = cause is not None and (request_cause or request_failed)
        exc = cause if cause is not None else (None if exc.__suppress_context__ else exc.__context__)
    return reason


def classify_report_error(text: str) -> str | None:
    """Classify the final exception line from a frozen self-test report."""
    lines = text.rstrip().splitlines()
    match = re.fullmatch(r'(?:\w+\.)*(\w+):\s*(.*)', lines[-1].strip()) if lines else None
    if match is None:
        return None
    kind, message = match.groups()
    if kind == 'DownloadError':
        return _download_reason(message)
    if kind == 'HTTPError':
        status = re.match(r'HTTP(?: Error)? (\d{3})\b', message)
        if status and (int(status[1]) >= 500 or status[1] == '429'):
            return f'HTTP {status[1]}'
    if kind in _REPORT_TYPES:
        return _description(kind, message)
    return None


class NetworkFailure(RuntimeError):
    """A network failure that exhausted the retry budget."""


def retry_network(operation, *, label, attempts=4, base_delay=5.0, max_total=300.0,
                  sleep=time.sleep, clock=time.monotonic, log=print, classify_error=classify,
                  on_retry=None):
    if attempts < 1:
        raise ValueError('attempts must be at least 1')
    if log is print:
        log = partial(log, flush=True)
    started = clock()
    for number in range(1, attempts + 1):
        try:
            result = operation()
        except Exception as error:
            reason = classify_error(error)
            if reason is None:
                detail = _description(type(error).__name__, str(error))
                log(f'NETWORK-RETRY {label}: non-network failure, not retried: {detail}')
                raise
            delay = base_delay * 2 ** (number - 1)
            if number == attempts or clock() - started + delay > max_total:
                log(f'NETWORK-RETRY {label}: giving up after {number} attempt(s); '
                    f'final failure is a NETWORK error: {reason}')
                raise NetworkFailure(f'{label}: NETWORK failure after {number} attempt(s) '
                                     f'with network error ({reason})') from error
            log(f'NETWORK-RETRY {label}: attempt {number}/{attempts} failed with network error '
                f'({reason}); retrying in {delay:g}s')
            if on_retry is not None:
                on_retry(number, reason, delay)
            sleep(delay)
        else:
            if number > 1:
                log(f'NETWORK-RETRY {label}: succeeded on attempt {number}/{attempts}')
            return result
