"""Convert HTML to Markdown on the offline markup tree."""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urljoin, urlsplit

from webskrap.scraping.markup import Element, parse_html

_ALWAYS_DROP = frozenset(
    {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "head"}
)
_BOILERPLATE_TAGS = frozenset({"header", "footer", "aside"})
_BOILERPLATE_ROLES = frozenset({"banner", "contentinfo"})
_HEADING_SELECTOR = "h1, h2, h3, h4, h5, h6"
_MAIN_TAGS = frozenset({"main", "article"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "hr",
        "html",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
    | _HEADINGS
)
_LINK_SCHEMES = frozenset({"http", "https", "mailto"})
_PERMALINK_MARKS = frozenset({"¶", "#", "§", "🔗"})
_IMAGE_SCHEMES = frozenset({"http", "https"})
_ESCAPE = re.compile(r"([\\*_`\[\]<>])")
_WHITESPACE = re.compile(r"[ \t\r\n\f]+")
_NEEDS_BRACKETS = re.compile(r"[\s()]")
_LANGUAGE = re.compile(r"(?:^|\s)language-([\w+#.-]+)")
_BACKTICKS = re.compile(r"`+")
_MAX_DEPTH = 120
_MAX_URL = 2048


def html_to_markdown(html: str, *, base_url: str | None = None, main_content: bool = True) -> str:
    """Convert ``html`` to Markdown.

    Relative links and images resolve against the document's first ``<base
    href>``, or against ``base_url`` when there is none. With ``main_content``,
    the converter keeps the first ``main`` or ``[role=main]``, else the only
    ``article``, else ``body``. It drops ``nav`` and ``[role=navigation]``
    everywhere, and ``header``, ``footer``, ``aside``, ``[role=banner]`` and
    ``[role=contentinfo]`` outside ``main``, ``[role=main]`` and ``article``. Inside
    those, a ``header`` keeps only its headings. Text hidden with CSS is kept, because the markup
    does not show it. Links keep only ``http``, ``https`` and ``mailto``
    targets, and images keep only ``http`` and ``https``.
    """
    return tree_to_markdown(parse_html(html), len(html), base_url, main_content)


def tree_to_markdown(
    document: Element, size: int, base_url: str | None = None, main_content: bool = True
) -> str:
    """Convert a tree from ``parse_html`` as :func:`html_to_markdown` does.

    ``size`` is the length of the HTML the tree was parsed from. The tree is
    only read.
    """
    base = base_url or ""
    if len(base) > _MAX_URL:
        base = ""
    base_element, body, mains, articles = _landmarks(document)
    if base_element is not None:
        resolved = _resolve(base, base_element.attrs["href"])
        if resolved is not None and len(resolved) <= _MAX_URL:
            base = resolved
    converter = _Converter(base, main_content, max(1_000_000, 2 * size))
    try:
        return _content(body or document, mains, articles, converter, main_content)
    except RecursionError:
        return converter.flatten(body or document)


def _landmarks(
    document: Element,
) -> tuple[Element | None, Element | None, list[Element], list[Element]]:
    """Find in one walk what four selectors would: base, body, mains and articles.

    They are ``base[href]`` and ``body`` (first match or None), then
    ``main, [role=main]`` and ``article`` (every match, in document order).
    """
    base = body = None
    mains: list[Element] = []
    articles: list[Element] = []
    for element in document.iter():
        tag, attrs = element.tag, element.attrs
        if tag == "base":
            if base is None and "href" in attrs:
                base = element
        elif tag == "body" and body is None:
            body = element
        if tag == "main" or attrs.get("role") == "main":
            mains.append(element)
        if tag == "article":
            articles.append(element)
    return base, body, mains, articles


def _content(
    body: Element,
    mains: list[Element],
    articles: list[Element],
    converter: _Converter,
    main_content: bool,
) -> str:
    if not main_content:
        return converter.render(body)
    candidate = next((main for main in mains if converter.visible(main)), None)
    if candidate is None:
        visible = [article for article in articles if converter.visible(article)]
        candidate = visible[0] if len(visible) == 1 else None
    if candidate is None:
        return converter.render(body)
    chosen = converter.flatten(candidate)
    if len(chosen) >= 200:
        return converter.render(candidate)
    if len(converter.flatten(body)) > len(chosen):
        return converter.render(body)
    return converter.render(candidate)


class _Converter:
    def __init__(self, base: str, main_content: bool, budget: int) -> None:
        self._base = base
        self._main_content = main_content
        self._budget = budget
        self._spent = 0
        self._depth = 0
        self._open: set[str] = set()

    def visible(self, element: Element) -> bool:
        return not self._hidden_within(element, None)

    def _hidden_within(self, node: Element, root: Element | None) -> bool:
        current: Element | None = node
        while current is not None and current is not root:
            if self._dropped(current):
                return True
            current = current.parent
        return False

    def render(self, node: Element) -> str:
        return "\n\n".join(self._blocks(node))

    def _blocks(self, node: Element) -> list[str]:
        if self._depth >= _MAX_DEPTH:
            text = _paragraph(self.flatten(node))
            return [text] if text else []
        self._depth += 1
        try:
            return self._block_children(node)
        finally:
            self._depth -= 1

    def _block_children(self, node: Element) -> list[str]:
        blocks: list[str] = []
        run: list[str] = []

        def flush() -> None:
            text = _paragraph(_join_pieces(run))
            run.clear()
            if text:
                blocks.append(text)

        for child in node.children:
            if isinstance(child, Element) and child.tag in _BLOCK_TAGS:
                flush()
                blocks.extend(self._block(child))
            else:
                run.append(self._inline(child))
        flush()
        return blocks

    def _block(self, element: Element) -> list[str]:
        if self._dropped(element):
            return []
        if element.tag == "header" and self._main_content:
            return [
                block
                for heading in element.css(_HEADING_SELECTOR)
                for block in self._block(heading)
            ]
        tag = element.tag
        if tag in _HEADINGS:
            text = " ".join(self._inline_children(element).split())
            return [f"{'#' * int(tag[1])} {text}"] if text else []
        if tag == "hr":
            return ["---"]
        if tag == "pre":
            return [self._fence(element)]
        if tag == "blockquote":
            inner = self.render(element)
            return [_quote(inner)] if inner else []
        if tag in ("ul", "ol"):
            text = self._list(element)
            return [text] if text else []
        if tag == "table":
            text = self._table(element)
            return [text] if text else []
        if tag == "dd":
            blocks = self._blocks(element)
            return [f": {blocks[0]}", *blocks[1:]] if blocks else []
        return self._blocks(element)

    def _inline(self, node: Element | str) -> str:
        if isinstance(node, str):
            return _escape(_WHITESPACE.sub(" ", node))
        if self._dropped(node):
            return ""
        if self._depth >= _MAX_DEPTH:
            return self.flatten(node)
        self._depth += 1
        try:
            return self._inline_element(node)
        finally:
            self._depth -= 1

    def _inline_element(self, node: Element) -> str:
        tag = node.tag
        if tag == "header" and self._main_content:
            return "".join(self._inline(heading) for heading in node.css(_HEADING_SELECTOR))
        if tag == "br":
            return "\n"
        if tag == "img":
            return self._image(node)
        if tag == "a":
            return self._link(node)
        if tag in ("strong", "b"):
            return self._emphasis(node, "**")
        if tag in ("em", "i"):
            return self._emphasis(node, "*")
        if tag == "code":
            return _code_span(" ".join(self._raw(node).split()))
        if tag in _BLOCK_TAGS:
            return f"\n{self._inline_children(node)}\n"
        return self._inline_children(node)

    def _emphasis(self, node: Element, marker: str) -> str:
        if marker in self._open:
            return self._inline_children(node)
        self._open.add(marker)
        try:
            return _around(self._inline_children(node), lambda text: f"{marker}{text}{marker}")
        finally:
            self._open.discard(marker)

    def _inline_children(self, node: Element) -> str:
        return _join_pieces([self._inline(child) for child in node.children])

    def flatten(self, node: Element) -> str:
        return _escape(_WHITESPACE.sub(" ", self._raw(node)))

    def _raw(self, node: Element) -> str:
        parts: list[str] = []
        stack: list[Element | str] = list(reversed(node.children))
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                parts.append(item)
            elif item.tag == "br":
                parts.append("\n")
            elif not self._dropped(item):
                stack.extend(reversed(item.children))
        return "".join(parts)

    def _dropped(self, element: Element) -> bool:
        attrs = element.attrs
        if element.tag in _ALWAYS_DROP or "hidden" in attrs or attrs.get("aria-hidden") == "true":
            return True
        if not self._main_content:
            return False
        if element.tag == "nav" or attrs.get("role") == "navigation":
            return True
        if element.tag in _BOILERPLATE_TAGS or attrs.get("role") in _BOILERPLATE_ROLES:
            return not _inside_main(element)
        return False

    def _link(self, element: Element) -> str:
        text = self._inline_children(element)
        href = element.attrs.get("href", "").strip()
        if href.startswith("#") and text.strip() in _PERMALINK_MARKS:
            return ""
        url = _resolve_allowed(self._base, element.attrs.get("href"), _LINK_SCHEMES)
        if url is None or not text.strip() or not self._spend(url):
            return text
        return _around(text, lambda body: f"[{body}]({_target(url)})")

    def _image(self, element: Element) -> str:
        alt = _escape(" ".join(element.attrs.get("alt", "").split()))
        url = _resolve_allowed(self._base, element.attrs.get("src"), _IMAGE_SCHEMES)
        if url is None or not self._spend(url):
            return alt
        return f"![{alt}]({_target(url)})"

    def _spend(self, url: str) -> bool:
        if self._spent >= self._budget:
            return False
        self._spent += len(_target(url))
        return True

    def _fence(self, element: Element) -> str:
        code = self._raw(element).strip("\n")
        longest = max((len(run) for run in _BACKTICKS.findall(code)), default=0)
        fence = "`" * max(3, longest + 1)
        return f"{fence}{_language(element)}\n{code}\n{fence}"

    def _list(self, element: Element) -> str:
        ordered = element.tag == "ol"
        number = _start(element.attrs.get("start"))
        items: list[str] = []
        for child in element.children:
            if not isinstance(child, Element) or child.tag != "li" or self._dropped(child):
                continue
            marker = f"{number}. " if ordered else "- "
            number += 1
            lines = "\n\n".join(self._blocks(child)).splitlines() or [""]
            pad = " " * len(marker)
            body = [marker + lines[0]] + [f"{pad}{line}" if line else "" for line in lines[1:]]
            items.append("\n".join(body).rstrip())
        return "\n".join(items)

    def _table(self, element: Element) -> str:
        rows: list[list[Element]] = []
        for row in element.iter():
            if row.tag != "tr" or _ancestor(row, "table") is not element:
                continue
            if self._hidden_within(row, element):
                continue
            cells = [
                cell
                for cell in row.children
                if isinstance(cell, Element)
                and cell.tag in ("td", "th")
                and not self._dropped(cell)
            ]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        table = [
            [" ".join(self._inline_children(cell).split()) for cell in cells] for cells in rows
        ]
        width = len(rows[0])
        spans = any(
            "colspan" in cell.attrs or "rowspan" in cell.attrs for cells in rows for cell in cells
        )
        nested = element.css_first("table") is not None or _ancestor(element, "table") is not None
        if spans or nested or any(len(cells) != width for cells in rows):
            return "\n".join(_safe_line(" | ".join(cells)) for cells in table)
        escaped = [[cell.replace("|", "\\|") for cell in cells] for cells in table]
        lines = [_row(escaped[0]), _row(["---"] * width), *(_row(cells) for cells in escaped[1:])]
        return "\n".join(lines)


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _paragraph(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(_safe_line(line) for line in lines if line)


def _safe_line(line: str) -> str:
    if line[:1] in ("#", ">", "+", "-"):
        return "\\" + line
    return re.sub(r"^(\d+)\.", r"\1\\.", line)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def _escape(text: str) -> str:
    return _ESCAPE.sub(r"\\\1", text)


def _around(inner: str, wrap: Callable[[str], str]) -> str:
    body = inner.strip()
    if not body:
        return inner
    head = inner[: len(inner) - len(inner.lstrip())]
    tail = inner[len(inner.rstrip()) :]
    return head + wrap(body) + tail


def _code_span(text: str) -> str:
    if not text:
        return ""
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text[0] == "`" or text[-1] == "`" else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _target(url: str) -> str:
    if _NEEDS_BRACKETS.search(url):
        return "<" + url.replace("<", "%3C").replace(">", "%3E") + ">"
    return url


def _resolve(base: str, value: str) -> str | None:
    try:
        return urljoin(base, value.strip())
    except ValueError:
        return None


def _resolve_allowed(base: str, value: str | None, schemes: frozenset[str]) -> str | None:
    if value is None or not value.strip():
        return None
    url = _resolve(base, value)
    if url is None or len(url) > _MAX_URL:
        return None
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        return None
    return url if scheme in schemes else None


def _join_pieces(pieces: list[str]) -> str:
    text = ""
    for piece in pieces:
        if text.endswith("!") and piece.lstrip().startswith(("[", "![")):
            text = text[:-1] + "\\!"
        text += piece
    return text


def _start(value: str | None) -> int:
    try:
        number = int(value or "1")
    except ValueError:
        return 1
    return number if 0 <= number <= 1_000_000_000 else 1


def _language(pre: Element) -> str:
    code = pre.css_first("code")
    for node in (pre, code):
        if node is None:
            continue
        match = _LANGUAGE.search(node.attrs.get("class", ""))
        if match:
            return match.group(1)
    return ""


def _inside_main(element: Element) -> bool:
    parent = element.parent
    while parent is not None:
        if parent.tag in _MAIN_TAGS or parent.attrs.get("role") == "main":
            return True
        parent = parent.parent
    return False


def _ancestor(element: Element, *tags: str) -> Element | None:
    parent = element.parent
    while parent is not None:
        if parent.tag in tags:
            return parent
        parent = parent.parent
    return None
