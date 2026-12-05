from .messages import (
    PromptMessage,
    SystemPromptMessage,
    TextPromptMessageContent,
    UserPromptMessage,
)


def code_block_prompt(
    messages: list[PromptMessage], language: str
) -> list[PromptMessage]:
    messages = messages.copy()
    has_system = bool(messages and isinstance(messages[0], SystemPromptMessage))
    instructions = (
        str(messages[0].content)
        if has_system
        else f"Please output a valid {language} object."
    )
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
    if has_system:
        messages[0] = system
    else:
        messages.insert(0, system)
    marker = f"```{language}\n"
    last = messages[-1]
    if not isinstance(last, UserPromptMessage):
        messages.append(UserPromptMessage(content=marker))
    elif isinstance(last.content, str):
        messages[-1] = last.model_copy(update={"content": f"{last.content}\n{marker}"})
    elif isinstance(last.content, list):
        parts = last.content.copy()
        for index in reversed(range(len(parts))):
            if isinstance(part := parts[index], TextPromptMessageContent):
                parts[index] = part.model_copy(
                    update={"data": f"{part.data}\n{marker}"}
                )
                messages[-1] = last.model_copy(update={"content": parts})
                break
    return messages


class CodeBlockText:
    """Consume provider deltas, retaining only an incomplete fence between chunks."""

    def __init__(self, first_text: str) -> None:
        self.fenced = first_text.startswith("`")
        self.phase = "opening" if self.fenced else "text"
        self.ticks = 0

    def feed(self, text: str) -> str:
        result: list[str] = []
        for char in text:
            if self.phase == "done":
                break
            if self.phase in {"language", "marker"}:
                if char == "\n" or (self.phase == "marker" and char.isspace()):
                    self.phase = "text"
            elif char == "`":
                self.ticks += 1
                if self.ticks == len("```"):
                    self.ticks = 0
                    if self.phase == "opening":
                        self.phase = "language"
                    elif self.fenced:
                        self.phase = "done"
                    else:
                        self.phase = "marker"
            else:
                if self.phase == "text":
                    result.append("`" * self.ticks + char)
                self.ticks = 0
        return "".join(result)
