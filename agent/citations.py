"""Turn-scoped citation registry — maps harness refs to cite_ids for [cite:N] markers."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sync.config import Config
from sync.db import DB

PAGE_RE = re.compile(r"<!--\s*page\s+(\d+)\s*-->", re.I)


def build_page_index(lines: list[str]) -> list[tuple[int, int]]:
    """(line_no, page_no) sorted by line. Content before first marker is page 1."""
    index: list[tuple[int, int]] = [(0, 1)]
    for i, line in enumerate(lines):
        m = PAGE_RE.search(line)
        if m:
            index.append((i, int(m.group(1))))
    return index


def page_at_line(index: list[tuple[int, int]], line: int) -> int:
    page = 1
    for ln, pg in index:
        if ln > line:
            break
        page = pg
    return page


def read_window(
    lines: Iterable[str], offset: int, limit: int,
) -> tuple[list[str], int, list[tuple[int, int]]]:
    """Read lines[offset:offset+limit] from an iterator in a single pass.

    Returns (window, total_lines, page_index). Callers can bound their memory
    while still counting every line and collecting the page markers for the
    whole file — slicing the text instead made total_lines describe only the
    part that had been read, so a large file appeared to end early.
    """
    page_index: list[tuple[int, int]] = [(0, 1)]
    window: list[str] = []
    total = 0
    for i, raw in enumerate(lines):
        total = i + 1
        line = raw.rstrip("\r\n")
        m = PAGE_RE.search(line)
        if m:
            page_index.append((i, int(m.group(1))))
        if offset <= i < offset + limit:
            window.append(line)
    return window, total, page_index


def page_segments(text: str) -> list[tuple[int, str]]:
    """Split content into (page, text) segments at <!-- page N --> markers.

    A single read can span several pages. Registering one citation for the whole
    read gives the model a single id whose page is wherever the read started, so
    every statement drawn from later pages in that read cites the first page and
    the page number looks wrong for most of the answer. One segment per page is
    what makes a per-page citation possible.
    """
    out: list[tuple[int, str]] = []
    matches = list(PAGE_RE.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((int(m.group(1)), text[m.start():end]))
    return out


def page_from_chunk_text(text: str) -> int | None:
    """Last <!-- page N --> marker inside a search snippet/chunk."""
    pages = [int(m.group(1)) for m in PAGE_RE.finditer(text)]
    return pages[-1] if pages else None


def line_at_page(index: list[tuple[int, int]], page: int) -> int | None:
    """First line belonging to `page`, or None when the file has no such page.

    `index` comes from build_page_index, which seeds (0, 1) so content before
    the first marker counts as page 1.
    """
    for ln, pg in index:
        if pg == page:
            return ln
    return None


def pages_in_file(index: list[tuple[int, int]]) -> int | None:
    """Highest page number, or None when the file carries no markers.

    build_page_index seeds (0, 1) unconditionally, so a marker-less file would
    otherwise report a single page and invite a `pages` read that resolves to
    line 0. len(index) == 1 means "seed only" — no markers.
    """
    if len(index) <= 1:
        return None
    return max(pg for _, pg in index)


def lines_for_pages(
    index: list[tuple[int, int]], start: int, end: int, total: int,
) -> tuple[int, int] | None:
    """(first_line, end_line_exclusive) covering pages start..end inclusive.

    end_line is the line where the first page after `end` begins, else `total`.
    None when the range is inverted or `start` is not a page in this file.
    """
    if end < start:
        return None
    first = line_at_page(index, start)
    if first is None:
        return None
    for ln, pg in index:
        if pg > end:
            # A marker on the same line as `first` means `start` has no lines of
            # its own — a blank page was skipped during extraction
            # (sync/sync.py:931-934), so page `start` has no marker at all. The
            # span would be empty; report "not present" instead of returning "".
            return (first, ln) if ln > first else None
    return first, total


def _page_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(start, end_exclusive) line spans, one per page, in order."""
    starts = sorted({i for i, ln in enumerate(lines) if PAGE_RE.search(ln)})
    if not starts or starts[0] != 0:
        starts = [0, *starts]
    return [(s, starts[k + 1] if k + 1 < len(starts) else len(lines))
            for k, s in enumerate(starts)]


def _hard_cut(lines: list[str], budget: int) -> list[str]:
    """Greedy whole-line cut that fits `budget`; always keeps at least one line."""
    kept: list[str] = []
    used = 0
    for ln in lines:
        add = len(ln) + 1
        if kept and used + add > budget:
            break
        kept.append(ln)
        used += add
    return kept or lines[:1]


