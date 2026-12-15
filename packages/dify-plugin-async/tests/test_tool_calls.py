from __future__ import annotations

import json
from collections.abc import Iterable
from itertools import batched, pairwise
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from dify_plugin_async.tool_calls import (
    CompletedToolCall,
    ToolCallBuffer,
    complete_tool_calls,
    declared_tool_names,
)


def _complete(
    batches: Iterable[object],
    *,
    allowed_names: frozenset[str] = frozenset(),
    default_id: str | None = None,
) -> list[tuple[str | None, str, str]]:
    buf = ToolCallBuffer(allowed_names)
    for batch in batches:
        buf.add(batch)
    return [
        (c.get("id"), c["function"]["name"], c["function"]["arguments"])
        for c in buf.complete(default_id=default_id)
    ]


@given(
    calls=st.dictionaries(
        st.integers(0, 65535),
        st.tuples(st.text(max_size=40), st.booleans()),
        min_size=2,
        max_size=4,
    ),
    data=st.data(),
)
def test_interleaved_indexed_calls_preserve_arguments_and_order(
    calls: dict[int, tuple[str, bool]], data: st.DataObject
) -> None:
    buf = ToolCallBuffer()
    buf.add([{"index": index} for index in calls])
    expected: dict[int, CompletedToolCall] = {}
    streams = {}
    schedule = []
    for index, (text, has_id) in calls.items():
        name = f"tool_{index}"
        arguments = json.dumps({"text": text, "index": index}, ensure_ascii=False)
        expected[index] = {
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }
        cuts = data.draw(
            st.sets(st.integers(1, len(arguments) - 1), min_size=1, max_size=6)
        )
        parts = [
            {"arguments": arguments[start:end]}
            for start, end in pairwise([0, *sorted(cuts), len(arguments)])
        ]
        position = st.integers(0, len(parts) - 1)
        parts[data.draw(position)]["name"] = name
        pieces: list[dict[str, object]] = [
            {"index": index, "function": part} for part in parts
        ]
        if has_id:
            call_id = f"call_{index}"
            expected[index]["id"] = call_id
            pieces[data.draw(position)]["id"] = call_id
        streams[index] = iter(pieces)
        schedule.extend([index] * len(pieces))

    # Shuffle the streams while consuming each stream in its original order.
    order = data.draw(st.permutations(schedule))
    for batch in batched(order, data.draw(st.integers(1, 4))):
        buf.add([next(streams[index]) for index in batch])
    assert buf.complete() == [expected[index] for index in dict.fromkeys(order)]


@pytest.mark.timeout(5)
def test_fragmented_arguments_are_parsed_once() -> None:
    buf = ToolCallBuffer()
    chunk = "a" * 999 + "}"
    with patch("dify_plugin_async.tool_calls.json.loads", wraps=json.loads) as loads:
        buf.add([
            {"index": 0, "id": "A", "function": {"name": "big", "arguments": '{"s":"'}}
        ])
        for _ in range(10_000):
            buf.add([{"index": 0, "function": {"arguments": chunk}}])
        buf.add([{"index": 0, "function": {"arguments": '"}'}}])
        calls = buf.complete()
    loads.assert_called_once()
    assert json.loads(calls[0]["function"]["arguments"]) == {"s": chunk * 10_000}


@pytest.mark.timeout(5)
def test_undeclared_name_in_many_small_fragments() -> None:
    buf = ToolCallBuffer(frozenset({"get_weather"}))
    buf.add([{"index": 0, "id": "N", "function": {"name": "a", "arguments": "{}"}}])
    for _ in range(100_000):
        buf.add([{"index": 0, "function": {"name": "x"}}])
    named = buf.complete()
    assert len(named[0]["function"]["name"]) == 100_001


