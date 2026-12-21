"""Links must survive HTML → text: the plain-text copy drops href targets."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from sync.htmltext import anchors_to_text


def test_anchor_becomes_label_and_url():
    assert anchors_to_text('<p>It is available <a href="https://x.ca/s.pdf">here</a>.</p>') \
        == '<p>It is available here (https://x.ca/s.pdf).</p>'


def test_label_already_the_url_is_not_repeated():
    assert anchors_to_text('<a href="https://x.ca">https://x.ca</a>') == "https://x.ca"


def test_mailto_matching_label_is_not_repeated_but_other_label_shows_address():
    assert anchors_to_text('<a href="mailto:a@uwo.ca">a@uwo.ca</a>') == "a@uwo.ca"
    assert anchors_to_text('<a href="mailto:a@uwo.ca">write to me</a>') == "write to me (a@uwo.ca)"


def test_escaped_href_is_unescaped_and_empty_target_keeps_label():
    assert "(https://x.ca/?a=1&b=2)" in anchors_to_text(
        '<a href="https://x.ca/?a=1&amp;b=2">link</a>')
    assert anchors_to_text('<a href="">label</a>') == "label"


def test_miner_and_search_and_tools_strip_html_keep_the_url():
    from agent.tools import _strip_html as agent_strip
    from sync.mine import _strip_html as mine_strip
    from sync.search import _strip_html as search_strip

    html = '<p>See <a href="https://x.ca/s.pdf">the schedule</a>.</p>'
    for strip in (mine_strip, search_strip, agent_strip):
        text = strip(html)
        assert "https://x.ca/s.pdf" in text, strip
        assert "the schedule" in text


def test_agent_announcements_prefer_body_html():
    from agent.tools import harness_get_announcements

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE courses (id INTEGER PRIMARY KEY, code TEXT);
        CREATE TABLE announcements (id INTEGER PRIMARY KEY, course_id INTEGER,
            title TEXT, body TEXT, body_html TEXT, posted_at TEXT, author TEXT);
        INSERT INTO courses VALUES (7,'SE 3310A');
        """)
    conn.execute(
        "INSERT INTO announcements VALUES (521,7,'Final Project Demo',?,?,?,?)",
        ("The schedule is available here.",
         '<p>The schedule is <a href="https://x.ca/demo.pdf">available here</a>.</p>',
         "2026-11-25T20:06:00.000Z", "Katarina"))
    out = harness_get_announcements(SimpleNamespace(conn=conn), None, {})
    body = out["announcements"][0]["body"]
    assert "https://x.ca/demo.pdf" in body
    assert "body_html" not in out["announcements"][0]
