"""Keep synchronous HTTPX and HTTPCore wire details out of credential logs.

Filter at the named loggers before direct, ancestor and queue handlers. Never
format untrusted records or retain credentials. Other threads remain unaffected.
"""
import logging
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar

_HTTP_LOGGERS = (
    "httpx", "httpcore", "httpcore.connection", "httpcore.http11",
    "httpcore.http2", "httpcore.proxy", "httpcore.socks",
)
_PRIVATE_WEBHOOK_HTTP = ContextVar("mjobs_private_webhook_http", default=False)
_PRIVATE_CREDENTIAL_HTTP = ContextVar("mjobs_private_credential_http", default=False)
_INSTALL_LOCK = threading.Lock()


class _PrivateHTTPFilter(logging.Filter):
    def filter(self, record):
        if _PRIVATE_WEBHOOK_HTTP.get():
            return False
        if not _PRIVATE_CREDENTIAL_HTTP.get():
            return True
        # HTTPX INFO includes an untrusted reason phrase. Preserve the request
        # signal using a new record (Python 3.12), without args, extras or traceback.
        if sys.version_info >= (3, 12) and record.name == "httpx" and record.levelno == logging.INFO:
            return logging.LogRecord("httpx", logging.INFO, __file__, 0,
                                     "Private HTTP activity", (), None)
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