@pytest.mark.timeout(5)
def test_declared_name_streamed_one_character_at_a_time() -> None:
    long_name = "a" * 50_000
    buf = ToolCallBuffer(frozenset({long_name}))
    for ch in long_name:
        buf.add([{"id": "call_1", "function": {"name": ch, "arguments": ""}}])
    buf.add([{"id": "call_1", "function": {"arguments": "{}"}}])
    calls = buf.complete()
    assert [
        (c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls
    ] == [("call_1", long_name, "{}")]


@pytest.mark.timeout(5)
def test_anonymous_continuation_after_many_calls_without_arguments() -> None:
    buf = ToolCallBuffer()
    for i in range(50_000):
        buf.add([{"id": f"z{i}", "function": {"name": "noop", "arguments": ""}}])
    buf.add([{"id": "live", "function": {"name": "go", "arguments": '{"k":'}}])
    buf.add([{"function": {"arguments": "1}"}}])
    result = buf.complete()
    assert len(result) == 50_001
    assert result[-1]["id"] == "live"
    assert result[-1]["function"]["arguments"] == '{"k":1}'


@pytest.mark.timeout(5)
def test_many_anonymous_fragments_follow_the_only_unclaimed_call() -> None:
    buf = ToolCallBuffer()
    explicit_count = 500
    anon_count = 500
    buf.add([
        {
            "index": i,
            "id": f"c{i}",
            "function": {"name": "fn", "arguments": '{"v":"'},
        }
        for i in range(explicit_count + 1)
    ])
    buf.add([
        *({"index": i, "function": {"arguments": "e"}} for i in range(explicit_count)),
        *({"function": {"arguments": "a"}} for _ in range(anon_count)),
    ])
    buf.add([
        {"index": i, "function": {"arguments": '"}'}} for i in range(explicit_count + 1)
    ])
    calls = buf.complete()
    assert len(calls) == explicit_count + 1
    assert calls[explicit_count]["function"]["arguments"] == (
        '{"v":"' + "a" * anon_count + '"}'
    )


def test_trailing_garbage_keeps_a_call_closed() -> None:
    res = _complete([
        [{"index": 0, "id": "A", "function": {"name": "a", "arguments": '{"a":1}'}}],
        [{"index": 0, "function": {"arguments": "x"}}],
        [{"index": 1, "id": "B", "function": {"name": "b", "arguments": '{"k":'}}],
        [{"function": {"arguments": "2}"}}],
    ])
    assert res == [("B", "b", '{"k":2}')]


@pytest.mark.parametrize("broken", ["{]", r"{\}", "}", "bad", "NaN"])
def test_malformed_arguments_do_not_claim_a_continuation(broken: str) -> None:
    assert _complete([
        [{"index": 0, "id": "A", "function": {"name": "a", "arguments": broken}}],
        [{"index": 1, "id": "B", "function": {"name": "b", "arguments": '{"ok":'}}],
        [{"function": {"arguments": "true}"}}],
    ]) == [("B", "b", '{"ok":true}')]


def test_escaped_quotes_and_backslashes_across_empty_fragments() -> None:
    escaped = _complete([
        [{"index": 0, "id": "A", "function": {"name": "a", "arguments": '{"s":"\\'}}],
        [{"index": 0, "function": {"arguments": ""}}],
        [{"index": 0, "function": {"arguments": '"x\\'}}],
        [{"index": 0, "function": {"arguments": '\\"}'}}],
    ])
    assert escaped == [("A", "a", '{"s":"\\"x\\\\"}')]
    assert json.loads(escaped[0][2]) == {"s": '"x\\'}


def test_escaped_newline_across_fragments() -> None:
    split_nl = _complete([
        [{"index": 0, "id": "A", "function": {"name": "a", "arguments": '{"s":"\\'}}],
        [{"index": 0, "function": {"arguments": 'n"}'}}],
    ])
    assert json.loads(split_nl[0][2]) == {"s": "\n"}


def test_top_level_string_closes_before_anonymous_continuation() -> None:
    top_str = _complete([
        [{"index": 0, "id": "A", "function": {"name": "a", "arguments": '"hi"'}}],
        [{"index": 1, "id": "B", "function": {"name": "b", "arguments": '{"n":'}}],
        [{"function": {"arguments": "7}"}}],
    ])
    assert top_str == [("A", "a", '"hi"'), ("B", "b", '{"n":7}')]


def test_escaped_brackets_in_nested_json() -> None:
    nested = _complete([
        [
            {
                "index": 0,
                "id": "A",
                "function": {
                    "name": "complex",
                    "arguments": r'{"a":[{"b":[1,2]},{"c":"}]\"\\"}]}',
                },
            }
        ],
        [{"index": 1, "id": "B", "function": {"name": "next", "arguments": '{"k":'}}],
        [{"function": {"arguments": "1}"}}],
    ])
    assert nested == [
        ("A", "complex", r'{"a":[{"b":[1,2]},{"c":"}]\"\\"}]}'),
        ("B", "next", '{"k":1}'),
    ]


def test_anonymous_continuation_preserves_spaces_inside_strings() -> None:
    res = _complete([
        [
            {"function": {"name": "search", "arguments": '{"q":"'}},
            {"function": {"arguments": "   "}},
            {"function": {"arguments": 'hi"}'}},
        ]
    ])
    assert len(res) == 1
    assert res[0][1:] == ("search", '{"q":"   hi"}')


def test_anonymous_whitespace_keeps_empty_arguments() -> None:
    assert _complete([
        [{"id": "A", "function": {"name": "get_time", "arguments": ""}}],
        [{"function": {"arguments": "   \t\n"}}],
    ]) == [("A", "get_time", "")]


def test_explicit_leading_whitespace_is_preserved() -> None:
    assert _complete([
        [{"index": 0, "id": "A", "function": {"name": "ws", "arguments": "   "}}],
        [{"index": 0, "function": {"arguments": "{}"}}],
    ]) == [("A", "ws", "   {}")]


def test_buffered_calls_ignore_invalid_types() -> None:
    completed = complete_tool_calls([
        {"id": "bad1", "type": [], "function": {"name": "a", "arguments": "{}"}},
        {"id": "bad2", "type": {}, "function": {"name": "b", "arguments": "{}"}},
        {"id": "ok1", "type": "", "function": {"name": "c", "arguments": "{}"}},
        {"id": "ok2", "type": None, "function": {"name": "d", "arguments": "{}"}},
    ])
    assert [(c["id"], c["function"]["name"]) for c in completed] == [
        ("ok1", "c"),
        ("ok2", "d"),
    ]


@pytest.mark.parametrize("invalid_type", [[], {}, "custom", False])
def test_invalid_type_cannot_be_overwritten(invalid_type: object) -> None:
    assert _complete([
        [
            {
                "index": 0,
                "id": "A",
                "type": "function",
                "function": {"name": "a", "arguments": "{"},
            },
            {
                "index": 1,
                "id": "B",
                "type": invalid_type,
                "function": {"name": "b", "arguments": "{"},
            },
        ],
        [
            {"index": 0, "type": "", "function": {"arguments": "}"}},
            {"index": 1, "type": "function", "function": {"arguments": "}"}},
        ],
    ]) == [("A", "a", "{}")]


@pytest.mark.parametrize("invalid_argument", [{}, [], False, 0])
def test_invalid_arguments_cannot_be_overwritten(invalid_argument: object) -> None:
    assert _complete([
        [
            {"id": "A", "function": {"name": "a", "arguments": "{"}},
            {"id": "B", "function": {"name": "b", "arguments": "{"}},
        ],
        [
            {"id": "A", "function": {"arguments": None}},
            {"id": "B", "function": {"arguments": invalid_argument}},
        ],
        [
            {"id": "A", "type": None, "function": {"arguments": "}"}},
            {"id": "B", "function": {"arguments": "}"}},
        ],
    ]) == [("A", "a", "{}")]


def test_invalid_name_disqualifies_an_unindexed_call() -> None:
    assert (
        _complete([
            [{"id": "A", "function": {"name": "weather", "arguments": "{"}}],
            [{"id": "A", "function": {"name": 123, "arguments": "}"}}],
        ])
        == []
    )


def test_invalid_name_cannot_be_overwritten() -> None:
    assert (
        _complete([
            [{"index": 0, "id": "A", "function": {"name": 123, "arguments": "{"}}],
            [{"index": 0, "function": {"name": "ignored", "arguments": "}"}}],
        ])
        == []
    )


@pytest.mark.parametrize(
    ("first_id", "second_id", "expected"),
    [(None, None, "tool_call_id"), ("srv-1", None, "srv-1"), (None, "srv-2", "srv-2")],
)
def test_server_id_takes_precedence_over_default(
    first_id: str | None, second_id: str | None, expected: str
) -> None:
    assert _complete(
        [
            [{"index": 0, "id": first_id, "function": {"name": "f", "arguments": "{"}}],
            [{"index": 0, "id": second_id, "function": {"arguments": "}"}}],
        ],
        default_id="tool_call_id",
    ) == [(expected, "f", "{}")]


def test_conflicting_ids_for_one_index() -> None:
    with pytest.raises(ValueError, match="Conflicting tool call IDs for index 0"):
        _complete([
            [{"index": 0, "id": "A"}],
            [{"index": 0, "id": "B"}],
        ])


def test_conflicting_indices_for_one_id() -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: dup"):
        _complete([
            [{"index": 0, "id": "dup", "function": {"name": "a", "arguments": "{}"}}],
            [{"index": 1, "id": "dup", "function": {"name": "b", "arguments": "{}"}}],
        ])


def test_duplicate_ids_in_buffered_calls() -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: dup"):
        complete_tool_calls([
            {"id": "dup", "function": {"name": "a", "arguments": "{}"}},
            {"id": "dup", "function": {"name": "b", "arguments": "{}"}},
        ])


def test_declared_names_from_tools_and_legacy_functions() -> None:
    assert declared_tool_names({
        "tools": [{"function": {"name": "a"}}, {"function": {"name": ""}}, "bad"],
        "functions": [{"name": "b"}, {"name": 123}],
    }) == frozenset({"a", "b"})


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("weather", "weather", "weather"),
        ("get", "get_weather", "get_weather"),
        ("lookup_", "weather", "lookup_weather"),
    ],
)
def test_unindexed_name_fragments(first: str, second: str, expected: str) -> None:
    assert _complete(
        [
            [{"id": "A", "function": {"name": first, "arguments": "{"}}],
            [{"id": "A", "function": {"name": second, "arguments": "}"}}],
        ],
        allowed_names=frozenset({"lookup_weather", "get_weather"}),
    ) == [("A", expected, "{}")]


