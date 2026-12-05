from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dify_plugin_async import Tool, ToolMessage


def messages(tool: Tool, outcome: str) -> Iterator[ToolMessage]:
    if outcome == "empty":
        return
    text = tool.create_text_message("搜索")
    yield text
    if outcome == "recovered":
        return
    if outcome == "invalid-text":
        yield tool.create_text_message(20)
        return
    if outcome == "invalid-type":
        yield type(text)(type="unknown", message={"text": "invalid"})
        return
    if outcome == "error":
        msg = "The tool stopped"
        raise ValueError(msg)
    if outcome == "invalid":
        yield tool.create_stream_variable_message("answer", 42)
        return
    yield tool.create_json_message(json=[{"published": date(2026, 1, 1)}, None])
    yield tool.create_link_message("https://example.org/source")
    yield tool.create_image_message("https://example.org/image.png")
    yield type(text)(type="image_link", message={"text": "https://example.org/photo"})
    yield type(text)(
        type="binary_link", message={"text": "https://example.org/document"}
    )
    yield type(text)(type="file", message=None, meta={"file_name": "notes"})
    yield type(text)(type="text", message=None)
    yield tool.create_variable_message("matches", [])
    yield tool.create_stream_variable_message("answer", "")
    parent = tool.create_log_message("search", {}, status="start")
    yield parent
    child = tool.create_log_message(
        "fetch",
        {"page": 1},
        status="start",
        parent=parent,
        metadata={"provider": "local"},
    )
    yield child
    yield tool.finish_log_message(child, status="error", error="unavailable")
    yield tool.finish_log_message(parent)
    yield tool.create_retriever_resource_message(
        [{"position": 1, "content": "match"}], "context"
    )
    yield tool.create_blob_message(b"")
    yield tool.create_blob_message(b"z", meta={"created": date(2026, 1, 1)})
    yield type(text)(
        type="blob",
        message={"blob": "AP8="},
        meta={"mime_type": "application/octet-stream"},
    )
    yield type(text)(
        type="blob_chunk",
        message={
            "id": "1234567890abcdef1234567890abcdef",
            "sequence": "0",
            "total_length": "0",
            "end": True,
            "blob": "",
        },
    )
