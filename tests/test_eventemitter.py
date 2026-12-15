import asyncio
from unittest import TestCase

from aiortc.eventemitter import EventEmitter
from pyee import PyeeError

from .utils import asynctest, track_exceptions


class EventEmitterTest(TestCase):
    def test_emit_error_without_exception(self) -> None:
        emitter = EventEmitter()
        with self.assertRaises(PyeeError):
            emitter.emit("error")

    @asynctest
    async def test_handler_error(self) -> None:
        emitter = EventEmitter()
        error = Exception("some error")
        exceptions = track_exceptions()
        received = []

        @emitter.on("message")
        def on_message_error(message: str) -> None:
            raise error

        @emitter.on("message")
        def on_message(message: str) -> None:
            received.append(message)

        # The error is reported, and the next handler is called.
        self.assertTrue(emitter.emit("message", "hello"))
        self.assertEqual(
            exceptions, [('Exception in EventEmitter "message" event handler', error)]
        )
        self.assertEqual(received, ["hello"])

    @asynctest
    async def test_handler_error_async(self) -> None:
        emitter = EventEmitter()
        error = Exception("some error")
        exceptions = track_exceptions()

        @emitter.on("message")
        async def on_message(message: str) -> None:
            raise error

        self.assertTrue(emitter.emit("message", "hello"))
        await asyncio.sleep(0.1)
        self.assertEqual(
            exceptions, [('Exception in EventEmitter "message" event handler', error)]
        )

    @asynctest
    async def test_handler_error_nested(self) -> None:
        emitter = EventEmitter()
        error = Exception("some error")
        exceptions = track_exceptions()

        @emitter.on("close")
        def on_close() -> None:
            pass

        @emitter.on("message")
        def on_message(message: str) -> None:
            emitter.emit("close")
            raise error

        # The error is attributed to the outer event.
        self.assertTrue(emitter.emit("message", "hello"))
        self.assertEqual(
            exceptions, [('Exception in EventEmitter "message" event handler', error)]
        )

    @asynctest
    async def test_handler_error_with_error_listener(self) -> None:
        emitter = EventEmitter()
        error = Exception("some error")
        errors: list[Exception] = []
        exceptions = track_exceptions()
        emitter.on("error", errors.append)

        @emitter.on("message")
        def on_message(message: str) -> None:
            raise error

        # The error is reported, it is not an "error" event.
        self.assertTrue(emitter.emit("message", "hello"))
        self.assertEqual(errors, [])
        self.assertEqual(
            exceptions, [('Exception in EventEmitter "message" event handler', error)]
        )

    def test_handler_error_without_loop(self) -> None:
        emitter = EventEmitter()

        @emitter.on("message")
        def on_message(message: str) -> None:
            raise Exception("some error")

        with self.assertLogs("aiortc.eventemitter", level="ERROR") as cm:
            self.assertTrue(emitter.emit("message", "hello"))
        self.assertIn("Exception: some error", cm.output[0])