@pytest.mark.parametrize("index", [None, 0])
@pytest.mark.parametrize("extra", [{}, {"arguments": None}, {"arguments": ""}])
def test_name_echo_after_complete_arguments(index: int | None, extra: dict) -> None:
    assert _complete([
        [
            {
                "id": "A",
                "index": index,
                "function": {"name": "weather", "arguments": "{}"},
            }
        ],
        [{"id": "A", "function": {"name": " weather ", **extra}}],
    ]) == [("A", "weather", "{}")]


@pytest.mark.parametrize("index", [None, 0])
@pytest.mark.parametrize("name", ["weather", "other"])
def test_another_call_with_the_same_id_is_rejected(
    index: int | None, name: str
) -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: A"):
        _complete([
            [
                {
                    "id": "A",
                    "index": index,
                    "function": {"name": "weather", "arguments": "{}"},
                }
            ],
            [{"id": "A", "function": {"name": name, "arguments": "{}"}}],
        ])


@pytest.mark.parametrize("pair_position", [0, 1, 2])
def test_id_only_name_fragments_use_the_known_index(pair_position: int) -> None:
    batches = [
        [{"id": "A", "function": {"name": "look_", "arguments": "{"}}],
        [{"id": "A", "function": {"name": "up", "arguments": "}"}}],
    ]
    batches.insert(pair_position, [{"id": "A", "index": 0}])
    assert _complete(batches) == [("A", "look_up", "{}")]


