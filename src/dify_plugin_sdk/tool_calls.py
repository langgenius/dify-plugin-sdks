import heapq
import json
import re
from array import array
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from io import StringIO
from itertools import chain
from operator import itemgetter
from typing import Any, Literal, NoReturn, NotRequired, Self, TypedDict, cast

_JSON_WHITESPACE = " \t\r\n"
_JSON_OUTSIDE = re.compile(r'["{}\[\]]')
_JSON_STRING = re.compile(r'\\.|\\\Z|"', re.DOTALL)
_OPEN_TO_CLOSE = {"{": ord("}"), "[": ord("]"), '"': ord('"')}


class ToolFunction(TypedDict):
    name: str
    arguments: str


class CompletedToolCall(TypedDict):
    type: Literal["function"]
    function: ToolFunction
    id: NotRequired[str]


type _CallFields = tuple[str | None, str, str]
type _Key = int | str
type _Fragment = tuple[_Key | None, bool, str | None, str | None]
type _Header = tuple[_Key | None, bool, str | None, int | None, bool]


def _reject_json_constant(token: str) -> NoReturn:
    msg = f"Invalid JSON constant: {token}"
    raise ValueError(msg)


def _is_argument_fragment(part: str | None) -> bool:
    if not part or not (part := part.strip(_JSON_WHITESPACE)):
        return False
    # A nested value may be followed by a closing bracket from an earlier fragment.
    try:
        _, end = json.JSONDecoder().raw_decode(part)
    except (ValueError, RecursionError):
        return not part.startswith(("{", "["))
    return end < len(part)


def _text(value: object) -> str | None:
    # Missing or null fields contribute no text. Invalid fields disqualify the call.
    if value is None:
        return ""
    return value if isinstance(value, str) else None


def _present(value: str | None) -> bool:
    # A malformed field still identifies the call to disqualify.
    return value is None or bool(value)


def _is_valid_type(value: object) -> bool:
    return value is None or (isinstance(value, str) and value in {"", "function"})


def declared_tool_names(payload: Mapping[str, Any]) -> frozenset[str]:
    tools = (
        item.get("function")
        for item in payload.get("tools") or ()
        if isinstance(item, dict)
    )
    return frozenset(
        name
        for item in chain(tools, payload.get("functions") or ())
        if isinstance(item, dict) and isinstance(name := item.get("name"), str) and name
    )


def _narrow_prefix(
    names: tuple[str, ...], lo: int, hi: int, offset: int, part: str
) -> tuple[int, int]:
    key = itemgetter(slice(offset, offset + len(part)))
    left = bisect_left(names, part, lo, hi, key=key)
    right = bisect_right(names, part, left, hi, key=key)
    return left, right


@dataclass(slots=True)
class _Delta:
    key: _Key | None
    call_id: str | None
    indexed: bool
    valid_type: bool
    name: str | None
    arguments: str | None

    @property
    def has_function(self) -> bool:
        return _present(self.name) or _present(self.arguments)


@dataclass(slots=True)
class _JsonTracker:
    state: Literal["", "open", "primitive", "closed"] = ""
    closers: bytearray = field(default_factory=bytearray)
    escape: bool = False

    def feed(self, part: str) -> None:
        if not part or self.state in {"primitive", "closed"}:
            return
        if not self.state:
            part = part.lstrip(_JSON_WHITESPACE)
            if not part:
                return
            if part[0] not in _OPEN_TO_CLOSE:
                self.state = "primitive" if part[0] in "-0123456789tfn" else "closed"
                return
            self.state = "open"
        pos = 1 if self.escape else 0
        self.escape = False
        while pos < len(part):
            in_string = self.closers and self.closers[-1] == ord('"')
            pattern = _JSON_STRING if in_string else _JSON_OUTSIDE
            match = pattern.search(part, pos)
            if match is None:
                return
            symbol = match[0]
            pos = match.end()
            if symbol.startswith("\\"):
                self.escape = symbol == "\\"
            elif not in_string and symbol in _OPEN_TO_CLOSE:
                self.closers.append(_OPEN_TO_CLOSE[symbol])
            elif self.closers.pop() != ord(symbol) or not self.closers:
                self.state = "closed"
                return


