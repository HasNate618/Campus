"""Grades API + sync wiring.

The arithmetic has its own tests (`test_grades.py`, transcribed from real LMS
payloads). These cover the parts around it: the two routes, the assignment
grade join through `GradeItemId`, and that a sync re-run is idempotent.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def _client():
    from fastapi.testclient import TestClient

    from api.main import app

    return TestClient(app)


def _seed_grades(conn: sqlite3.Connection) -> tuple[int, int]:
    """Insert a course with one category, one nested item and one assignment.

    Shape copied from ECE 4436A: the category row carries the course-level
    contribution (28.5/30), the item inside it must NOT be summed again, and the
    dropbox folder links to its grade item so the assignment can show a score.
    """
    conn.execute(
        "INSERT INTO courses (code, name, term) VALUES ('GRD 101', 'Grades test', '2026F')")
    course_id = conn.execute(
        "SELECT id FROM courses WHERE code='GRD 101'").fetchone()[0]
    conn.execute(
        """INSERT INTO grade_items (course_id, brightspace_grade_object_id, name,
               grade_type, weight, max_points, parent_category_id)
           VALUES (?, 379346, 'Assignments', 'category', NULL, NULL, NULL)""",
        (course_id,))
    conn.execute(
        """INSERT INTO grade_items (course_id, brightspace_grade_object_id, name,
               grade_type, weight, max_points, parent_category_id)
           VALUES (?, 379343, 'Assignment 01', 'numeric', 33.33, 100.0, 379346)""",
        (course_id,))
    conn.execute(
        """INSERT INTO grade_items (course_id, brightspace_grade_object_id, name,
               grade_type, weight, max_points, parent_category_id)
           VALUES (?, 379349, 'Midterm Exam', 'numeric', 30.0, 100.0, 0)""",
        (course_id,))
    for gid, num, den, wn, wd, disp in (
            (379346, 95.0, 100.0, 28.5, 30.0, "95 %"),
            (379343, 95.0, 100.0, 95.0, 100.0, "95 %"),
            (379349, 88.0, 100.0, 26.4, 30.0, "88 %")):
        item_id = conn.execute(
            "SELECT id FROM grade_items WHERE course_id=? AND brightspace_grade_object_id=?",
            (course_id, gid)).fetchone()[0]
        conn.execute(
            """INSERT INTO grade_values (grade_item_id, points_numerator,
                   points_denominator, weighted_numerator, weighted_denominator,
                   displayed_grade)
               VALUES (?,?,?,?,?,?)""",
            (item_id, num, den, wn, wd, disp))
    conn.execute(
        """INSERT INTO assignments (course_id, title, source,
               brightspace_folder_id, brightspace_grade_item_id, points)
           VALUES (?, 'Assignment 01', 'brightspace', 127171, 379343, 100.0)""",
        (course_id,))
    assignment_id = conn.execute(
        "SELECT id FROM assignments WHERE course_id=?", (course_id,)).fetchone()[0]
    conn.commit()
    return course_id, assignment_id


@pytest.fixture()
def graded(db):
    course_id, assignment_id = _seed_grades(db)
    return db, course_id, assignment_id


def test_overview_returns_standing_without_a_cross_course_average(graded):
    db, course_id, _ = graded
    r = _client().get("/api/grades")
    assert r.status_code == 200
    body = r.json()
    course = next(c for c in body["courses"] if c["course_id"] == course_id)
    # (28.5 + 26.4) / (30 + 30) — the nested item is not counted twice
    assert course["pct"] == pytest.approx(91.5, abs=0.01)
    assert course["final"] is None
    # Deliberately absent: averaging percentages across courses with different
    # weight structures is meaningless.
    assert "average" not in body and "overall" not in body


def test_overview_lists_every_active_course_like_the_sidebar(db):
    """The rail mirrors the sidebar's course list.

    It used to drop courses with no gradebook, so a course you could open from
    the sidebar was simply missing here — a selector that disagrees with the
    navigation is its own small lie.
    """
    db.execute("INSERT INTO courses (code, name, term) VALUES ('NGB 101','No gradebook','2026F')")
    db.commit()
    body = _client().get("/api/grades").json()
    codes = [c["code"] for c in body["courses"]]
    assert "NGB 101" in codes
    empty = next(c for c in body["courses"] if c["code"] == "NGB 101")
    assert empty["rows"] == [] and empty["pct"] is None
    # same order as /api/courses: term DESC, code
    listed = [c["code"] for c in _client().get("/api/courses").json()]
    assert codes == [c for c in listed if c in codes]


def test_overview_marks_ungraded_course_without_inventing_a_number(db):
    _seed_grades(db)
    db.execute("DELETE FROM grade_values")
    db.commit()
    r = _client().get("/api/grades")
    course = r.json()["courses"][0]
    assert course["pct"] is None
    assert course["coverage_note"] == "no graded work yet"


def test_per_course_route_and_404(graded):
    _, course_id, _ = graded
    r = _client().get(f"/api/grades/{course_id}")
    assert r.status_code == 200
    assert r.json()["code"] == "GRD 101"
    assert _client().get("/api/grades/999999").status_code == 404


def test_assignment_detail_carries_the_grade_through_grade_item_id(graded):
    db, course_id, assignment_id = graded
    r = _client().get(f"/api/courses/{course_id}/assignments/{assignment_id}")
    assert r.status_code == 200
    grade = r.json()["grade"]
    assert grade["earned"] == 95.0
    assert grade["out_of"] == 100.0
    assert grade["pct"] == pytest.approx(95.0)


def test_assignment_without_a_grade_item_link_claims_no_grade(graded):
    db, course_id, assignment_id = graded
    db.execute("UPDATE assignments SET brightspace_grade_item_id=NULL WHERE id=?",
               (assignment_id,))
    db.commit()
    r = _client().get(f"/api/courses/{course_id}/assignments/{assignment_id}")
    assert r.json()["grade"] is None


def test_agent_tool_answers_from_the_same_numbers(graded):
    from agent.tools import execute_tool
    from sync.config import Config
    from sync.db import DB

    db_path = graded[0].execute("PRAGMA database_list").fetchone()[2]
    sync_db = DB(Path(db_path))
    cfg = Config()
    out = execute_tool("harness_get_grades", {"course": "GRD 101"}, sync_db, cfg)
    sync_db.close()
    assert out["pct"] == pytest.approx(91.5, abs=0.01)
    assert out["estimated"] is True
    assert out["link"] == f"/grades?course={out['course_id']}"
    names = [i["name"] for i in out["items"]]
    assert "Assignment 01" in names and "Midterms" not in names


def test_agent_tool_lists_every_active_course_when_no_course_given(graded):
    from agent.tools import execute_tool
    from sync.config import Config
    from sync.db import DB

    db_path = graded[0].execute("PRAGMA database_list").fetchone()[2]
    sync_db = DB(Path(db_path))
    out = execute_tool("harness_get_grades", {}, sync_db, Config())
    sync_db.close()
    assert out["count"] >= 1
    assert any(c["code"] == "GRD 101" for c in out["courses"])


# ── sync-side wiring ─────────────────────────────────────────────────────
def _fresh_db(tmp_path: Path):
    from sync.db import DB

    path = tmp_path / "harness.db"
    conn = sqlite3.connect(path)
    conn.executescript((Path(__file__).resolve().parent.parent / "schema.sql").read_text())
    conn.execute("INSERT INTO courses (code, name, term) VALUES ('GRD 101','t','2026F')")
    conn.commit()
    conn.close()
    return DB(path)


def test_grade_upserts_are_idempotent(tmp_path: Path):
    db = _fresh_db(tmp_path)
    course_id = db.conn.execute("SELECT id FROM courses").fetchone()["id"]
    item = {"brightspace_grade_object_id": 379343, "name": "Assignment 01",
            "grade_type": "numeric", "weight": 33.33, "max_points": 100.0,
            "parent_category_id": 379346, "is_bonus": False,
            "exclude_from_final": False, "is_hidden": False}
    value = {"points_numerator": 95.0, "points_denominator": 100.0,
             "weighted_numerator": 95.0, "weighted_denominator": 100.0,
             "displayed_grade": "95 %", "comments": None,
             "last_modified": "2026-11-30T00:41:08.650Z"}

    item_id = db.upsert_grade_item(course_id, item)
    assert db.upsert_grade_value(item_id, value) is True      # new
    assert db.upsert_grade_value(item_id, value) is False     # unchanged
    assert db.upsert_grade_item(course_id, item) == item_id    # same row

    assert db.conn.execute("SELECT COUNT(*) n FROM grade_items").fetchone()["n"] == 1
    assert db.conn.execute("SELECT COUNT(*) n FROM grade_values").fetchone()["n"] == 1
    db.close()


def test_changed_score_reports_itself(tmp_path: Path):
    db = _fresh_db(tmp_path)
    course_id = db.conn.execute("SELECT id FROM courses").fetchone()["id"]
    item_id = db.upsert_grade_item(course_id, {
        "brightspace_grade_object_id": 1, "name": "Lab 1", "grade_type": "numeric",
        "weight": 10.0, "max_points": 100.0, "parent_category_id": None,
        "is_bonus": False, "exclude_from_final": False, "is_hidden": False})
    db.upsert_grade_value(item_id, {"points_numerator": 80.0,
                                    "points_denominator": 100.0,
                                    "displayed_grade": "80 %"})
    assert db.upsert_grade_value(item_id, {"points_numerator": 85.0,
                                          "points_denominator": 100.0,
                                          "displayed_grade": "85 %"}) is True
    db.close()


def test_drop_missing_grade_items_removes_vanished_rows(tmp_path: Path):
    db = _fresh_db(tmp_path)
    course_id = db.conn.execute("SELECT id FROM courses").fetchone()["id"]
    for gid in (1, 2):
        db.upsert_grade_item(course_id, {
            "brightspace_grade_object_id": gid, "name": f"Item {gid}",
            "grade_type": "numeric", "weight": 10.0, "max_points": 10.0,
            "parent_category_id": None, "is_bonus": False,
            "exclude_from_final": False, "is_hidden": False})
    assert db.drop_missing_grade_items(course_id, {1}) == 1
    assert db.conn.execute(
        "SELECT COUNT(*) n FROM grade_items").fetchone()["n"] == 1
    db.close()


def test_migration_adds_the_column_and_tables_to_an_old_db(tmp_path: Path):
    """A deployment DB created before grades existed must gain them, because
    CREATE TABLE IF NOT EXISTS never alters a table that is already there."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript((Path(__file__).resolve().parent.parent / "schema.sql").read_text())
    # simulate the pre-grades schema
    conn.execute("DROP TABLE grade_values")
    conn.execute("DROP TABLE grade_items")
    conn.execute("ALTER TABLE assignments DROP COLUMN brightspace_grade_item_id")
    conn.commit()
    conn.close()

    from sync.db import DB

    db = DB(path)
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(assignments)")}
    assert "brightspace_grade_item_id" in cols
    tables = {r[0] for r in db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"grade_items", "grade_values"} <= tables
    db.close()