def test_arguments_can_precede_an_unindexed_name() -> None:
    assert _complete([
        [{"id": "A", "function": {"arguments": "{"}}],
        [{"id": "A", "function": {"name": "weather", "arguments": "}"}}],
    ]) == [("A", "weather", "{}")]


def test_anonymous_arguments_are_ambiguous_before_the_second_name_arrives() -> None:
    start = [
        {
            "id": "A",
            "index": 0,
            "function": {"name": "send", "arguments": '{"amount":'},
        },
        {"id": "B", "index": 1, "function": {"arguments": '{"limit":'}},
    ]
    digit = {"function": {"arguments": "1"}}
    end = [
        {"index": 0, "function": {"arguments": "0}"}},
        {"index": 1, "function": {"name": "check", "arguments": "0}"}},
    ]
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([start, [digit], end])
    assert _complete([start, [{"index": 1, **digit}], end]) == [
        ("A", "send", '{"amount":0}'),
        ("B", "check", '{"limit":10}'),
    ]


@pytest.mark.parametrize("header", [{}, {"function": {"arguments": " \t\n"}}])
def test_empty_headers_do_not_claim_anonymous_arguments(header: dict) -> None:
    assert _complete([
        [
            {"id": "A", "index": 0, "function": {"name": "send", "arguments": "["}},
            {"id": "B", "index": 1, **header},
        ],
        [{"function": {"arguments": "1]"}}],
    ]) == [("A", "send", "[1]")]