@dataclass(slots=True, eq=False)
class _CallSlot:
    call_id: str | None = None
    index: int | None = None
    valid: bool = True
    name: StringIO = field(default_factory=StringIO)
    name_range: tuple[int, int] = (0, 0)
    arguments: StringIO | None = None
    tracker: _JsonTracker = field(default_factory=_JsonTracker)
    opened_seq: int = 0
    in_open_heap: bool = False

    @property
    def has_arguments(self) -> bool:
        return self.arguments is not None and self.arguments.tell() > 0

    def apply(
        self,
        valid: bool,
        name: str | None,
        part: str | None,
        names: tuple[str, ...],
        calls: list[Self],
    ) -> None:
        if not valid or name is None or part is None:
            self.valid = False
        elif (name or part) and self.valid:
            if self.arguments is None:
                self.arguments = StringIO()
                # The first name or argument determines output order.
                calls.append(self)
            if name:
                self.merge_name(name, part, names)
            if part:
                self.arguments.write(part)
                self.tracker.feed(part)

    def merge_name(
        self, clean: str, arguments: str, sorted_names: tuple[str, ...]
    ) -> None:
        length = self.name.tell()
        repeated_id = self.call_id is not None and length > 0
        echo = len(clean) == length and clean == self.name.getvalue()
        if (
            repeated_id
            and self.tracker.state == "closed"
            and (arguments.strip() or (self.index is None and not echo))
        ):
            msg = f"Duplicate tool call ID: {self.call_id}"
            raise ValueError(msg)

        # A repeated prefix can be a real fragment, e.g. "a", "a", "_search".
        lo, hi = self.name_range if length else (0, len(sorted_names))
        if echo and (lo == hi or len(sorted_names[lo]) == length):
            return
        combined = _narrow_prefix(sorted_names, lo, hi, length, clean)
        if combined[0] == combined[1]:
            if echo:
                return
            if lo < hi and 0 < length < len(clean):
                cumulative = _narrow_prefix(sorted_names, lo, hi, 0, clean)
                if cumulative[0] < cumulative[1]:
                    self.name_range = cumulative
                    self.name.seek(0)
                    self.name.write(clean)
                    return
            if repeated_id and self.index is None:
                msg = f"Duplicate tool call ID: {self.call_id}"
                raise ValueError(msg)
        self.name_range = combined
        self.name.write(clean)


def _sync_membership(pool: set[_CallSlot], slot: _CallSlot, include: bool) -> None:
    if include:
        pool.add(slot)
    else:
        pool.discard(slot)


