"""Comment HTML of a tasks provider as markdown, and as one line of plain text.

Jira and Azure DevOps both give a comment as HTML. Nothing of this HTML reaches
the page: the text is escaped, and only the tags below become markdown.
"""
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote

SUMMARY_LENGTH = 300

_MARKS = {"b": "**", "strong": "**", "i": "*", "em": "*",
          "del": "~~", "s": "~~", "strike": "~~"}
_CODE = {"code", "tt", "pre"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_BLOCKS = {"p", "div", "pre", "ul", "ol", "li", "table", "tr", "td", "th",
           "blockquote", "hr", "br", *_HEADINGS}
# These tags have no end tag.
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
         "meta", "param", "source", "track", "wbr"}
_HIDDEN_TAGS = {"script", "style"}
# Jira adds an icon and the status of today to each link to another issue.
_HIDDEN_CLASSES = {"icon", "jira-macro-single-issue-export-pdf"}


@dataclass
class _Element:
    """An open tag and the markdown of its content."""

    tag: str = ""
    href: str = ""
    hidden: bool = False
    in_code: bool = False
    in_cell: bool = False
    parts: list[str] = field(default_factory=list)
    # Only for a list: the number of the next item.
    number: int = 1
    # Only for a table row.
    cells: list[str] = field(default_factory=list)
    # Only for a table.
    rows: list[list[str]] = field(default_factory=list)


def convert_comment(source: str) -> tuple[str, str]:
    """The comment as ``(summary, body)``: a line of plain text, and markdown."""
    converter = _Converter()
    converter.feed(source)
    converter.close()
    return converter.result()


