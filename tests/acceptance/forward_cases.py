"""Requests and expected results for the 38 forward actions in dify-plugin 0.11.1."""

CREDENTIALS = {"api_key": "valid"}
SUBSCRIPTION = {
    "endpoint": "https://plugin.invalid/events",
    "expires_at": 100,
    "parameters": {"event": "echo"},
    "properties": {"external_id": "subscription"},
}


def raw_request(path: str, body: bytes = b"", method: str = "POST") -> str:
    return (
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode().hex() + body.hex()


# Wire names and request fields follow daemon access_types/access.go and requests/.
CASES: list[tuple[str, str, dict, list[dict]]] = [
    (
        "tool",
        "invoke_tool",
        {
            "provider": "contract",
            "tool": "echo",
            "tool_parameters": {"message": "hello"},
            "credential_type": "oauth2",
        },
        [
            {"type": "text", "message": {"text": "hello"}},
            {"type": "json", "message": {"json_object": {"echo": "hello"}}},
        ],
    ),
    ("tool", "validate_tool_credentials", {"provider": "contract"}, [{"result": True}]),
    (
        "tool",
        "get_tool_runtime_parameters",
        {"provider": "contract", "tool": "echo"},
        [
            {
                "parameters": [
                    {"name": "message", "type": "string", "required": True},
                    {"name": "wait_for_peer", "type": "boolean", "required": False},
                ]
            }
        ],
    ),
    (
        "agent_strategy",
        "invoke_agent_strategy",
        {
            "agent_strategy_provider": "contract_agents",
            "agent_strategy": "echo",
            "agent_strategy_params": {"message": "hello"},
        },
        [{"type": "text", "message": {"text": "hello"}}],
    ),
    (
        "endpoint",
        "invoke_endpoint",
        {
            "raw_http_request": raw_request("/echo/item", b"hello"),
            "settings": {"label": "setting"},
        },
        [{"status": 201, "result": b"hello".hex()}],
    ),
    (
        "oauth",
        "get_authorization_url",
        {
            "provider": "events",
            "redirect_uri": "https://plugin.invalid/callback",
            "system_credentials": {"client_id": "client"},
        },
        [
            {
                "authorization_url": "https://provider.invalid/authorize?redirect_uri=https%3A%2F%2Fplugin.invalid%2Fcallback&client_id=client"
            }
        ],
    ),
    (
        "oauth",
        "get_credentials",
        {
            "provider": "events",
            "redirect_uri": "https://plugin.invalid/callback",
            "system_credentials": {"client_id": "client"},
            "raw_http_request": raw_request("/callback?code=code", method="GET"),
        },
        [
            {
                "credentials": {
                    "access_token": "token-code",
                    "refresh_token": "refresh",
                },
                "expires_at": -1,
                "metadata": {},
            }
        ],
    ),
    (
        "oauth",
        "refresh_credentials",
        {
            "provider": "events",
            "redirect_uri": "https://plugin.invalid/callback",
            "system_credentials": {"client_id": "client"},
            "credentials": {"access_token": "old", "refresh_token": "refresh"},
        },
        [
            {
                "credentials": {
                    "access_token": "refreshed",
                    "refresh_token": "refresh",
                },
                "expires_at": -1,
            }
        ],
    ),
    (
        "oauth",
        "revoke_credentials",
        {
            "provider": "events",
            "system_credentials": {"client_id": "client"},
            "credentials": {"access_token": "token", "refresh_token": "refresh"},
        },
        [{"status": "revoked", "reason_code": None, "retryable": False}],
    ),
    (
        "datasource",
        "validate_datasource_credentials",
        {"provider": "website"},
        [{"result": True}],
    ),
    (
        "datasource",
        "invoke_website_datasource_get_crawl",
        {
            "provider": "website",
            "datasource": "echo",
            "datasource_parameters": {"url": "https://example.invalid/page"},
        },
        [
            {"result": {"status": "processing", "completed": 0}},
            {
                "result": {
                    "status": "completed",
                    "completed": 1,
                    "web_info_list": [
                        {
                            "source_url": "https://example.invalid/page",
                            "content": "page content",
                        }
                    ],
                },
            },
        ],
    ),
    (
        "datasource",
        "invoke_online_document_datasource_get_pages",
        {
            "provider": "documents",
            "datasource": "echo",
            "datasource_parameters": {"workspace": "selected", "limit": 0},
        },
        [
            {
                "result": [
                    {
                        "workspace_id": "workspace",
                        "pages": [{"page_id": "page", "page_name": "Example"}],
                    }
                ]
            }
        ],
    ),
    (
        "datasource",
        "invoke_online_document_datasource_get_page_content",
        {
            "provider": "documents",
            "datasource": "echo",
            "page": {"workspace_id": "workspace", "page_id": "page", "type": "page"},
        },
        [
            {
                "type": "variable",
                "message": {
                    "variable_name": "content",
                    "variable_value": "page content",
                },
            },
            {
                "type": "variable",
                "message": {"variable_name": "page_id", "variable_value": "page"},
            },
            {
                "type": "variable",
                "message": {
                    "variable_name": "workspace_id",
                    "variable_value": "workspace",
                },
            },
        ],
    ),
    (
        "datasource",
        "invoke_online_drive_browse_files",
        {
            "provider": "drive",
            "datasource": "echo",
            "request": {
                "bucket": "bucket",
                "prefix": "folder/",
                "max_keys": 20,
                "next_page_parameters": {},
            },
        },
        [
            {
                "result": [
                    {
                        "bucket": "bucket",
                        "files": [{"id": "file", "name": "example.txt"}],
                        "is_truncated": True,
                        "next_page_parameters": {"cursor": "next"},
                    }
                ]
            }
        ],
    ),
    (
        "datasource",
        "invoke_online_drive_download_file",
        {
            "provider": "drive",
            "datasource": "echo",
            "request": {"bucket": "bucket", "id": "file"},
        },
        [
            {
                "type": "blob",
                "message": {"blob": "ZGF0YQ=="},
                "meta": {"mime_type": "text/plain", "file_name": "example.txt"},
            },
        ],
    ),
    (
        "trigger",
        "invoke_trigger_event",
        {
            "provider": "events",
            "event": "echo",
            "subscription": SUBSCRIPTION,
            "raw_http_request": raw_request("/events", b'{"message":"hello"}'),
            "parameters": {"field": "message"},
            "payload": {"message": "hello"},
            "credential_type": "oauth2",
        },
        [
            {
                "variables": {
                    "payload": {"message": "hello"},
                    "parameters": {"field": "message"},
                    "body": '{"message":"hello"}',
                },
                "cancelled": False,
            }
        ],
    ),
    (
        "trigger",
        "validate_trigger_credentials",
        {"provider": "events"},
        [{"result": True}],
    ),
    (
        "trigger",
        "dispatch_trigger_event",
        {
            "provider": "events",
            "subscription": SUBSCRIPTION,
            "raw_http_request": raw_request(
                "/events", b'{"message":"hello","sender":"external-user"}'
            ),
            "credential_type": "oauth2",
        },
        [
            {
                "events": ["echo"],
                "payload": {"message": "hello", "sender": "external-user"},
                "user_id": "external-user",
            }
        ],
    ),
    (
        "trigger",
        "subscribe_trigger",
        {
            "provider": "events",
            "endpoint": "https://plugin.invalid/events",
            "parameters": {"event": "echo"},
            "credential_type": "api-key",
        },
        [
            {
                "subscription": {
                    **SUBSCRIPTION,
                    "properties": {
                        "external_id": "subscription",
                        "credential_type": "api-key",
                    },
                }
            }
        ],
    ),
    (
        "trigger",
        "unsubscribe_trigger",
        {
            "provider": "events",
            "subscription": SUBSCRIPTION,
            "credential_type": "api-key",
        },
        [{"subscription": {"success": True, "message": "subscription"}}],
    ),
    (
        "trigger",
        "refresh_trigger",
        {
            "provider": "events",
            "subscription": SUBSCRIPTION,
            "credential_type": "api-key",
        },
        [{"subscription": {**SUBSCRIPTION, "expires_at": 200}}],
    ),
    (
        "dynamic_parameter",
        "fetch_parameter_options",
        {
            "provider": "events",
            "provider_action": "provider",
            "parameter": "event",
            "credential_type": "api-key",
        },
        [{"options": [{"value": "echo", "label": {"en_US": "event"}}]}],
    ),
]

MODEL_CASES: list[tuple[str, str, dict, list[dict]]] = [
    (
        "validate_provider_credentials",
        "llm",
        {},
        [{"result": True, "credentials": CREDENTIALS}],
    ),
    (
        "validate_model_credentials",
        "llm",
        {},
        [{"result": True, "credentials": CREDENTIALS}],
    ),
    (
        "invoke_llm",
        "llm",
        {
            "prompt_messages": [{"role": "user", "content": "hello"}],
            "model_parameters": {"temperature": 0.5},
            "tools": [
                {
                    "name": "search",
                    "description": "Search",
                    "parameters": {"type": "object"},
                }
            ],
            "stop": ["END"],
            "stream": True,
        },
        [{"model": "echo", "delta": {"message": {"content": "hello"}}}],
    ),
    (
        "start_polling",
        "llm",
        {
            "prompt_messages": [{"role": "user", "content": "hello"}],
            "model_parameters": {"temperature": 0.5},
            "tools": [
                {
                    "name": "search",
                    "description": "Search",
                    "parameters": {"type": "object"},
                }
            ],
            "stop": ["END"],
            "stream": False,
            "json_schema": {"type": "object"},
        },
        [
            {
                "status": "running",
                "plugin_state": {
                    "model": "echo",
                    "content": "hello",
                    "json_schema": {"type": "object"},
                },
            }
        ],
    ),
    (
        "check_polling",
        "llm",
        {"plugin_state": {"content": "hello"}},
        [
            {
                "status": "succeeded",
                "result": {"model": "echo", "message": {"content": "hello"}},
            }
        ],
    ),
    (
        "get_llm_num_tokens",
        "llm",
        {"prompt_messages": [{"role": "user", "content": "hello"}], "tools": []},
        [{"num_tokens": 5}],
    ),
    (
        "invoke_text_embedding",
        "text-embedding",
        {"texts": ["hello"], "input_type": "query"},
        [{"model": "echo", "embeddings": [[5.0]]}],
    ),
    (
        "invoke_multimodal_embedding",
        "text-embedding",
        {
            "documents": [{"content": "hello", "content_type": "text"}],
            "input_type": "query",
        },
        [{"model": "echo", "embeddings": [[5.0]]}],
    ),
    (
        "get_text_embedding_num_tokens",
        "text-embedding",
        {"texts": ["hello"]},
        [{"num_tokens": [5]}],
    ),
    (
        "invoke_rerank",
        "rerank",
        {
            "query": "search query",
            "docs": ["first document", "second document"],
            "score_threshold": 0.5,
            "top_n": 1,
        },
        [
            {
                "model": "echo",
                "docs": [{"index": 0, "text": "first document", "score": 0.9}],
            }
        ],
    ),
    (
        "invoke_multimodal_rerank",
        "rerank",
        {
            "query": {"content": "search query", "content_type": "text"},
            "docs": [{"content": "first document", "content_type": "text"}],
            "score_threshold": 0.5,
            "top_n": 1,
        },
        [
            {
                "model": "echo",
                "docs": [{"index": 0, "text": "first document", "score": 0.9}],
            }
        ],
    ),
    (
        "invoke_tts",
        "tts",
        {"content_text": "hello", "voice": "echo", "tenant_id": "tenant"},
        [{"result": b"hello".hex(), "mime_type": "audio/wav"}],
    ),
    (
        "get_tts_model_voices",
        "tts",
        {"language": "en_US"},
        [{"voices": [{"name": "Echo", "value": "echo"}]}],
    ),
    (
        "invoke_speech2text",
        "speech2text",
        {"file": b"hello".hex()},
        [{"result": "hello"}],
    ),
    ("invoke_moderation", "moderation", {"text": "blocked"}, [{"result": True}]),
    (
        "get_ai_model_schemas",
        "llm",
        {},
        [{"model_schema": {"model": "echo", "model_type": "llm"}}],
    ),
]

CASES += [
    (
        "model",
        action,
        {
            "provider": "contract_models",
            "model_type": model_type,
            "model": "echo",
            **payload,
        },
        expected,
    )
    for action, model_type, payload, expected in MODEL_CASES
]
