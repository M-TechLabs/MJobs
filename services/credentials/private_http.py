"""Keep synchronous HTTPX and HTTPCore wire details out of credential logs.

Filter at the named loggers before direct, ancestor and queue handlers. Never
format untrusted records or retain credentials. Other threads remain unaffected.
"""
import logging
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from http import HTTPStatus

_HTTP_LOGGERS = (
    "httpx", "httpcore", "httpcore.connection", "httpcore.http11",
    "httpcore.http2", "httpcore.proxy", "httpcore.socks",
)
_PRIVATE_WEBHOOK_HTTP = ContextVar("mjobs_private_webhook_http", default=False)
_PRIVATE_CREDENTIAL_HTTP = ContextVar("mjobs_private_credential_http", default=False)
_INSTALL_LOCK = threading.Lock()


def _safe_httpx_message(record: logging.LogRecord) -> str:
    """Rebuild the pinned HTTPX request diagnostic without URL or wire text."""
    fallback = "Private HTTP activity"
    if (type(record.msg) is not str or record.msg != 'HTTP Request: %s %s "%s %d %s"'
            or type(record.args) is not tuple or len(record.args) != 5):
        return fallback
    method, _, version, status, _ = record.args
    if type(status) is not int or not 100 <= status <= 599:
        return fallback
    if type(method) is not str or method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        method = "request"
    if type(version) is not str or version not in {"HTTP/1.0", "HTTP/1.1", "HTTP/2", "HTTP/3"}:
        version = "HTTP"
    try:
        phrase = " " + HTTPStatus(status).phrase
    except ValueError:
        phrase = ""
    return f"Private HTTP {method} {version} {status}{phrase}"


class _PrivateHTTPFilter(logging.Filter):
    def filter(self, record):
        if _PRIVATE_WEBHOOK_HTTP.get():
            return False
        if not _PRIVATE_CREDENTIAL_HTTP.get():
            return True
        # Python 3.12 replacement records discard raw args, extras and tracebacks.
        if sys.version_info >= (3, 12) and record.name == "httpx" and record.levelno == logging.INFO:
            return logging.LogRecord("httpx", logging.INFO, __file__, 0,
                                     _safe_httpx_message(record), (), None)
        return False


_FILTER = _PrivateHTTPFilter()


@contextmanager
def _private_http(scope):
    # Reinstall if external logger configuration changed between calls.
    with _INSTALL_LOCK:
        for name in _HTTP_LOGGERS:
            logger = logging.getLogger(name)
            if _FILTER not in logger.filters:
                logger.addFilter(_FILTER)
    token = scope.set(True)
    try:
        yield
    finally:
        scope.reset(token)


def private_credential_http():
    return _private_http(_PRIVATE_CREDENTIAL_HTTP)


def private_webhook_http():
    return _private_http(_PRIVATE_WEBHOOK_HTTP)
