"""The customer's response-length preference (Phase 4C.3): Concise, Standard or Detailed.

A presentation preference, not a limit. It never changes a token budget, a route, a tool, a search, a safety rule or
the completeness a request needs. Standard is today's behaviour exactly: it adds nothing to any request, so a request
that names no length, or names Standard, is byte-for-byte what it was before this module existed.

Concise and Detailed add one short guidance block to the instructions of the calls that write the customer's answer
(the chat pipeline's general and web-search answers, and the native-tool answer rounds), and to nothing else: code
repair, continuations, classification, query writing and the file assistant are unchanged. The block states that the
customer's own instructions in the message take precedence, and that safety, privacy, tool rules, accuracy and
necessary completeness (complete code, documents, data and steps) always come first.

The chosen value travels in a context variable set at the chat boundary (begin/end), like the reasoning mode. It comes
from the signed-in customer's account preference, which the chat sends with each request; an unknown value is refused
at the boundary, never guessed.
"""
from __future__ import annotations

from contextvars import ContextVar

VALUES = ("concise", "standard", "detailed")
DEFAULT = "standard"

_SELECTED: ContextVar[str | None] = ContextVar("response_length_selection", default=None)


class ResponseLengthRefused(Exception):
    status, code = 422, "invalid_response_length"


def validate(value: object) -> str | None:
    """None (nothing sent) or one of VALUES; anything else raises ResponseLengthRefused."""
    if value is None:
        return None
    if type(value) is str and value in VALUES:
        return value
    raise ResponseLengthRefused()


def begin(value: object):
    """Validates the request's value and binds it for this request. Returns the token for end()."""
    return _SELECTED.set(validate(value))


def end(token) -> None:
    _SELECTED.reset(token)


def selected() -> str | None:
    return _SELECTED.get()


_PRECEDENCE = (
    "- This is the customer's general presentation preference, not a limit. Their instructions in the current message "
    "take precedence: if they ask for more or less detail, a complete document, full code or a specific format, do "
    "that.\n"
    "- It never overrides safety and privacy requirements, tool rules, factual accuracy, or the completeness the request "
    "needs: code, documents, data, tables and step-by-step instructions are always given in full."
)

GUIDANCE = {
    "concise": (
        "RESPONSE LENGTH PREFERENCE: Concise.\n"
        "- Prefer a brief, direct answer: lead with the answer, keep explanation and background short, and avoid "
        "repetition and long lists of caveats.\n" + _PRECEDENCE
    ),
    "detailed": (
        "RESPONSE LENGTH PREFERENCE: Detailed.\n"
        "- Prefer a thorough answer: explain the reasoning and include relevant context, examples and considerations "
        "where they help. Do not pad, repeat or speculate to make an answer longer.\n" + _PRECEDENCE
    ),
}


def guidance() -> str:
    """The block for the request's preference, or "" for Standard and for no preference (today's behaviour)."""
    return GUIDANCE.get(_SELECTED.get() or DEFAULT, "")


def with_guidance(text: str) -> str:
    """`text` with the preference's block appended, or `text` unchanged for Standard."""
    block = guidance()
    return f"{text}\n\n{block}" if block else text
