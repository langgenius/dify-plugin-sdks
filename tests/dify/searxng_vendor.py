"""Serve deterministic SearXNG search responses on the plugin runner's loopback."""

import argparse
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Search(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        target = urlsplit(self.path)
        if target.path == "/redirect":
            safe_query = target.query.replace("\r", "").replace("\n", "")
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/search?" + safe_query)
            self.end_headers()
            return
        params = parse_qs(target.query, keep_blank_values=True)
        query = params.get("q", [""])[0]
        status = HTTPStatus.OK
        if target.path == "/deny" or query == "unavailable":
            status, body = HTTPStatus.FORBIDDEN, b"Access denied by fixture"
        elif target.path == "/instance/search" and params.get("instance") != ["local"]:
            status, body = HTTPStatus.FORBIDDEN, b"Instance query missing"
        else:
            items = (
                []
                if query == "empty"
                else [{"title": title, "params": params} for title in ("One", "二")]
            )
            body = json.dumps({"results": items}, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Search) as server:
        server.serve_forever()
