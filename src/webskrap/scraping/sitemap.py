"""Streaming sitemap parser and gzip reader for map and crawl discovery.

The parser runs on :mod:`html.parser` with XML reference rules, so it reads
sitemaps and sitemap indexes without an XML DTD or entity expansion. Discovery
code enforces the per-crawl caps (documents, index depth and pending URLs);
this module enforces the per-document caps.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import NamedTuple

MAX_READ_BYTES = 10 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 10 * 1024 * 1024
MAX_DOCUMENTS = 50
MAX_INDEX_DEPTH = 3
MAX_PENDING_URLS = 50_000
MAX_ENTRIES = 50_000
MAX_DEPTH = 16
MAX_FIELD_CHARS = 2048
MAX_RAW_FIELD_CHARS = 4 * MAX_FIELD_CHARS
_GZIP_MAGIC = b"\x1f\x8b"
_GZIP_WBITS = 31
_GZIP_CHUNK = 1 << 16
MAX_GZIP_MEMBERS = 1000
_XML_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_ENTRY_TAGS = frozenset({"url", "sitemap"})
_FIELD_TAGS = frozenset({"loc", "lastmod"})


class SitemapEntry(NamedTuple):
    """One ``url`` entry of a sitemap."""

    loc: str
    lastmod: str | None


class _LimitReached(Exception):
    pass


@dataclass
class _Frame:
    name: str
    owner: _Frame | None = None
    entry: dict[str, str] | None = None
    text: list[str] = field(default_factory=list)
    size: int = 0


def _local_name(tag: str) -> str:
    return tag.rpartition(":")[2]


def _char(number: int) -> str | None:
    if number == 0 or 0xD800 <= number <= 0xDFFF or number > 0x10FFFF:
        return None
    return chr(number)


class SitemapParser(HTMLParser):
    """Collect ``url`` and ``sitemap`` entries from a sitemap or sitemap index."""

    def __init__(self) -> None:
        """Create an empty parser; feed it decoded text chunks."""
        super().__init__(convert_charrefs=False)
        self.urls: list[SitemapEntry] = []
        self.sitemaps: list[str] = []
        self.limited = False
        self._stack: list[_Frame] = []

    def feed(self, data: str) -> None:
        """Parse one decoded text chunk, stopping at the first limit.

        Args:
            data: Next part of the document, in document order.
        """
        if self.limited:
            return
        try:
            super().feed(data)
        except _LimitReached:
            self.limited = True

    def close(self) -> None:
        """Finish the document. Elements left open are dropped, not emitted."""
        if self.limited:
            return
        try:
            super().close()
        except _LimitReached:
            self.limited = True
        self._stack.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Open an element, enforcing the depth limit and tracking entry fields.

        Args:
            tag: Tag name as written.
            attrs: Attributes, unused.
        """
        if len(self._stack) >= MAX_DEPTH:
            raise _LimitReached
        name = _local_name(tag)
        parent = self._stack[-1] if self._stack else None
        owner = (
            parent
            if name in _FIELD_TAGS and parent is not None and parent.entry is not None
            else None
        )
        entry = {} if name in _ENTRY_TAGS else None
        self._stack.append(_Frame(name, owner=owner, entry=entry))

    def handle_endtag(self, tag: str) -> None:
        """Close the innermost open element with this name and any elements above it.

        Args:
            tag: Tag name as written. An end tag with no open match is ignored.
        """
        name = _local_name(tag)
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].name == name:
                del self._stack[index + 1 :]
                self._close(self._stack.pop())
                return

    def handle_data(self, data: str) -> None:
        """Append text to the innermost open entry field.

        Args:
            data: Text between tags.
        """
        self._append(data)

    def handle_charref(self, name: str) -> None:
        """Decode a numeric character reference, keeping invalid ones as text.

        Args:
            name: Reference body without ``&#`` and ``;``, such as ``x80``.
        """
        try:
            number = int(name[1:], 16) if name[:1] in ("x", "X") else int(name)
        except ValueError:
            self._append(f"&#{name};")
            return
        char = _char(number)
        self._append(char if char is not None else f"&#{name};")

    def handle_entityref(self, name: str) -> None:
        """Decode one of the five XML named entities, keeping others as text.

        Args:
            name: Entity name without ``&`` and ``;``.
        """
        self._append(_XML_ENTITIES.get(name, f"&{name};"))

    def unknown_decl(self, data: str) -> None:
        """Append the body of a CDATA section.

        Args:
            data: Declaration text, such as ``CDATA[...`` for a CDATA section.
        """
        if data.startswith("CDATA["):
            self._append(data[len("CDATA[") :])

    def _append(self, text: str) -> None:
        if self._stack and self._stack[-1].owner is not None:
            frame = self._stack[-1]
            frame.size += len(text)
            if frame.size > MAX_RAW_FIELD_CHARS:
                raise _LimitReached
            frame.text.append(text)

    def _close(self, frame: _Frame) -> None:
        if frame.owner is not None:
            value = "".join(frame.text).strip()
            if len(value) > MAX_FIELD_CHARS:
                raise _LimitReached
            if value and frame.owner.entry is not None:
                frame.owner.entry[frame.name] = value
        elif frame.entry is not None and "loc" in frame.entry:
            self._emit(frame.name, frame.entry)

    def _emit(self, name: str, entry: dict[str, str]) -> None:
        if len(self.urls) + len(self.sitemaps) >= MAX_ENTRIES:
            raise _LimitReached
        if name == "sitemap":
            self.sitemaps.append(entry["loc"])
        else:
            self.urls.append(SitemapEntry(entry["loc"], entry.get("lastmod")))


def decompress(data: bytes, budget: int) -> bytes:
    """Return the document bytes, gunzipping them when gzip magic is present.

    Args:
        data: Raw response body, possibly several concatenated gzip members.
        budget: Maximum number of decompressed bytes.

    Returns:
        The plain document bytes.

    Raises:
        ValueError: If the output exceeds ``budget``, the gzip stream is
            truncated or malformed, input is left when the budget is zero, or
            there are more than ``MAX_GZIP_MEMBERS`` members.
    """
    if not data.startswith(_GZIP_MAGIC):
        if len(data) > budget:
            msg = "document exceeds the decompressed size budget"
            raise ValueError(msg)
        return data
    view = memoryview(data)
    chunks: list[bytes] = []
    remaining = budget
    position = 0
    members = 0
    while position < len(view):
        members += 1
        if members > MAX_GZIP_MEMBERS:
            msg = "gzip document has too many members"
            raise ValueError(msg)
        member = zlib.decompressobj(_GZIP_WBITS)
        pending: bytes | memoryview = b""
        while not member.eof:
            if not pending:
                if position >= len(view):
                    msg = "truncated gzip stream"
                    raise ValueError(msg)
                pending = view[position : position + _GZIP_CHUNK]
                position += len(pending)
            if remaining <= 0:
                msg = "decompressed document exceeds the size budget"
                raise ValueError(msg)
            try:
                chunk = member.decompress(pending, remaining)
            except zlib.error as exc:
                msg = f"malformed gzip data: {exc}"
                raise ValueError(msg) from exc
            chunks.append(chunk)
            remaining -= len(chunk)
            pending = member.unconsumed_tail
        position -= len(member.unused_data)
    return b"".join(chunks)
