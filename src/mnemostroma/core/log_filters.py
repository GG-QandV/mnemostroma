"""Лог-фильтр для шумных ошибок остановки.

uvicorn при завершении отменяет незавершённые запросы (`asyncio.CancelledError`)
и печатает это как `ERROR: Traceback ...`. Это не сбой приложения, но шум в
журнале маскирует реальные ошибки. Фильтр гасит такие записи и считает их.
"""

from __future__ import annotations

import asyncio
import logging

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
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger_cfg = uvicorn_logging.get("loggers", {}).get(name)
            if logger_cfg is not None:
                filters = logger_cfg.setdefault("filters", [])
                if "mnemo_cancel_shutdown" not in filters:
                    filters.append("mnemo_cancel_shutdown")

    _attach_direct()


def _attach_direct() -> None:
    logger = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, SuppressCancelledShutdown) for f in logger.filters):
        logger.addFilter(SuppressCancelledShutdown())


def suppressed_count() -> int:
    """Сколько записей отфильтровано (для диагностики)."""
    return _dropped