def test_indexed_name_fragments_in_one_batch() -> None:
    assert _complete([
        [
            {"index": 0, "id": "A", "function": {"name": "lookup_", "arguments": "{"}},
            {"index": 0, "function": {"name": "weather", "arguments": "}"}},
        ],
    ]) == [("A", "lookup_weather", "{}")]


def test_duplicate_unindexed_id_without_arguments() -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: dup"):
        _complete([
            [{"id": "dup", "function": {"name": "ping", "arguments": ""}}],
            [{"id": "dup", "function": {"name": "pong", "arguments": ""}}],
        ])


def test_oversized_name_cannot_reuse_an_unindexed_id() -> None:
    allowed = frozenset({"lookup_weather"})
    with pytest.raises(ValueError, match="Duplicate tool call ID: A"):
        _complete(
            [
                [{"id": "A", "function": {"name": "lookup_", "arguments": "{"}}],
                [{"id": "A", "function": {"name": "x" * 200_000, "arguments": "}"}}],
            ],
            allowed_names=allowed,
        )


@pytest.mark.parametrize("name", ["lookup_weather", "x" * 100])
def test_repeated_full_name_is_kept_once(name: str) -> None:
    assert _complete(
        [
            [{"index": 0, "id": "A", "function": {"name": name, "arguments": "{"}}],
            [{"index": 0, "function": {"name": name, "arguments": "}"}}],
        ],
        allowed_names=frozenset({"lookup_weather"}),
    ) == [("A", name, "{}")]


def test_indexed_name_preserves_a_fragment_outside_the_declared_prefix() -> None:
    allowed = frozenset({"lookup_weather"})
    broken = _complete(
        [
            [
                {
                    "index": 0,
                    "id": "A",
                    "function": {"name": "lookup_", "arguments": "{"},
                }
            ],
            [{"index": 0, "function": {"name": "z"}}],
            [{"index": 0, "function": {"name": "weather", "arguments": "}"}}],
        ],
        allowed_names=allowed,
    )
    assert broken == [("A", "lookup_zweather", "{}")]


def test_unindexed_name_outside_the_declared_prefix_is_ambiguous() -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: A"):
        _complete(
            [
                [{"id": "A", "function": {"name": "lookup_", "arguments": "{"}}],
                [{"id": "A", "function": {"name": "z"}}],
                [{"id": "A", "function": {"name": "weather", "arguments": "}"}}],
            ],
            allowed_names=frozenset({"lookup_weather"}),
        )


def test_unindexed_name_cannot_restart_with_a_shorter_prefix() -> None:
    with pytest.raises(ValueError, match="Duplicate tool call ID: A"):
        _complete(
            [
                [{"id": "A", "function": {"name": "get_weather", "arguments": "{"}}],
                [{"id": "A", "function": {"name": "get", "arguments": "}"}}],
            ],
            allowed_names=frozenset({"get_weather"}),
        )


def test_repeated_prefix_of_a_declared_name() -> None:
    assert _complete(
        [
            [{"index": 0, "id": "A", "function": {"name": "get", "arguments": "{"}}],
            [{"index": 0, "function": {"name": "get"}}],
            [{"index": 0, "function": {"name": "_weather", "arguments": "}"}}],
        ],
        allowed_names=frozenset({"get_weather"}),
    ) == [("A", "get_weather", "{}")]


def test_id_header_waits_for_its_named_call() -> None:
    assert _complete([
        [{"id": "A"}],
        [{"index": 0, "function": {"name": "w", "arguments": "{}"}}],
        [{"id": "A", "function": {"name": "t", "arguments": "{}"}}],
    ])[1] == ("A", "t", "{}")


def test_id_header_cannot_claim_an_index_paired_with_another_id() -> None:
    res = _complete([
        [{"id": "A"}],
        [{"index": 0, "function": {"name": "w", "arguments": "{"}}],
        [{"id": "B", "index": 0, "function": {"arguments": "}"}}],
    ])
    assert res == [("B", "w", "{}")]