@dataclass(slots=True)
class _ReplayState:
    starts_with_name: dict[_Key, bool]
    sorted_names: tuple[str, ...]
    keyed: dict[_Key, _CallSlot] = field(default_factory=dict)
    calls: list[_CallSlot] = field(default_factory=list)
    unmatched_headers: set[_CallSlot] = field(default_factory=set)
    open_calls: set[_CallSlot] = field(default_factory=set)
    open_non_empty: set[_CallSlot] = field(default_factory=set)
    open_unindexed: set[_CallSlot] = field(default_factory=set)
    open_no_id: set[_CallSlot] = field(default_factory=set)
    open_anonymous: set[_CallSlot] = field(default_factory=set)
    batch_excluded: set[_CallSlot] = field(default_factory=set)
    open_heap: list[tuple[int, _CallSlot]] = field(default_factory=list)
    next_seq: int = 1
    last: _CallSlot | None = None
    parallel_unindexed: bool = False

    def _remove_open(self, slot: _CallSlot) -> None:
        self.open_calls.discard(slot)
        self.open_non_empty.discard(slot)
        self.open_unindexed.discard(slot)
        self.open_no_id.discard(slot)
        self.open_anonymous.discard(slot)

    def _exclude_in_batch(self, slot: _CallSlot) -> None:
        self.batch_excluded.add(slot)
        self._remove_open(slot)

    def _sync_slot(self, slot: _CallSlot) -> None:
        _sync_membership(
            self.unmatched_headers, slot, slot.arguments is None and slot.valid
        )
        if not slot.valid or slot.tracker.state == "closed":
            self._remove_open(slot)
            return
        if not slot.name.tell():
            # An argument may start before the name and compete for anonymous fragments.
            _sync_membership(
                self.open_calls,
                slot,
                bool(slot.tracker.state) and slot not in self.batch_excluded,
            )
            return
        if slot.opened_seq == 0:
            slot.opened_seq = self.next_seq
            self.next_seq += 1
        if slot in self.batch_excluded:
            return
        if not slot.in_open_heap:
            heapq.heappush(self.open_heap, (-slot.opened_seq, slot))
            slot.in_open_heap = True
        self.open_calls.add(slot)
        _sync_membership(self.open_non_empty, slot, slot.has_arguments)
        _sync_membership(self.open_unindexed, slot, slot.index is None)
        _sync_membership(self.open_no_id, slot, slot.call_id is None)
        _sync_membership(
            self.open_anonymous,
            slot,
            slot.index is None and slot.call_id is None,
        )

    def _claim_unmatched_header(
        self, piece: _Delta, batch_len: int
    ) -> _CallSlot | None:
        if batch_len != 1 or len(self.unmatched_headers) != 1 or not piece.valid_type:
            return None
        header = self.last
        if header is None or header not in self.unmatched_headers:
            return None
        if self.starts_with_name.get(header.call_id) or self.starts_with_name.get(
            header.index
        ):
            return None
        if piece.call_id and header.call_id and header.call_id != piece.call_id:
            return None
        if (
            isinstance(piece.key, int)
            and header.index is not None
            and header.index != piece.key
        ):
            return None
        return header

    def _narrow_sequential_zero_arg(self, part: str | None) -> _CallSlot | None:
        last = self.last
        if self.parallel_unindexed or last is None:
            return None
        if len(self.open_calls) != len(self.open_unindexed):
            return None
        if len(self.open_non_empty) != 1 or last not in self.open_non_empty:
            return None
        while self.open_heap[0][1] not in self.open_calls:
            _, stale = heapq.heappop(self.open_heap)
            stale.in_open_heap = False
        # A complete JSON value could be the first argument of an earlier empty call.
        return (
            last
            if self.open_heap[0][1] is last and _is_argument_fragment(part)
            else None
        )

    def _resolve_explicit(self, piece: _Delta, batch_len: int) -> _CallSlot:
        if header := self._claim_unmatched_header(piece, batch_len):
            return header
        if not piece.valid_type or (
            not piece.has_function and self.starts_with_name.get(piece.key) is not False
        ):
            return _CallSlot()
        if isinstance(piece.key, int):
            pool = self.open_anonymous if piece.call_id else self.open_unindexed
        else:
            pool = self.open_no_id
        name = piece.name
        if (
            not pool
            or name is None
            or (name and not _is_argument_fragment(piece.arguments))
        ):
            return _CallSlot()
        if len(pool) == 1:
            slot = next(iter(pool))
        else:
            slot = self._narrow_sequential_zero_arg(piece.arguments)
            if slot is None or slot not in pool:
                msg = (
                    "Ambiguous tool call delta: "
                    "multiple open tool calls match a late key"
                )
                raise ValueError(msg)
        if name and (
            not slot.has_arguments
            or slot.name.tell() != len(name)
            or slot.name.getvalue() != name
        ):
            return _CallSlot()
        return slot

    def _resolve_anonymous(self, piece: _Delta, batch_len: int) -> _CallSlot | None:
        if _present(piece.name):
            return self._claim_unmatched_header(piece, batch_len) or _CallSlot()
        if not self.open_calls:
            return None
        part = piece.arguments
        if len(self.open_calls) == 1:
            # Avoid repeatedly scanning a formerly large set for its last member.
            slot = self.last
            if slot is None or slot not in self.open_calls:
                slot = next(iter(self.open_calls))
            if not slot.has_arguments and part is not None and not part.strip():
                return None
            return slot
        if target := self._narrow_sequential_zero_arg(part):
            return target
        msg = (
            "Ambiguous tool call delta: "
            "missing index or id with multiple open tool calls"
        )
        raise ValueError(msg)

    def _bind_keys(self, batch: list[_Delta]) -> None:
        if all(piece.key in self.keyed for piece in batch):
            return
        if len(batch) > 1:
            for piece in batch:
                if slot := self.keyed.get(piece.key):
                    self._exclude_in_batch(slot)
        # Resolve every late key against the same unclaimed calls from earlier batches.
        claimed: set[_CallSlot] = set()
        for piece in batch:
            if piece.key is None or piece.key in self.keyed:
                continue
            slot = self._resolve_explicit(piece, len(batch))
            if slot in claimed:
                msg = "Ambiguous tool call delta: multiple late keys match one call"
                raise ValueError(msg)
            claimed.add(slot)
            self.keyed[piece.key] = slot
        if len(batch) > 1:
            for slot in claimed:
                self._exclude_in_batch(slot)

    def replay(self, batch: list[_Delta]) -> None:
        self._bind_keys(batch)
        last = self.last
        unindexed_slots: set[_CallSlot] = set()
        for piece in batch:
            if piece.key is not None:
                slot = self.keyed[piece.key]
            else:
                slot = self._resolve_anonymous(piece, len(batch))
                if slot is None:
                    continue
            if not piece.indexed:
                unindexed_slots.add(slot)
            if isinstance(piece.key, int):
                slot.index = piece.key
            if piece.call_id:
                slot.call_id = piece.call_id
            slot.apply(
                piece.valid_type,
                piece.name,
                piece.arguments,
                self.sorted_names,
                self.calls,
            )
            self._sync_slot(slot)
            last = slot
            if slot not in self.batch_excluded:
                self.last = slot
        self.last = last
        while self.batch_excluded:
            self._sync_slot(self.batch_excluded.pop())
        if len(unindexed_slots) > 1:
            self.parallel_unindexed = True


