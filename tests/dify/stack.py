"""Create settings and initialize the admin account for a local product test stack."""

import argparse
import json
import os
import secrets
import socket
import time
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPException
from pathlib import Path


def prepare(path: Path) -> None:
    ports = {}
    with ExitStack() as sockets:
        for name in ("API_PORT", "DAEMON_PORT", "DB_PORT", "REDIS_PORT"):
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports[name] = sock.getsockname()[1]
        settings = {
            **ports,
            "COMPOSE_PROJECT_NAME": f"dify_sdk_{secrets.token_hex(5)}",
            "API_URL": f"http://127.0.0.1:{ports['API_PORT']}",
            "PLUGIN_DAEMON_URL": f"http://127.0.0.1:{ports['DAEMON_PORT']}",
            "DB_HOST": "127.0.0.1",
            "DB_USERNAME": "postgres",
            "DB_DATABASE": "dify",
            "REDIS_HOST": "127.0.0.1",
            "SETUP_EMAIL": "async-sdk@example.test",
        }
        for key in (
            "DB_PASSWORD",
            "REDIS_PASSWORD",
            "PLUGIN_DAEMON_KEY",
            "INNER_API_KEY_FOR_PLUGIN",
            "SECRET_KEY",
        ):
            settings[key] = secrets.token_hex(32)
        settings["SETUP_PASSWORD"] = "Sdk1" + secrets.token_hex(24)
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as output:
            output.writelines(f"{key}={value}\n" for key, value in settings.items())


def bootstrap(path: Path) -> None:
    settings = dict(
        line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
    )
    port = int(settings["API_PORT"])
    deadline = time.monotonic() + 180
    while True:
        api = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            api.request("GET", "/console/api/setup")
            response = api.getresponse()
            if response.status == 200:
                state = json.loads(response.read())["step"]
                break
        except (OSError, HTTPException):
            pass
        finally:
            api.close()
        if time.monotonic() >= deadline:
            msg = f"Dify setup endpoint did not become ready on port {port}"
            raise TimeoutError(msg)
        time.sleep(1)
    if state == "finished":
        return
    data = {
        "email": settings["SETUP_EMAIL"],
        "password": settings["SETUP_PASSWORD"],
        "name": "SDK Test",
        "language": "en-US",
    }
    try:
        api.request(
            "POST",
            "/console/api/setup",
            json.dumps(data),
            {"Content-Type": "application/json"},
        )
        response = api.getresponse()
        if (
            response.status != 201
            or json.loads(response.read()).get("result") != "success"
        ):
            msg = f"Dify account setup failed with HTTP {response.status}"
            raise RuntimeError(msg)
    finally:
        api.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "bootstrap"])
    parser.add_argument("host_env", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.host_env)
    else:
        bootstrap(args.host_env)