def bound_pages(lines: list[str], budget: int) -> tuple[list[str], int]:
    """Keep whole pages from the start of `lines` while they fit `budget`.

    Returns (kept_lines, pages_kept). Cutting on a page boundary is what lets
    the caller report exactly which pages were delivered instead of silently
    returning a partial read — the failure that made "explain page 57" answer
    "I got as far as page 54".

    When the FIRST page alone exceeds the budget it cannot be cut on a boundary,
    so it is hard-cut in whole lines and still counted as one page. That is a
    PARTIAL page, and it cannot be detected from `pages_kept` — the caller must
    compare `len(kept_lines)` against `len(lines)` and report the read as
    truncated. Do not "fix" this by returning a fractional page count.

    `pages_kept` also counts marker-delimited blocks, which equal page numbers
    only when numbering is contiguous; the caller derives the last delivered
    page from the page index, never from `pages_kept` arithmetic.
    """
    blocks = _page_blocks(lines)
    kept: list[str] = []
    pages = 0
    for start, end in blocks:
        block = lines[start:end]
        if not kept and len("\n".join(block)) > budget:
            return _hard_cut(block, budget), 1
        if kept and len("\n".join(kept + block)) > budget:
            break
        kept.extend(block)
        pages += 1
    return kept, pages


def _label_for_ref(ref: str, db: DB) -> str:
    if ref.startswith("overview/"):
        try:
            nid = int(ref.split("/")[1])
        except (IndexError, ValueError):
            return ref
        row = db.conn.execute(
            "SELECT title FROM content_nodes WHERE id=?", (nid,),
        ).fetchone()
        return row["title"] if row else ref
    name = Path(ref).name
    if name.endswith(".md"):
        name = name[:-3]
    return name or ref


def _resolve_file(db: DB, course_id: int | None, ref: str) -> tuple[int | None, int | None, str]:
    """Return (file_id, node_id, kind) for a harness ref."""
    if ref.startswith("overview/"):
        try:
            nid = int(ref.split("/")[1])
        except (IndexError, ValueError):
            return None, None, "overview"
        q = "SELECT id FROM content_nodes WHERE id=?"
        params: list = [nid]
        if course_id is not None:
            q += " AND course_id=?"
            params.append(course_id)
        row = db.conn.execute(q, params).fetchone()
        return None, row["id"] if row else nid, "overview"

    if ref.startswith("announcements/"):
        return None, None, "announcement"

    q = "SELECT id, content_node_id, path FROM files WHERE path=?"
    params = [ref]
    if course_id is not None:
        q += " AND course_id=?"
        params.append(course_id)
    row = db.conn.execute(q, params).fetchone()
    if row:
        return row["id"], row["content_node_id"], "file"

    # suffix match — refs from search may omit term prefix variants.
    # Extracted .md files are stored in the DB under their .pdf path, so also
    # try the .pdf name variant when the ref ends in .md.
    if course_id is not None:
        candidates = [Path(ref).name]
        if Path(ref).suffix.lower() == ".md":
            candidates.append(Path(ref).with_suffix(".pdf").name)
        for name in candidates:
            row = db.conn.execute(
                "SELECT id, content_node_id, path FROM files WHERE course_id=? AND path LIKE ? "
                "ORDER BY length(path) LIMIT 1",
                (course_id, f"%{name}"),
            ).fetchone()
            if row:
                return row["id"], row["content_node_id"], "file"
    return None, None, "file"


def _source_file(db: DB, course_id: int | None, md_ref: str) -> tuple[int | None, int | None]:
    """The viewer-visible `files` row for an extracted `.md` ref.

    Returns (file_id, content_node_id) of a same-stem, non-`.md` sibling row,
    preferring `.pdf` (the rendered form). The `.md` sibling is a corpus/index
    artifact: `list_files()` hides it whenever a same-stem brother exists, so a
    citation carrying the `.md` row's id lands on a file the content viewer
    cannot find and shows "No file attached to this topic."

    Looking only for a `.pdf` row was not enough: an office topic's converted
    `.pdf` is NOT a `files` row (it is served off the `.pptx`/`.docx` row via
    /converted-pdf), so the lookup missed and fell back to the hidden `.md` id.
    """
    p = Path(md_ref)
    if p.suffix.lower() != ".md":
        return None, None
    q = "SELECT id, path, content_node_id FROM files"
    params: list = []
    if course_id is not None:
        q += " WHERE course_id=?"
        params.append(course_id)
    ranked: list[tuple[int, int, int | None]] = []
    for row in db.conn.execute(q, params).fetchall():
        rp = Path(row["path"] or "")
        if rp.suffix.lower() == ".md" or rp.parent != p.parent or rp.stem != p.stem:
            continue
        rank = 0 if rp.suffix.lower() == ".pdf" else 1
        ranked.append((rank, row["id"], row["content_node_id"]))
    if not ranked:
        return None, None
    ranked.sort(key=lambda t: (t[0], t[1]))
    _, fid, nid = ranked[0]
    return fid, nid


