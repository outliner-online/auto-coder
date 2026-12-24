"""Framing for the display-only adopted specification in a product Issue."""

import hashlib
import re

_START = "<!-- auto-coder:adopted-specification:"
_END = "<!-- /auto-coder:adopted-specification -->"
_HEADING = "## Adopted specification (display only)"
_SECTION = re.compile(r"\n\n" + re.escape(_START) + r"([a-f0-9]{64}) -->\n(" + re.escape(_HEADING) + r"\n\n.*?)\n" + re.escape(_END), re.DOTALL)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def section_span(body: str) -> tuple[int, int] | None:
    """Recognize one intact section, including its controller-owned separator."""
    if body.count(_START) != 1 or body.count(_END) != 1:
        return None
    match = _SECTION.search(body)
    if match and text_digest(match[2]) == match[1]:
        return match.span()
    return None


def has_section_markers(body: str) -> bool:
    return _START in body or _END in body


def issue_author_text(body: str) -> str:
    span = section_span(body)
    return body[: span[0]] + body[span[1] :] if span else body


def display_section(document: str, source: str, immutable: str) -> str:
    if has_section_markers(document):
        raise ValueError("Adopted file contains reserved display markers")
    # Literal Markdown keeps mentions, HTML and Issue references inert. A fence
    # longer than any run in the file also contains nested Markdown fences.
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", document)), default=0))
    separator = "" if document.endswith("\n") else "\n"
    payload = f"{_HEADING}\n\n{source}[Immutable adopted file]({immutable})\n\n{fence}markdown\n{document}{separator}{fence}"
    return f"\n\n{_START}{text_digest(payload)} -->\n{payload}\n{_END}"
