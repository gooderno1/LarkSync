"""Read-only Markdown dependency extraction. No resolution through a browser or an HTTP client."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Iterator

from markdown_it import MarkdownIt
from markdown_it.rules_inline.state_inline import StateInline


def complete_rendered_links(text: str, links: list[tuple[str, str]]) -> bool:
    """Compare actual hrefs, including repeats and fragments, with the renderer's intent."""
    if not links:
        return True
    for tables in (False, True):
        parser = MarkdownIt("commonmark")
        if tables:
            parser.enable("table")
        expected = Counter((kind, parser.normalizeLink(url)) for kind, url in links)
        observed = Counter(
            (token.type, token.attrGet("src" if token.type == "image" else "href"))
            for block in parser.parse(text) for token in (block.children or ())
            if token.type in {"image", "link_open"}
        )
        if any(observed[key] != count for key, count in expected.items()):
            return False
    return True


@dataclass(frozen=True)
class Destination:
    value: str
    syntax: str


class _HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[Destination] = []

    def handle_starttag(self, tag, attrs):
        if tag not in {"a", "img", "audio", "video", "source", "object", "embed", "track", "iframe", "link"}:
            return
        for key, value in attrs:
            if key in {"href", "src", "poster", "data"} and value:
                self.items.append(Destination(value, "html"))
            elif key in {"srcset", "imagesrcset"} and value:
                self.items.extend(_srcset(value))


def _srcset(value: str) -> Iterator[Destination]:
    # A comma within a URL is data. Only a trailing comma or a descriptor
    # separator terminates a candidate. Do not guess unsupported descriptors.
    cursor = 0
    while cursor < len(value):
        while cursor < len(value) and value[cursor] in " \t\r\n\f,":
            cursor += 1
        start = cursor
        while cursor < len(value) and value[cursor] not in " \t\r\n\f":
            cursor += 1
        url = value[start:cursor]
        if not url:
            return
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            stop = value.find(",", cursor)
            if stop < 0:
                stop = len(value)
            descriptor = value[cursor:stop].strip()
            if descriptor and not re.fullmatch(r"(?:[0-9]+w|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)x)", descriptor):
                yield Destination("", "unresolved")
                return
            cursor = stop + 1
        yield Destination(url, "html")


def _extension(state: StateInline, silent: bool) -> bool:
    # Only after CommonMark's code, escape, link and image rules. The fallback
    # also makes malformed links visible instead of claiming a complete archive.
    start = state.pos
    source = state.src
    if source[start] not in "![":
        return False
    pos = start + int(source[start] == "!")
    if pos >= state.posMax or source[pos] != "[":
        return False
    line = source.find("\n", pos, state.posMax)
    stop = state.posMax if line < 0 else line
    if source.startswith("[[", pos):
        end = source.find("]]", pos + 2, stop)
        if end < 0:
            return False
        dest, separator, _ = source[pos + 2 : end].partition("|")
        if separator:
            dest = dest.removesuffix("\\")
        dest = dest.strip()
        kind = "wiki"
        after = end + 2
    else:
        end = source.find("]", pos + 1, stop)
        if end < 0 or end + 1 >= stop or "[" in source[pos + 1 : end]:
            return False
        if source[end + 1] == "[":
            close = source.find("]", end + 2, stop)
            if close < 0:
                return False
            kind = "unresolved"
            dest = ""
            after = close + 1
        elif source[end + 1] == "(":
            depth = 1
            after = end + 2
            while after < stop and depth:
                char = source[after]
                if char == "\\" and after + 1 < stop:
                    after += 2
                    continue
                depth += int(char == "(") - int(char == ")")
                after += 1
            dest = source[end + 2 : after - 1].strip() if not depth else ""
            if dest.startswith("<") and dest.endswith(">"):
                dest = dest[1:-1]
            kind = "nonstandard" if dest else "unresolved"
        else:
            return False
    if not silent:
        token = state.push("workset_link", "", 0)
        token.content = dest
        token.meta["syntax"] = kind
    state.pos = after
    return True


def destinations(text: str) -> Iterator[Destination]:
    # GFM rendering can discard extra cells, including unescaped wiki pipes.
    # Parse the complete original row as inline content instead.
    parser = MarkdownIt("commonmark")
    parser.inline.ruler.after("image", "local_references", _extension)
    # A comment and code block are not live references.
    for block in parser.parse(text):
        tokens = block.children if block.type == "inline" else [block]
        for node in tokens or ():
            if node.type in ("html_inline", "html_block"):
                links = _HTMLLinks()
                links.feed(node.content)
                links.close()
                yield from links.items
            elif node.type == "image":
                yield Destination(str(node.attrGet("src") or ""), "image")
            elif node.type == "link_open":
                yield Destination(str(node.attrGet("href") or ""), "markdown")
            elif node.type == "workset_link":
                yield Destination(node.content, node.meta["syntax"])


_PAGE = re.compile(r"(?:^|&)page=([1-9][0-9]{0,8})(?:&|$)", re.I)


def pdf_page(fragment: str) -> int | None:
    match = _PAGE.search(fragment)
    return int(match[1]) if match else None