def test_intervening_call_expires_an_unmatched_header() -> None:
    res_stale = _complete([
        [{"id": "A", "index": 0}],
        [{"id": "B", "index": 1, "function": {"name": "first", "arguments": "{}"}}],
        [{"function": {"name": "second", "arguments": "{}"}}],
    ])
    assert res_stale[0] == ("B", "first", "{}")
    assert res_stale[1][0] != "A"
    assert res_stale[1][1:] == ("second", "{}")


def test_invalid_header_cannot_claim_an_anonymous_call() -> None:
    res_bad = _complete([
        [{"id": "A", "type": "custom"}],
        [{"function": {"name": "ok", "arguments": "{}"}}],
    ])
    assert len(res_bad) == 1
    assert res_bad[0][0] != "A"


def test_id_header_claims_an_anonymous_name_before_arguments() -> None:
    assert _complete([
        [{"id": "A"}],
        [{"function": {"name": "w", "arguments": '{"c":'}}],
        [{"id": "A", "function": {"arguments": '"NY"}'}}],
    ]) == [("A", "w", '{"c":"NY"}')]


def test_late_header_is_ambiguous_between_open_calls() -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [
                {"function": {"name": "a", "arguments": "["}},
                {"function": {"name": "b", "arguments": "["}},
            ],
            [{"id": "C", "index": 2}],
            [{"index": 2, "function": {"arguments": "]"}}],
        ])


@pytest.mark.parametrize("continuation", [{"index": 1}, {}])
def test_header_cannot_claim_a_different_index(continuation: dict) -> None:
    assert _complete(
        [
            [{"index": 0, "id": "old"}],
            [{"index": 1, "function": {"name": "a", "arguments": "{"}}],
            [{**continuation, "function": {"arguments": "}"}}],
        ],
        default_id="d",
    ) == [("d", "a", "{}")]


def test_wrong_name_cannot_complete_an_open_call_with_a_late_id() -> None:
    calls = _complete([
        [{"index": 0, "function": {"name": "read", "arguments": "{"}}],
        [{"id": "other", "function": {"name": "send", "arguments": "}"}}],
        [{"index": 0, "function": {"arguments": "}"}}],
    ])
    assert calls == [(None, "read", "{}")]


def test_late_id_pairing_protects_an_open_call_from_unrelated_fragments() -> None:
    calls = _complete([
        [{"index": 0, "function": {"name": "first", "arguments": '{"a":'}}],
        [{"id": "call_b", "function": {"arguments": "9}"}}],
        [{"index": 0, "id": "call_a", "function": {"arguments": "1}"}}],
    ])
    assert calls == [("call_a", "first", '{"a":1}')]


def test_late_id_pairing_reserves_an_index_header() -> None:
    calls = _complete([
        [{"index": 0}],
        [{"id": "call_b", "function": {"name": "second", "arguments": "{}"}}],
        [
            {
                "index": 0,
                "id": "call_a",
                "function": {"name": "first", "arguments": "{}"},
            }
        ],
    ])
    assert calls == [("call_b", "second", "{}"), ("call_a", "first", "{}")]


def test_late_id_pairing_selects_the_anonymous_call() -> None:
    calls = _complete([
        [{"id": "call_a", "function": {"name": "first", "arguments": '{"a":'}}],
        [{"function": {"name": "second", "arguments": '{"b":'}}],
        [{"index": 1, "function": {"arguments": "2}"}}],
        [{"index": 1, "id": "call_b"}],
        [{"id": "call_a", "function": {"arguments": "1}"}}],
    ])
    assert calls == [
        ("call_a", "first", '{"a":1}'),
        ("call_b", "second", '{"b":2}'),
    ]