class ToolCallBuffer:
    def __init__(self, allowed_names: frozenset[str] = frozenset()) -> None:
        self._headers: dict[_Header, int] = {}
        self._order = array("I")
        self._arguments = StringIO()
        self._indices: dict[str, int] = {}
        self._ids: dict[int, str] = {}
        self._first_named: dict[_Key, bool] = {}
        self._allowed_names = allowed_names
        self.saw_pieces = False

    def _fragments(self, pieces: Sequence[object]) -> Iterator[_Fragment]:
        for piece in pieces:
            if not isinstance(piece, dict):
                continue
            call_id, index = piece.get("id"), piece.get("index")
            if call_id is not None and not isinstance(call_id, str):
                continue
            if index is not None and (type(index) is not int or index < 0):
                continue
            if call_id and index is not None:
                if self._indices.get(call_id, index) != index:
                    msg = f"Duplicate tool call ID: {call_id}"
                    raise ValueError(msg)
                if self._ids.get(index, call_id) != call_id:
                    msg = f"Conflicting tool call IDs for index {index}"
                    raise ValueError(msg)
                self._indices[call_id] = index
                self._ids[index] = call_id

            address = index if index is not None else call_id or None
            function = piece.get("function")
            name = part = ""
            if isinstance(function, dict):
                name = _text(function.get("name"))
                if name:
                    name = name.strip()
                part = _text(function.get("arguments"))
            if _present(name) or _present(part):
                if address is not None:
                    self._first_named.setdefault(address, _present(name))
            elif address is None:
                continue
            yield address, _is_valid_type(piece.get("type")), name, part

    def add(self, pieces: object) -> bool:
        if pieces is None or (isinstance(pieces, list) and not pieces):
            return False
        self.saw_pieces = True
        if not isinstance(pieces, list):
            return False
        batch = list(self._fragments(pieces))
        # Store one index per fragment, sharing repeated headers and argument lengths.
        for i, (address, valid, name, part) in enumerate(batch):
            size = None if part is None else len(part)
            header = address, valid, name, size, i == len(batch) - 1
            self._order.append(self._headers.setdefault(header, len(self._headers)))
            self._arguments.write(part or "")
        return bool(batch)

    def _parts(self) -> Iterator[tuple[_Header, str | None]]:
        headers = tuple(self._headers)
        text = self._arguments.getvalue()
        offset = 0
        for number in self._order:
            header = headers[number]
            size = header[3]
            end = offset + (size or 0)
            yield header, None if size is None else text[offset:end]
            offset = end

    def _replay(self) -> list[_CallSlot]:
        names = tuple(sorted(self._allowed_names))
        if all(isinstance(header[0], int) for header in self._headers):
            # Explicit indices need no matching against open or anonymous calls.
            slots: dict[int, _CallSlot] = {}
            calls: list[_CallSlot] = []
            for (address, valid, name, _, _), part in self._parts():
                index = cast("int", address)
                if (slot := slots.get(index)) is None:
                    slots[index] = slot = _CallSlot(
                        index=index, call_id=self._ids.get(index)
                    )
                slot.apply(valid, name, part, names, calls)
            return calls

        # The provider may first pair an ID with its index in the final delta.
        starts_with_name: dict[_Key, bool] = {}
        for address, named in self._first_named.items():
            starts_with_name.setdefault(self._indices.get(address, address), named)
        state = _ReplayState(starts_with_name, names)
        batch: list[_Delta] = []
        for (address, valid, name, _, last), part in self._parts():
            key = self._indices.get(address, address)
            batch.append(
                _Delta(
                    key=key,
                    call_id=self._ids.get(key) if isinstance(key, int) else key,
                    indexed=isinstance(address, int),
                    valid_type=valid,
                    name=name,
                    arguments=part,
                )
            )
            if last:
                state.replay(batch)
                batch.clear()
        return state.calls

    def complete(self, *, default_id: str | None = None) -> list[CompletedToolCall]:
        calls = (
            (slot.call_id, slot.name.getvalue(), slot.arguments.getvalue())
            for slot in self._replay()
            if slot.valid and slot.arguments is not None
        )
        return _complete(calls, default_id)


def complete_tool_calls(
    calls: Iterable[object], *, default_id: str | None = None
) -> list[CompletedToolCall]:
    return _complete(_call_fields(calls), default_id)


def _call_fields(calls: Iterable[object]) -> Iterator[_CallFields]:
    for call in calls:
        if not isinstance(call, dict) or not _is_valid_type(call.get("type")):
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        call_id = call.get("id")
        if call_id is not None and not isinstance(call_id, str):
            continue
        name = function.get("name")
        arguments = function.get("arguments", "")
        if isinstance(name, str) and isinstance(arguments, str):
            yield call_id, name, arguments


def _complete(
    calls: Iterable[_CallFields], default_id: str | None
) -> list[CompletedToolCall]:
    seen: set[str] = set()
    completed: list[CompletedToolCall] = []
    for call_id, name, arguments in calls:
        if not name.strip():
            continue
        if arguments:
            try:
                json.loads(arguments, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                continue
        result: CompletedToolCall = {
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }
        if call_id := call_id or default_id:
            if call_id in seen:
                msg = f"Duplicate tool call ID: {call_id}"
                raise ValueError(msg)
            seen.add(call_id)
            result["id"] = call_id
        completed.append(result)
    return completed
