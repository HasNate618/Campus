"""Freshness gating for embedded HTML links and module-description media."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
T1 = "2026-09-02T14:15:00.000Z"
T2 = "2026-11-21T22:41:36.633Z"


class FakeResp:
    def __init__(self, status=200, headers=None, content=b""):
        self.status_code = status
        self.headers = headers or {}
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHTTP:
    """Stand-in for httpx.head / httpx.get on enforced URLs."""

    def __init__(self, heads=None, gets=None):
        self.heads = heads or {}
        self.gets = gets or {}
        self.head_calls: list[str] = []
        self.get_calls: list[str] = []

    def head(self, url, **kw):
        self.head_calls.append(url)
        if url in self.heads:
            return self.heads[url]
        return FakeResp(404)

    def get(self, url, **kw):
        self.get_calls.append(url)
        if url in self.gets:
            return self.gets[url]
        raise AssertionError(f"GET not expected: {url}")


@pytest.fixture()
def cfg(tmp_path: Path, db_path: Path):
    from sync.config import Config
    return Config(data_root=tmp_path, db_path=db_path,
                  base_url="https://lms.example")


@pytest.fixture()
def sdb(db_path: Path):
    from sync.db import DB
    d = DB(db_path)
    yield d
    d.close()


@pytest.fixture()
def course(sdb):
    return sdb.get_course_by_code("CS 1100A")


@pytest.fixture()
def engine(cfg, sdb):
    from sync.sync import SyncEngine

    class NoNetClient:
        def le(self, ou, path):
            return path

        def get(self, path):
            return []

    return SyncEngine(cfg, sdb, client=NoNetClient())  # type: ignore[arg-type]


def _cdir(cfg, course):
    d = cfg.data_root / course["term"] / course["code"].replace(" ", "")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _patch_http(monkeypatch, fake: FakeHTTP):
    import httpx
    monkeypatch.setattr(httpx, "head", fake.head)
    monkeypatch.setattr(httpx, "get", fake.get)


# ── embedded files ──────────────────────────────────────────────────────


ENFORCED_URL = "https://lms.example/content/enforced/555-ENR_1/Notes/a.pdf"
HTML_RAW = (
    '<html><body><a href="' + ENFORCED_URL + '">a.pdf</a></body></html>'
)


def _seed_page(sdb, course, cfg, html_text, pdf_bytes=b"%PDF-1.4\nold",
               name="a.pdf", etag='"E1"', last_mod="Mon, 01 Sep 2026 00:00:00 GMT"):
    cdir = _cdir(cfg, course)
    content = cdir / "content"
    (content / "Notes").mkdir(parents=True, exist_ok=True)
    html = content / "Slides.html"
    html.write_text(html_text, encoding="utf-8")
    node_id = sdb.upsert_content_node(course["id"], {
        "brightspace_id": 700, "node_type": "topic", "topic_type": "file",
        "title": "Slides", "lms_seen_at": "2026-12-19T00:00:00"})
    html_rel = str(html.relative_to(cfg.data_root))
    html_fid, _, _ = sdb.upsert_file(
        course["id"], html_rel, "other", "brightspace",
        hashlib.sha256(html.read_bytes()).hexdigest(),
        html.stat().st_size, node_id)
    sdb.mark_processed(html_fid)
    pdf = content / "Notes" / name
    pdf.write_bytes(pdf_bytes)
    pdf_rel = str(pdf.relative_to(cfg.data_root))
    fid, _, _ = sdb.upsert_file(course["id"], pdf_rel, "slide", "brightspace",
                                hashlib.sha256(pdf_bytes).hexdigest(),
                                len(pdf_bytes), node_id)
    sdb.record_lms_file(pdf_rel, None, len(pdf_bytes),
                        hashlib.sha256(pdf_bytes).hexdigest(),
                        etag=etag, last_modified=last_mod)
    sdb.mark_processed(fid)
    return html, html_rel, fid, pdf_rel


def test_embedded_unchanged_validators_skip_get(monkeypatch, cfg, sdb, course, engine):
    html, html_rel, fid, pdf_rel = _seed_page(sdb, course, cfg, HTML_RAW)
    body = b"%PDF-1.4\nold"
    fake = FakeHTTP(heads={ENFORCED_URL: FakeResp(200, {
        "etag": '"E1"', "last-modified": "Mon, 01 Sep 2026 00:00:00 GMT",
        "content-length": str(len(body)), "content-type": "application/pdf"})})
    _patch_http(monkeypatch, fake)

    engine.sync_embedded(course["id"], 555, _cdir(cfg, course))

    assert fake.head_calls == [ENFORCED_URL]
    assert fake.get_calls == [], "validators match: body must not be downloaded"
    # link was still rewritten to the local asset
    assert "/api/assets/" in html.read_text()
    # unchanged -> no change delta, processed untouched
    assert engine.stats["files_changed"] == 0
    assert sdb.conn.execute("SELECT processed FROM files WHERE id=?", (fid,)).fetchone()["processed"] == 1


def test_embedded_changed_etag_redownloads_and_marks_changed(monkeypatch, cfg, sdb, course, engine):
    html, html_rel, fid, pdf_rel = _seed_page(sdb, course, cfg, HTML_RAW)
    new_body = b"%PDF-1.4\nnew content here"
    old_len = len(b"%PDF-1.4\nold")
    fake = FakeHTTP(
        heads={ENFORCED_URL: FakeResp(200, {
            "etag": '"E2"', "content-length": str(len(new_body)),
            "content-type": "application/pdf"})},
        gets={ENFORCED_URL: FakeResp(200, {
            "etag": '"E2"', "content-type": "application/pdf"}, new_body)},
    )
    _patch_http(monkeypatch, fake)

    engine.sync_embedded(course["id"], 555, _cdir(cfg, course))

    assert fake.get_calls == [ENFORCED_URL]
    pdf = Path(cfg.data_root) / pdf_rel
    assert pdf.read_bytes() == new_body
    row = sdb.conn.execute("SELECT processed, size FROM files WHERE id=?", (fid,)).fetchone()
    assert row["processed"] == 0
    assert row["size"] == len(new_body) != old_len
    assert engine.stats["files_changed"] == 1
    assert [d["kind"] for d in engine.deltas] == ["file_changed"]
    st = sdb.lms_file_state_full(pdf_rel)
    assert st["etag"] == '"E2"' and st["size"] == len(new_body)


def test_html_rewrite_keeps_row_matching_disk(monkeypatch, cfg, sdb, course, engine):
    """After sync_embedded rewrites the HTML in place the files row must match
    the bytes on disk (size/sha), otherwise every later check sees a phantom
    change."""
    html, html_rel, fid, pdf_rel = _seed_page(sdb, course, cfg, HTML_RAW)
    body = b"%PDF-1.4\nold"
    fake = FakeHTTP(heads={ENFORCED_URL: FakeResp(200, {
        "etag": '"E1"', "content-length": str(len(body)),
        "content-type": "application/pdf"})})
    _patch_http(monkeypatch, fake)

    engine.sync_embedded(course["id"], 555, _cdir(cfg, course))

    disk = html.read_bytes()
    row = sdb.conn.execute(
        "SELECT sha256, size, processed FROM files WHERE path=?", (html_rel,)).fetchone()
    assert row["size"] == len(disk)
    assert row["sha256"] == hashlib.sha256(disk).hexdigest()
    assert row["processed"] == 1


def test_already_rewritten_page_does_not_mark_embedded_missing(monkeypatch, cfg, sdb, course, engine):
    """Second sync scans the rewritten page (no enforced links left): the
    reconciliation must not read that as 'the LMS no longer links this file'."""
    rewritten = '<html><body><a href="/api/assets/2026F/CS1100A/content/Notes/a.pdf">a.pdf</a></body></html>'
    html, html_rel, fid, pdf_rel = _seed_page(sdb, course, cfg, rewritten)
    fake = FakeHTTP()
    _patch_http(monkeypatch, fake)

    engine.sync_embedded(course["id"], 555, _cdir(cfg, course))

    assert fake.head_calls == [] and fake.get_calls == []
    assert sdb.conn.execute(
        "SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()["missing_since"] is None


def test_refreshed_page_marks_dropped_embedded_file_missing(monkeypatch, cfg, sdb, course, engine):
    html, html_rel, old_fid, old_rel = _seed_page(
        sdb, course, cfg, HTML_RAW, name="old.pdf")
    # the fresh page links a different file instead
    new_url = "https://lms.example/content/enforced/555-ENR_1/Notes/new.pdf"
    html.write_text(f'<html><body><a href="{new_url}">new.pdf</a></body></html>',
                    encoding="utf-8")
    new_body = b"%PDF-1.4\nnew"
    fake = FakeHTTP(
        heads={new_url: FakeResp(200, {"etag": '"N1"', "content-length": str(len(new_body)),
                                       "content-type": "application/pdf"})},
        gets={new_url: FakeResp(200, {"etag": '"N1"', "content-type": "application/pdf"}, new_body)},
    )
    _patch_http(monkeypatch, fake)

    engine.sync_embedded(course["id"], 555, _cdir(cfg, course))

    old_row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE id=?", (old_fid,)).fetchone()
    assert old_row["missing_since"] is not None, "dropped link must be flagged"
    # file still exists on disk (never deleted)
    assert (Path(cfg.data_root) / old_rel).exists()
    new_row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE path LIKE '%new.pdf'").fetchone()
    assert new_row["missing_since"] is None


# ── module media ────────────────────────────────────────────────────────

MOD_URL = "https://lms.example/content/enforced/555-ENR_1/Units/u.pdf"
MOD_DESC = f'<p><a href="{MOD_URL}">unit</a></p>'


def _seed_module(sdb, course, cfg, lms_modified=T1, media_modified=T1,
                 desc=MOD_DESC, body=b"%PDF-1.4\nunit one"):
    cdir = _cdir(cfg, course)
    units = cdir / "content" / "Units"
    units.mkdir(parents=True, exist_ok=True)
    mod_id = sdb.upsert_content_node(course["id"], {
        "brightspace_id": 800, "node_type": "module", "title": "Week 1",
        "description": desc, "lms_seen_at": "2026-12-19T00:00:00",
        "lms_modified_at": lms_modified})
    if media_modified is not None:
        sdb.mark_content_node_media_synced(mod_id, media_modified)
    pdf = units / "u.pdf"
    pdf.write_bytes(body)
    rel = f"{course['term']}/{course['code'].replace(' ', '')}/content/Units/u.pdf"
    fid, _, _ = sdb.upsert_file(course["id"], rel, "slide", "brightspace",
                                hashlib.sha256(body).hexdigest(), len(body))
    sdb.record_lms_file(rel, None, len(body), hashlib.sha256(body).hexdigest(),
                        etag='"U1"', last_modified="Mon, 01 Sep 2026 00:00:00 GMT")
    return mod_id, fid, rel, pdf


def test_module_media_unchanged_module_skips_network(monkeypatch, cfg, sdb, course, engine):
    _seed_module(sdb, course, cfg)
    fake = FakeHTTP()
    _patch_http(monkeypatch, fake)

    engine.sync_module_media(course["id"], 555, _cdir(cfg, course))

    assert fake.head_calls == [], "unchanged module timestamp must skip re-check"
    assert fake.get_calls == []
    # description rewritten to the local asset
    desc = sdb.conn.execute(
        "SELECT description FROM content_nodes WHERE brightspace_id=800").fetchone()["description"]
    assert "/api/assets/" in desc


def test_module_media_changed_module_head_gates_get(monkeypatch, cfg, sdb, course, engine):
    mod_id, fid, rel, pdf = _seed_module(sdb, course, cfg, lms_modified=T2,
                                         media_modified=T1, desc=MOD_DESC)
    new_body = b"%PDF-1.4\nunit one revised"
    fake = FakeHTTP(
        heads={MOD_URL: FakeResp(200, {"etag": '"U2"',
                                       "content-length": str(len(new_body)),
                                       "content-type": "application/pdf"})},
        gets={MOD_URL: FakeResp(200, {"etag": '"U2"',
                                      "content-type": "application/pdf"}, new_body)},
    )
    _patch_http(monkeypatch, fake)

    engine.sync_module_media(course["id"], 555, _cdir(cfg, course))

    assert fake.head_calls == [MOD_URL]
    assert fake.get_calls == [MOD_URL]
    assert pdf.read_bytes() == new_body
    assert engine.stats["files_changed"] == 1
    row = sdb.conn.execute("SELECT processed, size FROM files WHERE id=?", (fid,)).fetchone()
    assert row["processed"] == 0 and row["size"] == len(new_body)
    stamped = sdb.conn.execute(
        "SELECT media_lms_modified_at FROM content_nodes WHERE id=?", (mod_id,)).fetchone()
    assert stamped["media_lms_modified_at"] == T2


def test_module_media_changed_module_but_same_etag_skips_get(monkeypatch, cfg, sdb, course, engine):
    mod_id, fid, rel, pdf = _seed_module(sdb, course, cfg, lms_modified=T2, media_modified=T1)
    body = pdf.read_bytes()
    fake = FakeHTTP(heads={MOD_URL: FakeResp(200, {
        "etag": '"U1"', "last-modified": "Mon, 01 Sep 2026 00:00:00 GMT",
        "content-length": str(len(body)), "content-type": "application/pdf"})})
    _patch_http(monkeypatch, fake)

    engine.sync_module_media(course["id"], 555, _cdir(cfg, course))

    assert fake.head_calls == [MOD_URL]
    assert fake.get_calls == []
    assert engine.stats["files_changed"] == 0


def test_module_media_dropped_link_marked_missing(monkeypatch, cfg, sdb, course, engine):
    mod_id, fid, rel, pdf = _seed_module(sdb, course, cfg, lms_modified=T1, media_modified=T1)
    # first pass materializes the synthetic topic + link
    fake = FakeHTTP(heads={MOD_URL: FakeResp(200, {
        "etag": '"U1"', "content-length": str(pdf.stat().st_size),
        "content-type": "application/pdf"})})
    _patch_http(monkeypatch, fake)
    engine.sync_module_media(course["id"], 555, _cdir(cfg, course))
    assert sdb.conn.execute(
        "SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()["missing_since"] is None

    # instructor edits the module: link gone, timestamp bumped
    sdb.conn.execute(
        "UPDATE content_nodes SET description=?, lms_modified_at=? WHERE id=?",
        ("<p>no files here</p>", T2, mod_id))
    sdb.conn.commit()
    engine.sync_module_media(course["id"], 555, _cdir(cfg, course))

    row = sdb.conn.execute(
        "SELECT missing_since FROM files WHERE id=?", (fid,)).fetchone()
    assert row["missing_since"] is not None
    assert pdf.exists()


# ── .doc re-extraction ──────────────────────────────────────────────────


def test_extract_doc_overwrites_existing_md(monkeypatch, cfg, sdb, course, engine):
    d = _cdir(cfg, course) / "content"
    d.mkdir(parents=True, exist_ok=True)
    doc = d / "notes.doc"
    doc.write_bytes(b"legacy doc bytes")
    md = doc.with_suffix(".md")
    md.write_text("OLD TEXT", encoding="utf-8")
    monkeypatch.setattr("sync.sync.extract_to_text", lambda *a, **k: "NEW TEXT")
    assert engine._extract_doc(doc) is True
    assert md.read_text(encoding="utf-8") == "NEW TEXT"
