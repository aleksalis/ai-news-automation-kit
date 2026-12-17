"""Plain article text from the HTML a feed carries (content:encoded).

Service parts (subtitle line, publication note, captions, credits, social
media embeds) are dropped and the text is cut to a limit at a sentence end.
The result is used in memory only; it is never saved to the state.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

ARTICLE_MAX_CHARS = 5000

_SKIP_TAGS = {"script", "style", "figcaption"}
# WordPress captions and embeds; the first three and the last are Global Voices.
_SKIP_CLASSES = {
    "tagline", "originally-published", "gv-rss-footer",
    "wp-caption", "wp-caption-text", "instagram-media", "text-credits-container",
}
_BLOCK_TAGS = {
    "p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "tr", "td", "table", "blockquote", "figure",
}
# Tags without a closing tag: they must not stay on the stack.
_VOID_TAGS = {"br", "img", "hr", "input", "meta", "link", "source", "embed", "wbr"}
_SENTENCE_END_RE = re.compile(r"""[.!?\u2026]["'\u201d\u2019\u00bb)]*(?=\s|$)""")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._open: list[tuple[str, bool]] = []  # (tag, skip its content)

    def _skipping(self) -> bool:
        return any(skip for _, skip in self._open)

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append(" ")
        if tag in _VOID_TAGS:
            return
        classes = set((dict(attrs).get("class") or "").split())
        self._open.append((tag, tag in _SKIP_TAGS or bool(classes & _SKIP_CLASSES)))

    def handle_endtag(self, tag):
        if tag in _BLOCK_TAGS:
            self.parts.append(" ")
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i][0] == tag:
                del self._open[i:]
                return

    def handle_data(self, data):
        if not self._skipping():
            self.parts.append(data)


def cut_text(text: str, limit: int) -> str:
    """At most `limit` characters, ending at a sentence end (else at a space)."""
    if len(text) <= limit:
        return text
    ends = [m.end() for m in _SENTENCE_END_RE.finditer(text) if m.end() <= limit]
    if ends:
        return text[: ends[-1]]
    head = text[:limit]
    return head.rsplit(" ", 1)[0] if " " in head else head


def article_text(html: str, limit: int = ARTICLE_MAX_CHARS) -> str:
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return cut_text(" ".join("".join(extractor.parts).split()), limit)
