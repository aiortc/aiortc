import asyncio
import logging
from contextvars import ContextVar
from typing import Any

from pyee.asyncio import AsyncIOEventEmitter

logger = logging.getLogger(__name__)

# The event being handled, coroutine handlers inherit it from their context.
current_event: ContextVar[str] = ContextVar("current_event")


class EventEmitter(AsyncIOEventEmitter):
    """
    An event emitter which is not interrupted by errors in event handlers.
    """

    def emit(self, event: str, *args: Any, **kwargs: Any) -> bool:
        # Errors in event handlers are emitted as "error" events. Report them
        # instead, as the DOM does, so that they do not affect the caller.
        if event == "error" and args and isinstance(args[0], Exception):
            self.__report_exception(args[0], event=current_event.get(event))
            return False

        token = current_event.set(event)
        try:
            return super().emit(event, *args, **kwargs)
        finally:
            current_event.reset(token)

    def __report_exception(self, exception: Exception, *, event: str) -> None:
        message = f'Exception in {type(self).__name__} "{event}" event handler'
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.error(message, exc_info=exception)
        else:
            loop.call_exception_handler({"message": message, "exception": exception})