class _Converter(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._open = [_Element()]
        self._plain: list[str] = []

    def result(self) -> tuple[str, str]:
        while len(self._open) > 1:
            self._close_last()
        summary = " ".join("".join(self._plain).split())
        return summary[:SUMMARY_LENGTH], "".join(self._open[0].parts).strip()

    def handle_starttag(self, tag: str,
                        attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        parent = self._open[-1]
        hidden = (parent.hidden or tag in _HIDDEN_TAGS
                  or not _HIDDEN_CLASSES.isdisjoint(
                      values.get("class", "").split()))
        if tag in _BLOCKS:
            self._plain.append(" ")
        if tag not in _VOID:
            self._open.append(_Element(
                tag=tag, href=values.get("href", "").strip(), hidden=hidden,
                in_code=parent.in_code or tag in _CODE,
                in_cell=parent.in_cell or tag in ("td", "th")))
        if hidden:
            return
        if tag == "br":
            parent.parts.append("\n" if parent.in_code else "  \n")
        elif tag == "hr" and not parent.in_code:
            # Not "---": this would make a heading of the line above it.
            self._add("\n\n***\n\n")
        elif tag == "img":
            self.handle_data(_image_name(values))
        elif tag == "object":
            # Jira shows an attached video this way, without its name.
            is_video = values.get("type", "").startswith("video/")
            self.handle_data("attached video" if is_video else "attached file")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCKS:
            self._plain.append(" ")
        if all(element.tag != tag for element in self._open):
            return
        # A tag that was not closed ends together with the tag around it.
        while self._close_last() != tag:
            pass

    def handle_data(self, data: str) -> None:
        element = self._open[-1]
        if element.hidden:
            return
        self._plain.append(data)
        if element.in_code:
            element.parts.append(data.replace("\r\n", "\n"))
        else:
            self._add(_escape(re.sub(r"\s+", " ", data)))

    def _add(self, text: str) -> None:
        """Add markdown to the open element, without double spaces or lines.

        Four spaces at the start of a line would make it a code block. The
        backticks of two code parts must not become one longer mark.
        """
        element = self._open[-1]
        if not element.in_code and element.parts:
            if element.parts[-1].endswith("\n\n"):
                text = text.lstrip()
            elif element.parts[-1][-1].isspace():
                text = text.removeprefix(" ")
            elif element.parts[-1][-1] == "`" and text.startswith("`"):
                text = " " + text
        if text:
            element.parts.append(text)

    def _close_last(self) -> str:
        element = self._open.pop()
        if not element.hidden:
            self._add(self._markdown(element, "".join(element.parts)))
        return element.tag

    def _markdown(self, element: _Element, content: str) -> str:
        """The markdown of an element that was closed."""
        tag, parent = element.tag, self._open[-1]
        if parent.in_code:
            return content
        if tag in _CODE:
            return _code(content, is_block=tag == "pre" and not element.in_cell,
                         in_cell=element.in_cell)
        if tag in _MARKS:
            is_marked = any(_MARKS.get(outer.tag) == _MARKS[tag]
                            for outer in self._open)
            return content if is_marked else _around(
                content, _MARKS[tag], _MARKS[tag])
        if tag == "a" and re.match(r"https?://", element.href, re.IGNORECASE):
            # A link text has only one line.
            return _around(re.sub(r"\s+", " ", content),
                           "[", f"]({_link_target(element.href)})")
        if tag in _HEADINGS:
            return _block("#### " + _one_line(content)) if content.strip() else ""
        if tag == "li":
            return self._list_item(content.strip()) if content.strip() else ""
        if tag in ("ul", "ol"):
            # An empty line before an inner list puts space between all items.
            is_inner = any(outer.tag == "li" for outer in self._open)
            return f"\n{content.strip()}\n" if is_inner else _block(content)
        if tag in ("td", "th"):
            return self._cell(content)
        if tag == "tr":
            return self._row(element, content)
        if tag == "table":
            return _table(element) + content
        if tag == "blockquote":
            return _block("> " + content.strip().replace("\n", "\n> "))
        if tag in _BLOCKS:
            return _block(content)
        return content

    def _list_item(self, content: str) -> str:
        items = self._open[-1]
        marker = "- "
        if items.tag == "ol":
            marker = f"{items.number}. "
            items.number += 1
        indent = " " * len(marker)
        # An empty line between two items would put space between all items.
        is_new_line = items.parts and items.parts[-1].endswith("\n")
        return ("" if is_new_line else "\n") + marker + content.replace(
            "\n", "\n" + indent) + "\n"

    def _cell(self, content: str) -> str:
        """Give the cell to its row. A cell outside a row stays text."""
        if self._open[-1].tag != "tr":
            return _block(content)
        self._open[-1].cells.append(_one_line(content))
        return ""

    def _row(self, row: _Element, content: str) -> str:
        """Give the row to its table. Markdown has no table inside a cell."""
        table = next((outer for outer in reversed(self._open)
                      if outer.tag == "table"), None)
        if table is None or table.in_cell:
            return _block(" ".join([*row.cells, content]))
        table.rows.append(row.cells)
        return content


def _escape(text: str) -> str:
    """Text that markdown shows as it is: no mark, no link, no HTML, no list."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text)


def _link_target(href: str) -> str:
    """An address that cannot end the markdown link around it."""
    return _escape(re.sub(r"[\s<>\\`|\"]", lambda match: quote(match[0]), href))


def _image_name(attrs: dict[str, str]) -> str:
    """The file name of an image, empty for an image that is only decoration."""
    name = attrs.get("data-attachment-name") or attrs.get("alt")
    if name or "alt" in attrs:
        return name or ""
    path, _, query = attrs.get("src", "").partition("#")[0].partition("?")
    # Azure DevOps has the name in the query, and only an id in the path.
    file_name = (parse_qs(query).get("fileName") or [path.rsplit("/", 1)[-1]])[0]
    return file_name if "." in file_name else "image"


def _one_line(content: str) -> str:
    return " ".join(content.split())


def _block(content: str) -> str:
    content = content.strip()
    return f"\n\n{content}\n\n" if content else ""


def _around(content: str, start: str, end: str) -> str:
    """Put marks around the content. A mark next to a space does not work."""
    text = content.strip()
    # Only a block has a line end that is not the one of a ``<br>``.
    if not text or "\n" in content.replace("  \n", ""):
        return content
    before = " " if content[0].isspace() else ""
    after = " " if content[-1].isspace() else ""
    return before + start + text + end + after


def _code(content: str, is_block: bool, in_cell: bool) -> str:
    """Code between more backticks than it has itself."""
    if not content.strip():
        return content
    longest = max(map(len, re.findall("`+", content)), default=0)
    if is_block:
        fence = "`" * max(3, longest + 1)
        content = content.strip("\n")
        return f"\n\n{fence}\n{content}\n{fence}\n\n"
    content = _one_line(content)
    if in_cell and "|" in content:
        # A "|" ends the cell, also inside code.
        return _escape(content)
    fence = "`" * (longest + 1)
    if longest:
        content = f" {content} "
    return fence + content + fence


def _table(table: _Element) -> str:
    """The first row is the head: a markdown table must have one."""
    width = max(map(len, table.rows), default=0)
    if not width:
        return ""
    # Markdown does not show a cell that is right of the last cell of the head.
    lines = ["| " + " | ".join(cells + [""] * (width - len(cells))) + " |"
             for cells in table.rows]
    lines.insert(1, "|" + " --- |" * width)
    return _block("\n".join(lines))
