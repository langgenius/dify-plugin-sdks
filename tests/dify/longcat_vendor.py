"""Serve deterministic LongCat responses over loopback in the daemon's network."""

import argparse
import json
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_MODEL = "LongCat-2.0"
_USAGE = {"prompt_tokens": 1111, "completion_tokens": 222, "total_tokens": 1333}


class Vendor(BaseHTTPRequestHandler):
    def reply(self, status: int, payload: str, media: str) -> None:
        content = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/api/v1/chat/completions":
            self.send_error(404)
            return
        if self.headers.get("Authorization") != "Bearer fixture":
            self.reply(
                401, '{"error":{"message":"invalid fixture key"}}', "application/json"
            )
            return
        assert request["model"] == _MODEL
        case = self.headers.get("X-Case")
        if "stream" not in request:
            assert request["messages"] == [{"role": "user", "content": "ping"}]
            assert request["max_tokens"] == 5
        elif request.get("temperature") == 3:
            assert request["vendor_option"] == {"mode": "strict"}
            error = {"param": "temperature", "message": "temperature must be at most 1"}
            self.reply(
                400,
                json.dumps({"error": error}),
                "application/json",
            )
            return
        elif case == "mixed_estimate":
            assert request["messages"] == [
                {"role": "user", "content": [{"type": "text", "text": "x"}]}
            ]
            assert request["tools"] == [
                {
                    "type": "function",
                    "function": {
                        "name": "weather",
                        "description": "city name",
                        "parameters": {"type": "object"},
                    },
                }
            ]
        elif request["messages"] == [{"role": "user", "content": "say hello"}]:
            assert request["thinking"] == {"type": "enabled"}
            assert request["stop"] == ["END"]
            assert Decimal(str(request["temperature"])) == Decimal("0.5")
        else:
            # The Tool's reverse model call sends this prompt without parameters.
            assert request["messages"] == [{"role": "user", "content": "Hello"}]
            assert "thinking" not in request
        if case in {"401", "429", "503"}:
            self.reply(
                int(case),
                '{"error":{"message":"intentional vendor error"}}',
                "application/json",
            )
            return
        if case == "disconnect":
            self.close_connection = True
            return
        issues = {
            "invalid_json": ("{bad", "application/json"),
            "invalid_sse": ("data: {bad\n\n", "text/event-stream"),
            "early_eof": (
                'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
                "text/event-stream",
            ),
            "vendor_event": (
                'data: {"error":{"message":"model busy"}}\n\n',
                "text/event-stream",
            ),
            "vendor_body": ('{"error":{"message":"model busy"}}', "application/json"),
            "completion_on_chat": (
                '{"choices":[{"text":"wrong endpoint"}]}',
                "application/json",
            ),
        }
        if case in issues:
            body, media = issues[case]
            self.reply(200, body, media)
            return
        usage = {"completion_tokens": 2} if case == "mixed_estimate" else _USAGE
        if request.get("stream"):
            parts = [
                {
                    "delta": {"role": "assistant", "content": "hello "},
                    "finish_reason": None,
                },
                {"delta": {"content": "world"}, "finish_reason": None},
                {"delta": {}, "finish_reason": "stop"},
            ]
            events = [
                {"model": _MODEL, "choices": [{"index": 0, **part}]} for part in parts
            ]
            events[-1]["usage"] = usage
            self.reply(
                200,
                "".join("data: " + json.dumps(e) + "\n\n" for e in events)
                + "data: [DONE]\n\n",
                "text/event-stream",
            )
        else:
            choice = {
                "index": 0,
                "message": {"role": "assistant", "content": "hello world"},
                "finish_reason": "stop",
            }
            self.reply(
                200,
                json.dumps({
                    "model": _MODEL,
                    "object": "chat.completion",
                    "choices": [choice],
                    "usage": usage,
                }),
                "application/json",
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Vendor) as server:
        server.serve_forever()
