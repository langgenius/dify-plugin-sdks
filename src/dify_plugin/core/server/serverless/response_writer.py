import time
from collections.abc import Callable
from contextvars import copy_context
from queue import Empty, Queue
from threading import Lock

from gevent import Greenlet, GreenletExit

from dify_plugin.core.server.__base.response_writer import ResponseWriter


class ServerlessResponseWriter(ResponseWriter):
    """
    Writer for a single plugin request
    """

    def __init__(self, queue: Queue) -> None:
        self.q = queue
        self.closed = False
        self._lock = Lock()
        self._task: Greenlet | None = None
        self._deadline: float | None = None
        self._timer: Greenlet | None = None

    def start_timeout(self, seconds: float) -> None:
        # The HTTP server may stop pulling the response iterator mid-stream.
        self._deadline = time.monotonic() + seconds
        self._timer = Greenlet.spawn_later(seconds, self.close, expired=True)

    def remaining_time(self) -> float:
        if self._deadline is None:
            return float("inf")
        return max(0.0, self._deadline - time.monotonic())

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.kill(block=False)
            self._timer = None

    def execute(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if self.closed or self.remaining_time() == 0:
                return
            task = self._task = Greenlet.spawn(copy_context().run, callback)
        try:
            result = task.get()
            # gevent returns GreenletExit as a successful task result.
            if isinstance(result, GreenletExit) and not self.closed:
                raise result
        finally:
            with self._lock:
                self._task = None
            task.kill(block=False)

    def write(self, data: bytes) -> None:
        with self._lock:
            if not self.closed:
                self.q.put(data)

    def done(self) -> None:
        with self._lock:
            if not self.closed:
                self.closed = True
                # Only a producer that finished on time may drain past the deadline.
                if self.remaining_time() > 0:
                    self._deadline = None
                self._cancel_timer()
                self.q.put(None)

    def close(self, *, expired: bool = False) -> None:
        with self._lock:
            if expired and self.closed:
                return
            self.closed = True
            if expired:
                self._deadline = time.monotonic()
                self._timer = None
            else:
                self._cancel_timer()
            task = self._task
            while True:
                try:
                    self.q.get_nowait()
                except Empty:
                    break
            if expired:
                self.q.put(None)
        if task is not None:
            task.kill(block=False)