def page_before_offset(text: str, at: int | None) -> int | None:
    """Page governing char offset `at`: last `<!-- page N -->` strictly
    before it. No markers → None (never fabricate). at<0/None → first
    marker's page (mirrors build_page_index's pre-marker convention)."""
    marks = [(m.start(), int(m.group(1))) for m in PAGE_RE.finditer(text or "")]
    if not marks:
        return None
    if at is None or at < 0:
        return marks[0][1]
    page = 1
    for pos, pg in marks:
        if pos < at:
            page = pg
        else:
            break
    return page


def chunk_page(text: str, at: int | None) -> int | None:
    """Page governing char offset `at` inside a windowed chunk: last
    `<!-- page N -->` strictly before it. Unlike page_before_offset, a chunk
    may start mid-page, so content preceding all visible markers resolves to
    the first marker (nearest knowable page) — never page 1, which is what
    mislabeled mid-document matches as the first page. No markers → None
    (never fabricate). at<0/None → first marker's page."""
    marks = [(m.start(), int(m.group(1))) for m in PAGE_RE.finditer(text or "")]
    if not marks:
        return None
    if at is None or at < 0:
        return marks[0][1]
    for pos, pg in reversed(marks):
        if pos < at:
            return pg
    return marks[0][1]


@dataclass
class CitationRegistry:
    db: DB
    cfg: Config
    default_course_id: int | None = None
    _next_id: int = 1
    _seen: set[tuple] = field(default_factory=set)
    sources: list[dict] = field(default_factory=list)

    def _dedupe_key(self, ref: str, excerpt: str, page: int | None) -> tuple:
        return (ref, excerpt[:120], page)

    def register(
        self,
        ref: str,
        *,
        course_id: int | None = None,
        label: str | None = None,
        excerpt: str = "",
        page: int | None = None,
        line: int | None = None,
    ) -> dict | None:
        cid = course_id if course_id is not None else self.default_course_id
        key = self._dedupe_key(ref, excerpt, page)
        if key in self._seen:
            for s in self.sources:
                if self._dedupe_key(s["ref"], s.get("excerpt", ""), s.get("page")) == key:
                    return s
            return None
        self._seen.add(key)

        file_id, node_id, kind = _resolve_file(self.db, cid, ref)
        lbl = label or _label_for_ref(ref, self.db)
        view_file_id = file_id
        if ref.endswith(".md") and file_id:
            src_id, src_node = _source_file(self.db, cid, ref)
            if src_id:
                view_file_id = src_id
                node_id = src_node or node_id

        cite = {
            "id": self._next_id,
            "ref": ref,
            "label": lbl,
            "excerpt": excerpt[:240],
            "page": page,
            "line": line,
            "courseId": cid,
            "fileId": view_file_id,
            "nodeId": node_id,
            "kind": kind,
        }
        self._next_id += 1
        self.sources.append(cite)
        return cite

    def _page_for_path(self, ref: str, line: int | None, text: str | None = None) -> int | None:
        pg = page_from_chunk_text(text or "")
        if pg is not None:
            return pg
        if line is None or ref.startswith("overview/"):
            return None
        root = Path(self.cfg.data_root).resolve()
        full = (root / ref).resolve()
        if not full.is_file():
            sibling = full.with_suffix(".md")
            if sibling.is_file():
                full = sibling
            else:
                return None
        try:
            lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        if not any(PAGE_RE.search(ln) for ln in lines):
            return None  # unmarked file: unattributable, not page 1
        idx = build_page_index(lines)
        return page_at_line(idx, line)

    def register_from_tool(self, tool: str, result: dict, args: dict | None = None) -> list[dict]:
        if not isinstance(result, dict) or result.get("error"):
            return []
        args = args or {}
        out: list[dict] = []

        if tool == "search_corpus":
            for hit in result.get("hits") or []:
                ref = hit.get("ref")
                if not ref:
                    continue
                text = hit.get("text") or ""
                page = hit.get("page")
                if page is None:
                    page = page_before_offset(text, hit.get("match_at", -1))
                cite = self.register(
                    ref,
                    course_id=hit.get("course_id"),
                    excerpt=text,
                    page=page,
                )
                if cite:
                    out.append(cite)

        elif tool == "content_read_file":
            ref = result.get("path")
            if not ref:
                return out
            offset = int(result.get("offset") or 0)
            content = result.get("content") or ""
            chunk_lines = content.splitlines()
            page = result.get("currentPage")
            if page is None:
                page = self._page_for_path(ref, offset, content)
            # One id per page in the returned text, so a statement about page 18
            # can cite page 18 rather than the page the read happened to start on.
            segments = page_segments(content)
            if len(segments) > 1:
                for pg, seg in segments:
                    cite = self.register(
                        ref,
                        excerpt=seg,
                        page=pg,
                        line=offset if chunk_lines else None,
                    )
                    if cite:
                        out.append(cite)
            else:
                cite = self.register(
                    ref,
                    excerpt=content[:240],
                    page=page,
                    line=offset if chunk_lines else None,
                )
                if cite:
                    out.append(cite)
            # A picture read has no page markers to segment by: each rendered
            # page is its own source, so a statement about page 5 cites page 5
            # rather than the page the range happened to start on.
            for im in result.get("images") or []:
                if isinstance(im, dict) and im.get("page"):
                    cite = self.register(ref, excerpt="", page=int(im["page"]))
                    if cite and cite not in out:
                        out.append(cite)

        elif tool == "content_grep":
            for m in result.get("matches") or []:
                ref = m.get("path")
                if not ref:
                    continue
                snippet = m.get("snippet") or ""
                line = m.get("line")
                if line is None and ":" in snippet:
                    # rg format sometimes lands in snippet — best-effort skip
                    pass
                page = self._page_for_path(ref, line, snippet) if line is not None else page_from_chunk_text(snippet)
                cite = self.register(ref, excerpt=snippet, page=page, line=line)
                if cite:
                    out.append(cite)

        return out

    def annotate_result(self, tool: str, result: dict, new_cites: list[dict]) -> dict:
        """Attach cite_ids to tool JSON the model sees."""
        if not new_cites or not isinstance(result, dict) or result.get("error"):
            return result
        annotated = dict(result)
        annotated["sources"] = [
            {"cite_id": c["id"], "ref": c["ref"], "label": c["label"],
             **({"page": c["page"]} if c.get("page") else {})}
            for c in new_cites
        ]
        # Put the id ON the page marker. The model reads "<!-- page 18 [cite:9] -->"
        # exactly where page 18 begins, so citing the passage it is quoting is a
        # copy of what it can see instead of a mapping it has to reconstruct from a
        # list — which is how nine different pages ended up cited as page 1.
        if tool in ("content_read_file", "extract_file"):
            content = annotated.get("content")
            by_page = {c["page"]: c["id"] for c in new_cites if c.get("page")}
            if isinstance(content, str) and by_page:
                for pg, cid in by_page.items():
                    content = content.replace(
                        f"<!-- page {pg} -->", f"<!-- page {pg} [cite:{cid}] -->")
                annotated["content"] = content
        return annotated


def resolve_ref(db: DB, course_id: int, ref: str) -> dict | None:
    """Map a harness ref to UI navigation targets."""
    file_id, node_id, kind = _resolve_file(db, course_id, ref)
    if kind == "overview" and node_id:
        return {"kind": "overview", "courseId": course_id, "nodeId": node_id}
    if file_id:
        view_file_id = file_id
        if ref.endswith(".md"):
            src_id, src_node = _source_file(db, course_id, ref)
            if src_id:
                view_file_id = src_id
                node_id = src_node or node_id
        return {
            "kind": "file",
            "courseId": course_id,
            "fileId": view_file_id,
            "nodeId": node_id,
            "ref": ref,
            "isPdf": bool(view_file_id != file_id or ref.lower().endswith(".pdf")),
        }
    if kind == "announcement":
        return {"kind": "announcement", "courseId": course_id, "ref": ref}
    return None
