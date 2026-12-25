"""Лог-фильтр для шумных ошибок остановки.

uvicorn при завершении отменяет незавершённые запросы (`asyncio.CancelledError`)
и печатает это как `ERROR: Traceback ...`. Это не сбой приложения, но шум в
журнале маскирует реальные ошибки. Фильтр гасит такие записи и считает их.
"""

from __future__ import annotations

import asyncio
import logging
import re

_dropped = 0

_log = logging.getLogger(__name__)


class SuppressCancelledShutdown(logging.Filter):
    """Не пропускать записи, вызванные отменой задачи при остановке сервера.

    uvicorn логирует отмену в двух видах: `exc_info` (отмена запроса) и
    текстом traceback в `msg` (uvicorn.lifespan.on передёт строку из starlette).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        global _dropped
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, asyncio.CancelledError):
            return self._drop(record)
        if (
            record.name.startswith("uvicorn")
            and record.exc_info is None
            and "CancelledError" in record.getMessage()
        ):
            return self._drop(record)
        return True

    @staticmethod
    def _drop(record: logging.LogRecord) -> bool:
        global _dropped
        _dropped += 1
        if _log.isEnabledFor(logging.DEBUG):
            _log.debug(
                "suppressed CancelledError from %s (всего %d)",
                record.name,
                _dropped,
            )
        return False


_SECRET_PARAM = re.compile(r"(?i)([?&](?:token|api_key|secret|code|code_verifier|client_secret)=)[^&\s\"']+")


def redact_query_secrets(text: str) -> str:
    """Mask credential values carried in a URL query string."""
    return _SECRET_PARAM.sub(r"\1***", text)


class RedactQuerySecrets(logging.Filter):
    """Mask credentials in uvicorn access records before they are formatted."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_query_secrets(a) if isinstance(a, str) else a for a in record.args
            )
        return True


def quiet_uvicorn_shutdown() -> None:
    """Идемпотентно гасит шум CancelledError в логах uvicorn.

    Важно: `uvicorn.Config.__init__` вызывает `logging.config.dictConfig`,
    который пересоздаёт логгеры и стирает навешенные фильтры. Поэтому фильтр
    встраивается в сам `uvicorn.config.LOGGING_CONFIG` (переживает dictConfig)
    и дополнительно навешивается на текущий логгер.
    """
    try:
        from uvicorn.config import LOGGING_CONFIG as uvicorn_logging
    except Exception:  # uvicorn недоступен — нечего настраивать
        uvicorn_logging = None

    if uvicorn_logging is not None:
        uvicorn_logging.setdefault("filters", {})["mnemo_cancel_shutdown"] = {
            "()": SuppressCancelledShutdown
        }
        uvicorn_logging["filters"]["mnemo_redact_query"] = {"()": RedactQuerySecrets}
        access_cfg = uvicorn_logging.get("loggers", {}).get("uvicorn.access")
        if access_cfg is not None:
            access_filters = access_cfg.setdefault("filters", [])
            if "mnemo_redact_query" not in access_filters:
                access_filters.append("mnemo_redact_query")

        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger_cfg = uvicorn_logging.get("loggers", {}).get(name)
            if logger_cfg is not None:
                filters = logger_cfg.setdefault("filters", [])
                if "mnemo_cancel_shutdown" not in filters:
                    filters.append("mnemo_cancel_shutdown")

    _attach_direct()


def _attach_direct() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactQuerySecrets) for f in access.filters):
        access.addFilter(RedactQuerySecrets())
    logger = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, SuppressCancelledShutdown) for f in logger.filters):
        logger.addFilter(SuppressCancelledShutdown())


def suppressed_count() -> int:
    """Сколько записей отфильтровано (для диагностики)."""
    return _dropped
