"""In-process demo server control (thread-based uvicorn) so tests and the
pipeline can start/stop/flag-flip the target app."""

from __future__ import annotations

import socket
import threading
import time
from contextlib import closing

import uvicorn

from .app import create_app


def free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DemoServer:
    """Start the demo app on a free port with a set of defect flags.
    Restart with different flags to simulate app changes between runs."""

    def __init__(self, flags: set[str] | None = None, port: int | None = None):
        self.port = port or free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.flags = flags or set()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> DemoServer:
        config = uvicorn.Config(
            create_app(self.flags), host="127.0.0.1", port=self.port,
            log_level="warning", access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        self.wait_ready()
        return self

    def wait_ready(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
                sock.settimeout(0.2)
                if sock.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.05)
        raise RuntimeError(f"demo server not ready on {self.port}")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None

    def restart(self, flags: set[str]) -> None:
        self.stop()
        self.flags = flags
        self.start()

    def __enter__(self) -> DemoServer:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def serve_standalone() -> None:
    import os

    flags = {f.strip() for f in os.environ.get("WEBPROBE_DEMO_FLAGS", "").split(",") if f.strip()}
    port = int(os.environ.get("WEBPROBE_DEMO_PORT", "8901"))
    config = uvicorn.Config(create_app(flags), host="127.0.0.1", port=port, log_level="info")
    uvicorn.Server(config).run()


if __name__ == "__main__":
    serve_standalone()