@pytest.mark.parametrize(
    ("first", "late"), [({"id": "A"}, {"index": 0}), ({"index": 0}, {"id": "A"})]
)
@pytest.mark.parametrize(
    ("continuation", "arguments"),
    [
        ({"arguments": "1}"}, '{"a":1}'),
        ({"name": " alpha ", "arguments": '{"x":1}}'}, '{"a":{"x":1}}'),
    ],
)
def test_late_key_in_a_parallel_batch(
    first: dict, late: dict, continuation: dict, arguments: str
) -> None:
    start = [
        {**first, "function": {"name": "alpha", "arguments": '{"a":'}},
        {"id": "B", "index": 1, "function": {"name": "beta", "arguments": '{"b":'}},
    ]
    a = {**late, "function": continuation}
    b = {"index": 1, "function": {"arguments": "2}"}}
    expected = [("A", "alpha", arguments), ("B", "beta", '{"b":2}')]
    assert _complete([start, [a, b]]) == expected
    assert _complete([start, [b, a]]) == expected


def test_late_key_reserves_its_call_before_anonymous_arguments() -> None:
    start = [
        {"id": "A", "function": {"name": "a", "arguments": "["}},
        {"index": 1, "function": {"name": "b", "arguments": "["}},
    ]
    end = [
        {"function": {"arguments": "2]"}},
        {"index": 0, "function": {"arguments": "1]"}},
    ]
    assert _complete([start, end], default_id="B") == [
        ("A", "a", "[1]"),
        ("B", "b", "[2]"),
    ]


@pytest.mark.parametrize("ids", ["A", "AB"])
def test_competing_late_keys_are_ambiguous(ids: str) -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [
                {"id": key, "function": {"name": "same", "arguments": "["}}
                for key in ids
            ],
            [{"index": i, "function": {"arguments": f"{i}]"}} for i in range(2)],
        ])


@pytest.mark.parametrize("arguments", ["{}", "42", '"ok"', ""])
def test_new_complete_call_with_the_same_name_stays_separate(arguments: str) -> None:
    assert _complete(
        [
            [{"index": 0, "function": {"name": "read", "arguments": '{"n":'}}],
            [{"id": "B", "function": {"name": "read", "arguments": arguments}}],
            [{"index": 0, "function": {"arguments": "1}"}}],
        ],
        default_id="A",
    ) == [("A", "read", '{"n":1}'), ("B", "read", arguments)]


def test_anonymous_continuation_after_interleaved_empty_calls_is_ambiguous() -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [{"id": "A", "function": {"name": "f1", "arguments": ""}}],
            [{"id": "B", "function": {"name": "f2", "arguments": ""}}],
            [{"id": "A", "function": {"arguments": '{"x":'}}],
            [{"function": {"arguments": "1}"}}],
        ])


def test_orphan_continuation_after_complete_call_is_ignored() -> None:
    assert _complete([
        [{"id": "A", "index": 0, "function": {"name": "done", "arguments": "{}"}}],
        [{"function": {"arguments": "orphan"}}],
    ]) == [("A", "done", "{}")]


def test_late_name_opens_a_call_in_its_original_output_position() -> None:
    ordered = _complete([
        [{"id": "A", "function": {"arguments": '{"a":'}}],
        [{"id": "B", "function": {"name": "zero", "arguments": ""}}],
        [{"id": "C", "function": {"name": "closed", "arguments": "{}"}}],
        [{"id": "A", "function": {"name": "late_name"}}],
        [{"function": {"arguments": "1}"}}],
    ])
    assert ordered == [
        ("A", "late_name", '{"a":1}'),
        ("B", "zero", ""),
        ("C", "closed", "{}"),
    ]


def test_anonymous_continuation_skips_a_newer_closed_call() -> None:
    calls = _complete([
        [{"id": "B", "function": {"name": "zero", "arguments": ""}}],
        [{"id": "A", "function": {"name": "first", "arguments": '{"a":'}}],
        [{"id": "C", "function": {"name": "newer", "arguments": '{"c":'}}],
        [{"id": "C", "function": {"arguments": "1}"}}],
        [{"id": "A", "function": {"arguments": '"x",'}}],
        [{"function": {"arguments": '"b":2}'}}],
    ])
    assert calls == [
        ("B", "zero", ""),
        ("A", "first", '{"a":"x","b":2}'),
        ("C", "newer", '{"c":1}'),
    ]


def test_anonymous_continuation_with_a_newer_empty_call_is_ambiguous() -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [{"id": "A", "function": {"name": "first", "arguments": '{"a":'}}],
            [{"id": "B", "function": {"name": "newer", "arguments": ""}}],
            [{"id": "A", "function": {"arguments": "1,"}}],
            [{"function": {"arguments": '"b":2}'}}],
        ])


