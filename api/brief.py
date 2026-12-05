"""Render an assignment as a self-contained Markdown file.

Assignments carry the whole brief in `description`, as Brightspace HTML. The
page renders it, but there was nothing to keep: the only download in the view
was for *attached files*, which most assignments do not have (ECE 4436A's
Assignment 03 and its individual report have none — the instructions are the
description). "Save the brief" therefore needs its own endpoint.

Markdown, not PDF: the container has no HTML-to-PDF renderer worth shipping for
this, and Markdown stays readable in every editor, in git, and in the workspace
viewer. The conversion is deliberately small and predictable — Brightspace
descriptions are a narrow subset (paragraphs, lists, bold/italic, links, and
tables for the marks breakdown), and a general converter would add a dependency
for the sake of tag soup we never receive.
"""
from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser

_BLOCK = {"p", "div", "section", "article", "tr", "table", "ul", "ol", "blockquote"}
_HEADINGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####"}


class _Md(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.pre = 0
        self._in_table = 0
        self._cell: list[str] | None = None
        self._cells: list[str] = []
        self._link: list[str] | None = None
        self._href = ""

    # -- helpers ---------------------------------------------------------
    def _break(self, count: int = 1) -> None:
        """A line break, unless we are inside a table cell.

        Brightspace wraps cell text in <p>, and honouring those inside a cell
        split every row across several lines with blank gaps between them.
        """
        if self._cell is None:
            self._newline(count)
        elif count and not "".join(self._cell[-1:]).endswith(" "):
            self._cell.append(" ")

    def _newline(self, count: int = 1) -> None:
        tail = "".join(self.out[-3:])
        wants = "\n" * count
        if not tail.endswith(wants):
            self.out.append(wants)

    def _write(self, text: str) -> None:
        if self._cell is not None:
            self._cell.append(text)
        elif self._link is not None:
            self._link.append(text)
        else:
            self.out.append(text)

    # -- parser hooks ----------------------------------------------------
    def handle_starttag(self, tag: str, attrs) -> None:
        a = dict(attrs)
        if tag in _HEADINGS:
            self._break(2)
            self.out.append(_HEADINGS[tag] + " ")
        elif tag == "br":
            self._break(1)
        elif tag in _BLOCK and tag not in ("tr",):
            self._break(2 if tag in ("p", "div") else 1)
        elif tag == "table":
            self._in_table += 1
            self._break(2)
        elif tag == "tr":
            self._newline(1)
            self._cells = []
            self._cell = []
        elif tag in ("td", "th"):
            self._cell = []
        elif tag == "li":
            self._break(1)
            self.out.append("- ")
        elif tag in ("strong", "b"):
            self._write("**")
        elif tag in ("em", "i"):
            self._write("*")
        elif tag == "code":
            self._write("`")
        elif tag == "a":
            self._href = a.get("href") or ""
            self._link = []
        elif tag == "hr":
            self._newline(2)
            self.out.append("---")
            self._newline(2)

    def handle_endtag(self, tag: str) -> None:
        if tag in _HEADINGS:
            self._break(2)
        elif tag in _BLOCK and tag not in ("tr", "table"):
            self._break(2)
        elif tag == "table":
            self._in_table = max(0, self._in_table - 1)
            self._newline(2)
        elif tag == "tr":
            if self._cell is not None:
                self._cells.append(" ".join("".join(self._cell).split()))
                self._cell = None
            row = [c for c in self._cells if c]
            if row:
                self.out.append("| " + " | ".join(row) + " |")
                self._newline(1)
            self._cells = []
        elif tag in ("td", "th"):
            if self._cell is not None:
                self._cells.append(" ".join("".join(self._cell).split()))
                self._cell = None
        elif tag in ("strong", "b"):
            self._write("**")
        elif tag in ("em", "i"):
            self._write("*")
        elif tag == "code":
            self._write("`")
        elif tag == "a":
            text = "".join(self._link or []).strip()
            self._link = None
            if text:
                href = self._href.strip()
                self._write(f"[{text}]({href})" if href else text)

    def handle_data(self, data: str) -> None:
        text = re.sub(r"\s+", " ", data)
        if self.pre:
            text = data
        if text:
            self._write(text)

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag == "br":
            self._newline(1)
        elif tag == "hr":
            self._newline(2)
            self.out.append("---")
            self._newline(2)


def html_to_markdown(source: str | None) -> str:
    if not source:
        return ""
    parser = _Md()
    parser.feed(source)
    parser.close()
    text = "".join(parser.out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Table rows: drop the whitespace the source HTML leaves between </tr> and
    # <tr>, and keep the rows adjacent (a blank line between rows breaks the
    # table when the file is read back as markdown).
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            while lines and not lines[-1].strip():
                lines.pop()
            lines.append(stripped)
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _fmt_due(value: object) -> str:
    """Due date in the configured zone, the same contract the UI and prompt use."""
    from agent.timeutil import fmt_local, parse_harness_dt

    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from sync.config import Config

        cfg = Config.load()
    except Exception:
        cfg = None
    if parse_harness_dt(raw, cfg) is None:
        return raw
    return fmt_local(raw, cfg)


def render_brief(assignment: dict, course_code: str = "") -> str:
    """A complete, readable brief: the facts first, then Brightspace's text."""
    title = str(assignment.get("title") or "Assignment").strip()
    lines: list[str] = [f"# {title}", ""]

    facts: list[tuple[str, str]] = []
    if course_code:
        facts.append(("Course", course_code))
    due = _fmt_due(assignment.get("due_at"))
    if due:
        facts.append(("Due", due))
    if assignment.get("points") is not None:
        facts.append(("Points", f"{assignment['points']}"))
    if assignment.get("weight") is not None:
        facts.append(("Weight", f"{assignment['weight']}%"))
    if assignment.get("category"):
        facts.append(("Category", str(assignment["category"])))
    if assignment.get("group_category"):
        team = assignment.get("group_name")
        facts.append(("Group", f"{team} (team submission)" if team
                      else "team submission"))
    if assignment.get("status"):
        facts.append(("Status", str(assignment["status"])))
    avail = assignment.get("availability") or {}
    if isinstance(avail, dict) and avail.get("EndDate"):
        closes = _fmt_due(avail["EndDate"])
        if closes:
            facts.append(("Closes", closes))

    for key, value in facts:
        lines.append(f"- **{key}:** {value}")
    if facts:
        lines.append("")

    url = str(assignment.get("url") or "").strip()
    if url:
        lines += [f"Submit / open in Brightspace: <{url}>", ""]

    attachments = assignment.get("attachments") or []
    if attachments:
        lines += ["## Attached files", ""]
        for at in attachments:
            name = at.get("FileName") or "file"
            size = at.get("Size")
            suffix = ""
            if isinstance(size, (int, float)) and size > 0:
                suffix = f" ({round(size / 1024)} KB)"
            lines.append(f"- {name}{suffix}")
        lines.append("")

    body = html_to_markdown(assignment.get("description"))
    if body:
        lines += ["## Brief", "", body, ""]
    else:
        lines += ["## Brief", "", "_Brightspace has no description for this "
                  "assignment; see the link above._", ""]

    rubrics = assignment.get("rubrics") or []
    if rubrics:
        lines += ["## Rubric", ""]
        for rub in rubrics:
            name = rub.get("Name") or "Rubric"
            lines.append(f"### {name}")
            rows = rub.get("Criteria") or rub.get("Rows") or []
            for row in rows if isinstance(rows, list) else []:
                label = ""
                if isinstance(row, dict):
                    label = (row.get("Name") or row.get("Text") or "").strip()
                    cells = row.get("Cells") or []
                    parts = []
                    for c in cells if isinstance(cells, list) else []:
                        if isinstance(c, dict):
                            t = (c.get("Description") or {}).get("Text") \
                                if isinstance(c.get("Description"), dict) else None
                            if t:
                                parts.append(" ".join(str(t).split()))
                    if parts:
                        label = f"{label}: " + " / ".join(parts)
                if label:
                    lines.append(f"- {label}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def brief_filename(title: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "", str(title or "assignment")).strip()
    safe = re.sub(r"\s+", " ", safe).strip(" .") or "assignment"
    return f"{safe[:80]}.md"
