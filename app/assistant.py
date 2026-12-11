"""The hosted help chat is not part of the open-source router. Loops reuse its one
helper for continuing a model turn."""


def _echo(content: list) -> list:
    """An assistant turn as it goes back to the model. After a mid-output
    server-side fallback, the declined model's thinking and tool calls before
    the last fallback marker are not part of the continuation."""
    marks = [i for i, b in enumerate(content) if getattr(b, "type", None) == "fallback"]
    if not marks:
        return content
    cut = marks[-1]
    return [b for i, b in enumerate(content)
            if i >= cut or getattr(b, "type", None) not in ("thinking", "redacted_thinking", "tool_use")]