def test_new_explicit_call_is_excluded_in_either_batch_order() -> None:
    open_a = {"id": "A", "function": {"name": "alpha", "arguments": '{"a":'}}
    new_b = {"id": "B", "function": {"name": "beta", "arguments": '{"b":'}}
    anon = {"function": {"arguments": "2}"}}
    close_b = {"id": "B", "function": {"arguments": "1}"}}
    expected = [("A", "alpha", '{"a":2}'), ("B", "beta", '{"b":1}')]
    assert _complete([[open_a], [new_b, anon], [close_b]]) == expected
    assert _complete([[open_a], [anon, new_b], [close_b]]) == expected


def test_anonymous_continuation_keeps_the_previous_call_in_either_batch_order() -> None:
    zero = {"id": "Z", "function": {"name": "zero", "arguments": ""}}
    open_a = {"id": "A", "function": {"name": "alpha", "arguments": '{"a":'}}
    new_b = {
        "index": 1,
        "id": "B",
        "function": {"name": "beta", "arguments": '{"b":'},
    }
    anon = {"function": {"arguments": "2}"}}
    close_b = {"index": 1, "function": {"arguments": "1}"}}
    expected = [
        ("Z", "zero", ""),
        ("A", "alpha", '{"a":2}'),
        ("B", "beta", '{"b":1}'),
    ]
    assert _complete([[zero], [open_a], [anon, new_b], [close_b]]) == expected
    assert _complete([[zero], [open_a], [new_b, anon], [close_b]]) == expected


def test_anonymous_call_can_continue_in_its_first_batch() -> None:
    zero = {"id": "Z", "function": {"name": "zero", "arguments": ""}}
    anon_start = {"function": {"name": "solo", "arguments": '{"k":'}}
    anon_end = {"function": {"arguments": "1}"}}
    assert _complete([[zero], [anon_start, anon_end]], default_id="d") == [
        ("Z", "zero", ""),
        ("d", "solo", '{"k":1}'),
    ]


def test_ignored_siblings_allow_single_fragment_matching() -> None:
    assert _complete([
        [{"function": {"name": "read", "arguments": "{"}}],
        [{"index": 0, "id": "A", "function": {"arguments": "}"}}, {}, "bad"],
    ]) == [("A", "read", "{}")]
    assert _complete([
        [{"id": "A"}],
        [{"function": {"name": "read", "arguments": "{}"}}, {"function": {}}],
    ]) == [("A", "read", "{}")]


def test_name_echoes_and_empty_siblings_preserve_all_fragments() -> None:
    buf = ToolCallBuffer()
    buf.add([{"index": 0, "id": "A", "function": {"name": "f", "arguments": '{"s":"'}}])
    for _ in range(100):
        buf.add([{"index": 0, "function": {"name": "f", "arguments": "a"}}, {}])
    buf.add([{"index": 0, "function": {"arguments": '"}'}}])
    assert buf.complete()[0]["function"] == {
        "name": "f",
        "arguments": '{"s":"' + "a" * 100 + '"}',
    }


def test_anonymous_continuation_after_two_empty_calls_is_ambiguous() -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [{"id": "A", "function": {"name": "z1", "arguments": ""}}],
            [{"id": "B", "function": {"name": "z2", "arguments": ""}}],
            [{"function": {"arguments": "{}"}}],
        ])


@pytest.mark.parametrize("key", [{}, {"index": 1}])
def test_complete_anonymous_value_cannot_choose_between_open_calls(key: dict) -> None:
    with pytest.raises(ValueError, match="Ambiguous tool call delta"):
        _complete([
            [{"id": "A", "function": {"name": "charge", "arguments": ""}}],
            [{"id": "B", "function": {"name": "open", "arguments": '{"b":'}}],
            [{**key, "function": {"arguments": "1"}}],
            [{"id": "B", "function": {"arguments": "1}"}}],
        ])


def test_late_index_can_continue_the_only_call_with_arguments() -> None:
    assert _complete([
        [{"id": "A", "function": {"name": "z", "arguments": ""}}],
        [{"id": "B", "function": {"name": "open", "arguments": '{"k":'}}],
        [{"index": 1, "function": {"arguments": "1}"}}],
    ]) == [("A", "z", ""), ("B", "open", '{"k":1}')]
