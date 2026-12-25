"""Тесты фильтра шумных CancelledError при остановке серверов."""

import asyncio
import logging
import sys

from mnemostroma.core.log_filters import (
    SuppressCancelledShutdown,
    quiet_uvicorn_shutdown,
    suppressed_count,
)


def _record(exc_info):
    return logging.LogRecord(
        name="uvicorn.error",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Exception in ASGI application",
        args=(),
        exc_info=exc_info,
    )


def _exc_info(exc: BaseException):
    try:
        raise exc
    except BaseException:
        return sys.exc_info()


def test_cancelled_error_is_suppressed():
    before = suppressed_count()
    assert SuppressCancelledShutdown().filter(_record(_exc_info(asyncio.CancelledError()))) is False
    assert suppressed_count() == before + 1


def test_real_error_passes_through():
    assert SuppressCancelledShutdown().filter(_record(_exc_info(ValueError("boom")))) is True


def test_cancelled_text_from_lifespan_is_suppressed():
    """uvicorn.lifespan.on передаёт traceback строкой в msg, без exc_info."""
    rec = _record(None)
    rec.msg = (
        "Traceback (most recent call last):\n"
        '  File "starlette/routing.py", line 645, in lifespan\n'
        "    await receive()\n"
        "asyncio.exceptions.CancelledError\n"
    )
    assert SuppressCancelledShutdown().filter(rec) is False


def test_other_message_with_word_cancelled_passes():
    rec = _record(None)
    rec.msg = "client cancelled the request"  # не наш кейс — не гасим
    assert SuppressCancelledShutdown().filter(rec) is True


def test_record_without_exception_passes():
    assert SuppressCancelledShutdown().filter(_record(None)) is True


def test_quiet_uvicorn_shutdown_is_idempotent():
    quiet_uvicorn_shutdown()
    quiet_uvicorn_shutdown()
    logger = logging.getLogger("uvicorn.error")
    assert sum(isinstance(f, SuppressCancelledShutdown) for f in logger.filters) == 1


def test_filter_survives_dictconfig():
    """uvicorn.Config вызывает dictConfig — фильтр должен быть в его LOGGING_CONFIG."""
    from uvicorn.config import LOGGING_CONFIG

    quiet_uvicorn_shutdown()
    assert "mnemo_cancel_shutdown" in LOGGING_CONFIG["loggers"]["uvicorn.error"].get("filters", [])

    # применяем конфиг заново, как это делает uvicorn.Config.__init__
    logging.config.dictConfig(LOGGING_CONFIG)
    logger = logging.getLogger("uvicorn.error")
    assert any(isinstance(f, SuppressCancelledShutdown) for f in logger.filters)
