"""One log line per client hang-up (HOURSTART-QUIET-1).

At an hour start hundreds of nodes give up on an upload at once. aiohttp logs each of them from
its own request-error logger with a full traceback ("Error handling request", ConnectionResetError
"Connection lost"), synchronously through the handlers to the journal while the disk is busy:
949 of them at 23:00 on 5 Dec. A filter on aiohttp's loggers turns such a record into one INFO
line without the traceback, and once a minute one line counts them. Every other error keeps its
traceback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from aiohttp import web

log = logging.getLogger(__name__)

LOGGERS = ("aiohttp.server", "aiohttp.web")  # aiohttp's request-error loggers
SUMMARY_EVERY_S = 60.0


def hung_up(exc: BaseException | None) -> bool:
    """Whether `exc` is a client's disconnect (aiohttp's ClientConnectionResetError is a
    ConnectionResetError too), raised from one, or a connection error raised while handling one
    (aiohttp's "Response is sent already" after a reset mid-answer). Any other error raised while
    handling a reset is not: it keeps its traceback."""
    while exc is not None:
        if isinstance(exc, ConnectionResetError):
            return True
        chained = exc.__context__ if isinstance(exc, ConnectionError) else None
        exc = exc.__cause__ or chained
    return False


class HangUps(logging.Filter):
    """Rewrites a hang-up's record to one INFO line without its traceback, and counts it."""

    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if not hung_up(exc):
            return True
        self.count += 1
        record.msg = f"{record.getMessage()}: client hung up ({type(exc).__name__}: {exc})"
        record.args = None
        record.exc_info = record.exc_text = record.stack_info = None
        record.levelno, record.levelname = logging.INFO, "INFO"
        return True

    def take(self) -> int:
        """The hang-ups counted since the last take."""
        count, self.count = self.count, 0
        return count


def install() -> HangUps:
    """Put one HangUps filter on aiohttp's loggers, replacing any an earlier app put there."""
    hangups = HangUps()
    for name in LOGGERS:
        logger = logging.getLogger(name)
        for old in [f for f in logger.filters if isinstance(f, HangUps)]:
            logger.removeFilter(old)
        logger.addFilter(hangups)
    return hangups


async def summarize(hangups: HangUps, every_s: float = SUMMARY_EVERY_S) -> None:
    """Every `every_s`, one line with the hang-ups counted, when there were any."""
    while True:
        await asyncio.sleep(every_s)
        count = hangups.take()
        if count:
            log.info("%d clients hung up in the last minute", count)


def setup(app: web.Application) -> HangUps:
    """The filter, and the summary for as long as the app runs."""
    hangups = install()

    async def summary(_: web.Application) -> AsyncIterator[None]:
        task = asyncio.create_task(summarize(hangups))
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    app.cleanup_ctx.append(summary)
    return hangups
