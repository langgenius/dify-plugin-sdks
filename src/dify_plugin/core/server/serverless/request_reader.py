import logging
import socket
import sys
import threading
from collections.abc import Generator
from queue import Empty, Queue

import gevent.socket
from flask import Flask, request
from gevent.pywsgi import WSGIServer
from werkzeug.serving import BaseWSGIServer, make_server

from dify_plugin.core.entities.plugin.io import (
    PluginInStream,
    PluginInStreamEvent,
)
from dify_plugin.core.server.__base.request_reader import RequestReader
from dify_plugin.core.server.serverless.response_writer import ServerlessResponseWriter

logger = logging.getLogger(__name__)


class ServerlessRequestReader(RequestReader):
    def __init__(
        self,
        host: str = "0.0.0.0",  # ruff:ignore[hardcoded-bind-all-interfaces]
        port: int = 8080,
        worker_class: str = "gevent",
        *,
        workers: int = 5,
        worker_connections: int = 1000,
        threads: int = 5,
        max_single_connection_lifetime: int = 300,
        max_total_connection_lifetime: int | None = None,
    ) -> None:
        """
        Initialize the ServerlessStream and wait for jobs
        """
        super().__init__()
        self.app = Flask(__name__)
        self.host = host
        self.port = port
        self.workers = workers
        self.worker_class = worker_class
        self.threads = threads
        self.worker_connections = worker_connections
        self.max_single_connection_lifetime = max_single_connection_lifetime
        self.max_total_connection_lifetime = max_total_connection_lifetime
        self.request_queue = Queue[PluginInStream | None]()
        self._shutdown = threading.Event()
        self._http_server: BaseWSGIServer | None = None

    def _read_stream(self) -> Generator[PluginInStream, None, None]:
        """
        Read request from http server
        """
        while (message := self.request_queue.get()) is not None:
            yield message

    def close(self) -> None:
        super().close()
        self.request_queue.put(None)
        self._shutdown.set()
        with self.lock:
            server, self._http_server = self._http_server, None
        if server is not None:
            server.shutdown()

    def handler(self) -> tuple[Generator[str, None, None], int] | tuple[str, int]:
        queue: Queue[str | None] = Queue()
        writer = ServerlessResponseWriter(queue)
        try:
            data = request.get_json()
            plugin_in = PluginInStream(
                event=PluginInStreamEvent.value_of(data["event"]),
                session_id=data["session_id"],
                conversation_id=data.get("conversation_id"),
                message_id=data.get("message_id"),
                app_id=data.get("app_id"),
                endpoint_id=data.get("endpoint_id"),
                data=data["data"],
                context=data.get("context"),
                reader=self,
                writer=writer,
            )
            if self.max_total_connection_lifetime is not None:
                writer.start_timeout(self.max_total_connection_lifetime)
            self.request_queue.put(plugin_in)
        except Exception:
            writer.close()
            logger.exception("Failed to accept serverless request")
            return "Internal Server Error", 500

        def generate() -> Generator[str, None, None]:
            try:
                yield ""
                while True:
                    # Only waiting for a new chunk counts as idle time.
                    wait = min(
                        self.max_single_connection_lifetime, writer.remaining_time()
                    )
                    try:
                        response = queue.get(timeout=max(0, wait))
                    except Empty:
                        break

                    if writer.remaining_time() == 0:
                        break
                    if response is None:
                        return
                    yield response
            finally:
                writer.close()

            if writer.remaining_time() == 0:
                logger.warning("Serverless request ended due to total_timeout")
                error_type = "RequestTotalTimeout"
                message = "Serverless request exceeded its total timeout"
            else:
                logger.warning("Serverless request ended due to idle_timeout")
                error_type = "RequestIdleTimeout"
                message = "Serverless request exceeded its idle timeout"
            # The daemon treats EOF after partial output as successful completion.
            yield writer.session_message_text(
                plugin_in.session_id,
                writer.stream_error_object({
                    "error_type": error_type,
                    "message": message,
                }),
            )
            yield writer.session_message_text(
                plugin_in.session_id, writer.stream_end_object()
            )

        response = generate()
        # Arm cleanup before Flask receives the response iterator.
        next(response)
        return response, 200

    def health(self) -> tuple[str, int]:
        return "OK", 200

    def _run(self) -> None:
        self.app.route("/invoke", methods=["POST"])(self.handler)
        self.app.route("/health", methods=["GET"])(self.health)

        if socket.socket is gevent.socket.socket:
            server = WSGIServer((self.host, self.port), self.app)
            sys.stdout.write(
                "* Serving Flask app "
                "'dify_plugin.core.server.serverless.request_reader'\n"
            )
            sys.stdout.write(
                f"* Running on http://{self.host}:{self.port} (Press CTRL+C to quit)\n"
            )
            sys.stdout.write("* Server Worker: gevent.wsgi.WSGIServer\n")
            sys.stdout.flush()
            try:
                with self.lock:
                    if self._closed:
                        return
                    server.start()
                self._shutdown.wait()
            finally:
                server.stop()
        else:
            server = make_server(self.host, self.port, self.app, threaded=True)
            with self.lock:
                if self._closed:
                    server.server_close()
                    return
                self._http_server = server
            server.serve_forever()

    def launch(self) -> None:
        """
        Launch server
        """
        threading.Thread(target=self._run).start()
