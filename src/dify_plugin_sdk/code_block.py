import re
from io import StringIO
from typing import Literal

from .messages import (
    PromptMessage,
    SystemPromptMessage,
    TextPromptMessageContent,
    UserPromptMessage,
)


def completion_text(message: PromptMessage) -> str | None:
    if not isinstance(message.content, list):
        return message.content
    if any(not isinstance(part, TextPromptMessageContent) for part in message.content):
        msg = "Completion mode requires text input"
        raise ValueError(msg)
    return message.get_text_content()


def code_block_prompt(
    messages: list[PromptMessage], language: str, *, completion: bool = False
) -> list[PromptMessage]:
    messages = messages.copy()
    has_system = bool(messages and isinstance(messages[0], SystemPromptMessage))
    instructions = ""
    if has_system:
        first = messages[0]
        instructions = (
            completion_text(first) if completion else first.get_text_content()
        )
    instructions = instructions or f"Please output a valid {language} object."
    system = SystemPromptMessage(
        content=(
            "You should always follow the instructions and output a valid "
            f"{language} object.\nThe structure of the {language} object "
            "you can found in the instructions, "
            'use {"answer": "$your_answer"} as the default structure\n'
            "if you are not sure about the structure.\n\n"
            f"<instructions>\n{instructions}\n</instructions>\n"
        )
    )
    marker = f"```{language}\n"
    if completion:
        body = messages[1:] if has_system else messages
        text = "\n".join(completion_text(message) or "" for message in body)
        return [UserPromptMessage(content=f"{system.content}{text}\n{marker}")]
    if has_system:
        messages[0] = system
    else:
        messages.insert(0, system)
    last = messages[-1]
    if not isinstance(last, UserPromptMessage):
        messages.append(UserPromptMessage(content=marker))
    elif last.content is None:
        messages[-1] = last.model_copy(update={"content": marker})
    elif isinstance(last.content, str):
        messages[-1] = last.model_copy(update={"content": f"{last.content}\n{marker}"})
    else:
        parts = last.content.copy()
        for index in reversed(range(len(parts))):
            if isinstance(part := parts[index], TextPromptMessageContent):
                parts[index] = part.model_copy(
                    update={"data": f"{part.data}\n{marker}"}
                )
                break
        else:
            parts.append(TextPromptMessageContent(data=marker))
        messages[-1] = last.model_copy(update={"content": parts})
    return messages


_MIN_FENCE = 3
_MAX_INDENT = 3
_RUN = re.compile(r"`+|\n|[^`\n]+")
_BODY = re.compile(r"[{\[<\n]")
_SPACE = re.compile(r"\s")


class CodeBlockText:
    """Strip Markdown fences without delaying ordinary text until the next line."""

    def __init__(self) -> None:
        self.state: Literal[
            "opening",
            "language",
            "marker",
            "start",
            "indented",
            "literal",
            "content",
            "done",
        ] = "opening"
        self.fence = 0
        self.ticks = 0
        self.spaces = StringIO()

    def _reset(self) -> None:
        self.ticks = 0
        self.spaces = StringIO()

    def _take(self) -> str:
        if not self.ticks and not self.spaces.tell():
            return ""
        ticks = "`" * self.ticks
        spaces = self.spaces.getvalue()
        self._reset()
        return ticks + spaces if self.state == "content" else spaces + ticks

    def _backticks(self, count: int) -> str:
        match self.state:
            case "indented" | "literal":
                self.state = "literal"
                return "`" * count
            case "marker":
                return ""
            case "language":
                self.ticks += count
                if self.ticks >= self.fence:
                    self.state = "done"
                return ""

        # A second run after trailing spaces starts a fresh candidate.
        prefix = ""
        if self.state == "content" and self.spaces.tell():
            prefix = self._take()
        self.ticks += count
        if self.state == "start" and self.ticks >= (self.fence or _MIN_FENCE):
            self.state = "done" if self.fence else "marker"
            self._reset()
        return prefix

    def _prefix(self, run: str) -> str:
        if self.state == "opening":
            if not self.ticks and run.isspace():
                self.spaces.write(run)
                return ""
            if self.ticks < _MIN_FENCE:
                prefix = self._take()
                self.state = "start" if run == "\n" else "content"
                return prefix + run
            self.fence = self.ticks
            self._reset()
            self.state = "language"

        # An opening info string may end directly at the JSON or XML body.
        self.ticks = 0
        pattern = _BODY if self.state == "language" else _SPACE
        if (match := pattern.search(run)) is None:
            return ""
        if run == "\n":
            self.state = "start"
            return ""
        offset = match.start() if self.state == "language" else match.end()
        self.state = "content"
        return run[offset:]

    def _plain(self, run: str) -> str:
        if self.state in {"opening", "language", "marker"}:
            return self._prefix(run)
        if run == "\n":
            if self.ticks >= (self.fence or _MIN_FENCE):
                self.state = "done" if self.fence else "start"
                self._reset()
                return ""
            prefix = self._take()
            self.state = "start"
            return prefix + run
        return self._text(run)

    def _text(self, run: str) -> str:
        if self.state == "start" and not self.ticks:
            rest = run.lstrip(" ")
            indent = self.spaces.tell() + len(run) - len(rest)
            if indent > _MAX_INDENT or rest.startswith("\t"):
                self.state = "indented"
            elif not rest:
                self.spaces.write(run)
                return ""
        if self.state == "literal":
            return run
        if self.state == "indented" and not run.strip(" \t\r"):
            return self._take() + run
        if self.ticks >= (self.fence or _MIN_FENCE) and not run.strip(" \t\r"):
            self.spaces.write(run)
            return ""
        prefix = self._take()
        self.state = "content"
        return prefix + run

    def feed(self, text: str) -> str:
        if self.state == "done":
            return ""
        if text and "`" not in text and "\n" not in text:
            return self._plain(text)
        result: list[str] = []
        pos = 0
        while self.state != "done":
            if self.state == "literal":
                # Backticks are literal through the end of an indented code line.
                end = text.find("\n", pos)
                if end < 0:
                    result.append(text[pos:])
                    break
                result.append(text[pos : end + 1])
                pos = end + 1
                self.state = "start"
                continue
            match = _RUN.match(text, pos)
            if match is None:
                break
            if text[pos] == "`":
                part = self._backticks(match.end() - pos)
            else:
                part = self._plain(match[0])
            if part:
                result.append(part)
            pos = match.end()
        return "".join(result)

    def flush(self) -> str:
        if self.state in {"language", "done"}:
            return ""
        if self.ticks >= (self.fence or _MIN_FENCE):
            self.state = "done"
            self._reset()
            return ""
        return self._take()
