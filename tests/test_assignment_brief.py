"""The assignment brief is downloadable as its own file.

Most assignments have no attached files at all (ECE 4436A's Assignment 03 and
its individual report have none — the instructions are the `description`), so
"download the assignment" cannot mean "serve an attachment". These pin the
rendering and the response headers the browser needs to save it.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

BRIEF = (
    '<div style="font-family:Lato"><p><strong>Peer and Self Evaluation</strong></p>'
    "<p>Write one page alone.</p>"
    '<table><caption>Contents</caption><tbody>'
    '<tr><th scope="row"><span>1</span></th><td><strong>Begin with</strong> your name.</td></tr>'
    '<tr><th scope="row"><span>2</span></th><td>Give one change.</td></tr>'
    "</tbody></table>"
    '<ul><li>first bullet</li><li>second bullet</li></ul></div>'
)


@pytest.fixture()
def course_db(tmp_path, monkeypatch):
    db = tmp_path / "harness.db"
    conn = sqlite3.connect(db)
    conn.executescript((REPO / "schema.sql").read_text())
    cid = conn.execute(
        "INSERT INTO courses (code,name,term) VALUES (?,?,?)",
        ("ECE 4436A", "Networking", "2026F")).lastrowid
    aid = conn.execute(
        "INSERT INTO assignments (course_id,title,description,due_at,status,"
        "points,weight,category,url,source) VALUES (?,?,?,?,?,?,?,?,?,'brightspace')",
        (cid, "Assignment 3: Individual Report", BRIEF, "2026-12-07T04:59:59.000Z",
         "open", 10.0, 10.0, "Assignments",
         "https://example.test/d2l/dropbox")).lastrowid
    conn.commit()
    conn.close()

    import api.config as _cfg
    import api.db as _db
    monkeypatch.setattr(_cfg, "DB_PATH", db)
    monkeypatch.setattr(_db, "DB_PATH", db)
    return str(db), cid, aid


def _client():
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app)


def test_brief_is_served_as_a_download(course_db):
    _, cid, aid = course_db
    r = _client().get(f"/api/courses/{cid}/assignments/{aid}/brief")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment;")
    assert "Individual Report.md" in disp


def test_brief_carries_the_facts_and_the_prose(course_db):
    _, cid, aid = course_db
    body = _client().get(f"/api/courses/{cid}/assignments/{aid}/brief").text
    assert body.startswith("# Assignment 3: Individual Report")
    assert "**Course:** ECE 4436A" in body
    assert "**Points:** 10.0" in body
    assert "Peer and Self Evaluation" in body
    assert "Write one page alone." in body
    # the numbered table keeps both columns, adjacent (a blank line between
    # rows would break it as a markdown table)
    assert "| 1 | **Begin with** your name. |" in body
    assert "| 2 | Give one change. |" in body
    assert "- first bullet" in body


def test_brief_links_the_submission_page(course_db):
    _, cid, aid = course_db
    body = _client().get(f"/api/courses/{cid}/assignments/{aid}/brief").text
    assert "<https://example.test/d2l/dropbox>" in body


def test_brief_404s_for_an_unknown_assignment(course_db):
    _, cid, _ = course_db
    assert _client().get(f"/api/courses/{cid}/assignments/9999/brief").status_code == 404


def test_html_to_markdown_keeps_emphasis_and_links():
    from api.brief import html_to_markdown

    out = html_to_markdown('<p><strong>Due</strong> <em>soon</em></p>'
                           '<p>see <a href="https://x.test/a">the page</a></p>')
    assert "**Due**" in out
    assert "*soon*" in out
    assert "[the page](https://x.test/a)" in out


def test_html_to_markdown_survives_empty_input():
    from api.brief import html_to_markdown

    assert html_to_markdown(None) == ""
    assert html_to_markdown("") == ""
