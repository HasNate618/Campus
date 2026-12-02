"""Grades: the standing math, against the real payload shapes.

Every fixture below is a transcription of what Western's Brightspace actually
returned on 2026-12-02 (names kept, ids kept). The numbers are the point: the
ECE 4436A case is the one that separates a correct implementation from a
plausible one, because summing every valued row gives 93.69% and D2L's own
final grade is 91.5%.
"""
from __future__ import annotations

import pytest

from sync.grades import compute_standing, grade_type_name


def item(gid, name, grade_type="numeric", weight=None, max_points=None,
         parent=None, is_bonus=False, excluded=False, hidden=False):
    return {
        "brightspace_grade_object_id": gid,
        "name": name,
        "grade_type": grade_type,
        "weight": weight,
        "max_points": max_points,
        "parent_category_id": parent,
        "is_bonus": is_bonus,
        "exclude_from_final": excluded,
        "is_hidden": hidden,
    }


def value(gid, num=None, den=None, wnum=None, wden=None, displayed=None):
    return {
        "brightspace_grade_object_id": gid,
        "points_numerator": num,
        "points_denominator": den,
        "weighted_numerator": wnum,
        "weighted_denominator": wden,
        "displayed_grade": displayed,
        "last_modified": "2026-11-30T00:41:08.650Z",
    }


# ── ECE 4436A: category nesting + a released final grade ─────────────────
ECE_ITEMS = [
    item(379343, "Assignment 01", weight=33.333333333, max_points=100, parent=379346),
    item(379346, "Assignments", grade_type="category"),
    item(379349, "Midterm Exam", weight=30.0, max_points=100, parent=0),
    item(381242, "Lecture slides sign-in", grade_type="text", weight=10.0, parent=0),
]
ECE_VALUES = [
    value(379343, 95.0, 100.0, 95.0, 100.0, "95 %"),
    value(379346, 95.0, 100.0, 28.5, 30.0, "95 %"),
    value(379349, 88.0, 100.0, 26.4, 30.0, "88 %"),
    value(343998, 54.9, 60.0, 54.9, 60.0, "91.5 %"),
]
ECE_FINAL_ITEM = item(343998, "Final Calculated Grade", grade_type="finalgrade")


def test_ece_matches_d2ls_own_final_grade_exactly():
    """The load-bearing test: 91.5, not 93.69."""
    out = compute_standing(ECE_ITEMS + [ECE_FINAL_ITEM], ECE_VALUES)
    assert out["method"] == "weighted"
    assert out["pct"] == pytest.approx(91.5, abs=1e-9)
    assert out["final"]["displayed_grade"] == "91.5 %"


def test_nested_item_is_not_double_counted():
    out = compute_standing(ECE_ITEMS + [ECE_FINAL_ITEM], ECE_VALUES)
    rows = {r["brightspace_grade_object_id"]: r for r in out["rows"]}
    # The item inside the category is shown, and labelled, but not summed.
    assert rows[379343]["is_nested"] is True
    assert rows[379343]["counted"] is False
    assert rows[379343]["reason"] == "collection total"
    assert rows[379343]["category"] == "Assignments"
    # The category row carries the course-level contribution instead.
    assert rows[379346]["counted"] is True
    assert rows[379346]["is_category"] is True
    # Naive sum over all valued rows is the wrong answer; prove we are not it.
    naive = (95.0 + 28.5 + 26.4) / (100.0 + 30.0 + 30.0) * 100
    assert out["pct"] != pytest.approx(naive)


def test_final_grade_is_never_summed_into_itself():
    out = compute_standing(ECE_ITEMS + [ECE_FINAL_ITEM], ECE_VALUES)
    rows = {r["brightspace_grade_object_id"]: r for r in out["rows"]}
    assert rows[343998]["counted"] is False
    assert rows[343998]["reason"] == "final grade"


def test_text_grade_is_listed_not_summed():
    out = compute_standing(ECE_ITEMS + [ECE_FINAL_ITEM], ECE_VALUES)
    rows = {r["brightspace_grade_object_id"]: r for r in out["rows"]}
    # 'Lecture slides sign-in' has no value at all.
    assert rows[381242]["counted"] is False
    assert rows[381242]["reason"] == "not graded"


def test_rows_group_under_their_category_and_final_grade_sorts_last():
    """The list is read top-down by a student.

    It used to sort by grade-object id, which put the 343998 final grade above
    379343 Assignment 01 — the number they had already seen in the header, first.
    It then kept raw catalogue order, which stranded the child of a category
    below unrelated rows because D2L returns valued items before unvalued ones.
    """
    out = compute_standing(ECE_ITEMS + [ECE_FINAL_ITEM], ECE_VALUES)
    names = [r["name"] for r in out["rows"]]
    assert names == ["Assignments", "Assignment 01", "Midterm Exam",
                     "Lecture slides sign-in", "Final Calculated Grade"]


def test_ungraded_child_still_sits_directly_under_its_category():
    items = [
        item(1, "Category", grade_type="category"),
        item(2, "Graded", parent=1, weight=50.0),
        item(3, "Ungraded", parent=1, weight=50.0),
        item(4, "Standalone", weight=10.0),
    ]
    values = [value(1, 90.0, 100.0, 45.0, 50.0),
              value(2, 90.0, 100.0, 45.0, 50.0),
              value(4, 80.0, 100.0, 8.0, 10.0)]
    out = compute_standing(items, values)
    assert [r["name"] for r in out["rows"]] == [
        "Category", "Graded", "Ungraded", "Standalone"]


def test_scores_are_clipped_to_two_decimals():
    """D2L divides when a category is split evenly: 98.3333333333 / 100.

    The tail is arithmetic noise, not precision. Two decimals keep 88.67 and
    4.75 exact, and the weights the standing is computed from are untouched —
    rounding those would move the percentage.
    """
    items = [item(1, "Assignment", grade_type="category", weight=25.0),
             item(2, "Assignment 1", parent=1, weight=20.0)]
    values = [value(1, 98.3333333333, 100.0, 24.583333333333, 25.0),
              value(2, 98.3333333333, 100.0, 98.3333333333, 100.0)]
    out = compute_standing(items, values)
    category = next(r for r in out["rows"] if r["name"] == "Assignment")
    assert category["points_numerator"] == 98.33
    assert category["points_denominator"] == 100.0
    # the arithmetic is done on the LMS numbers, so the standing is unchanged
    assert out["pct"] == pytest.approx(98.3333333333, abs=0.0001)


# ── SE 3309A: flat weights, no categories, no final grade ────────────────
SE3309_ITEMS = [
    item(379176, "Assignment 1", weight=5.0, max_points=20),
    item(381576, "Assignment 2", weight=10.0, max_points=40),
    item(398857, "Assignment 3", weight=10.0, max_points=30),
    item(399756, "Midterm", weight=20.0, max_points=44),
    item(402272, "Assignment 4", weight=10.0, max_points=30),
]
SE3309_VALUES = [
    value(379176, 19.0, 20.0, 4.75, 5.0, "95 %"),
    value(381576, 37.0, 40.0, 9.25, 10.0, "92.5 %"),
    value(398857, 29.5, 30.0, 9.833333333, 10.0, "98.33 %"),
    value(399756, 39.0, 44.0, 17.72727272, 20.0, "88.64 %"),
]


def test_flat_course_standing_and_coverage():
    out = compute_standing(SE3309_ITEMS, SE3309_VALUES)
    assert out["pct"] == pytest.approx(92.36, abs=0.01)
    assert out["method"] == "weighted"
    # 45 of 55 gradebook weight graded; the missing 45 of 100 is the final exam,
    # which is not a grade item yet.
    assert out["graded_weight"] == pytest.approx(45.0)
    assert out["total_weight"] == pytest.approx(55.0)
    assert out["coverage_note"] == (
        "gradebook accounts for 55 of 100; the rest is not an LMS grade item")
    assert out["final"] is None


def test_ungraded_item_is_visible_with_no_percentage():
    out = compute_standing(SE3309_ITEMS, SE3309_VALUES)
    rows = {r["brightspace_grade_object_id"]: r for r in out["rows"]}
    assert rows[402272]["reason"] == "not graded"
    assert rows[402272]["pct"] is None
    assert rows[402272]["points_denominator"] is None


# ── SE 3352A: Weighted* null, fall back to weight x percent ──────────────
SE3352_ITEMS = [
    item(377150, "Lab1 : Purpose Driven Project definition", weight=10.0),
    item(379449, "Lab 2: Requirements Elicitation", weight=10.0),
    item(380780, "Lab3: Requirements Analysis", weight=10.0),
    item(392509, "Lab5: Prototyping", weight=10.0),
    item(396804, "Lab4: Atlassian site", weight=10.0),
    item(400000, "Midterm Exam", weight=10.0),
    item(400001, "Lab6: Not yet graded", weight=10.0),
]
SE3352_VALUES = [
    value(377150, 10.0, 10.0, displayed="100 %"),
    value(379449, 60.0, 60.0, displayed="100 %"),
    value(380780, 60.0, 70.0, displayed="85.7 %"),
    value(392509, 50.0, 55.0, displayed="90.9 %"),
    value(396804, 11.0, 15.0, displayed="73.3 %"),
    value(400000, 72.5, 75.0, displayed="96.7 %"),
]


def test_null_weighted_columns_fall_back_to_weight_times_percent():
    out = compute_standing(SE3352_ITEMS, SE3352_VALUES)
    assert out["method"] == "weighted_fallback"
    assert out["pct"] == pytest.approx(91.10, abs=0.01)


def test_weights_above_100_do_not_claim_to_be_a_percentage():
    """SE 3351A: eighteen items at weight 10. 'Of 100' would be a lie."""
    items = [item(1000 + i, f"Tutorial {i}", weight=10.0) for i in range(18)]
    values = [value(1000 + i, 10.0, 10.0) for i in range(7)]
    out = compute_standing(items, values)
    assert out["pct"] == pytest.approx(100.0)
    assert "of 100" not in out["coverage_note"]
    assert out["coverage_note"].endswith("of the gradebook weight is in")


def test_partial_weighted_set_prefers_the_complete_fallback():
    """A course where only some rows carry Weighted* must not average two
    scales silently."""
    items = [
        item(1, "A", weight=50.0),
        item(2, "B", weight=50.0),
    ]
    values = [
        value(1, 90.0, 100.0, 45.0, 50.0, "90 %"),   # has Weighted*
        value(2, 80.0, 100.0, None, None, "80 %"),   # does not
    ]
    out = compute_standing(items, values)
    assert out["method"] == "weighted_fallback"
    assert out["pct"] == pytest.approx(85.0)


# ── edge cases ───────────────────────────────────────────────────────────
def test_bonus_and_excluded_items_are_shown_but_not_counted():
    items = [
        item(1, "Assignment", weight=100.0),
        item(2, "Bonus quiz", weight=5.0, is_bonus=True),
        item(3, "Practice set", weight=10.0, excluded=True),
    ]
    values = [
        value(1, 80.0, 100.0, 80.0, 100.0),
        value(2, 10.0, 10.0, 5.0, 5.0),
        value(3, 50.0, 100.0, 5.0, 10.0),
    ]
    out = compute_standing(items, values)
    assert out["pct"] == pytest.approx(80.0)
    rows = {r["brightspace_grade_object_id"]: r for r in out["rows"]}
    assert rows[2]["reason"] == "bonus"
    assert rows[3]["reason"] == "excluded from final grade"


def test_dangling_category_id_does_not_orphan_children():
    """If the category object is missing from the catalog, its child must be
    summed as top-level instead of vanishing."""
    items = [item(1, "Assignment 1", weight=100.0, parent=999)]
    values = [value(1, 80.0, 100.0, 80.0, 100.0)]
    out = compute_standing(items, values)
    assert out["pct"] == pytest.approx(80.0)
    assert out["rows"][0]["counted"] is True


def test_empty_course_has_no_number_and_says_so():
    out = compute_standing([], [])
    assert out["pct"] is None
    assert out["method"] is None
    assert out["coverage_note"] == "no graded work yet"


def test_junk_fields_degrade_the_row_not_the_course():
    items = [
        {"brightspace_grade_object_id": 1, "name": "A", "weight": "not a number",
         "grade_type": 1},
        item(2, "B", weight=100.0),
    ]
    values = [
        {"brightspace_grade_object_id": 1, "points_numerator": "nope",
         "points_denominator": 10},
        value(2, 70.0, 100.0, 70.0, 100.0),
    ]
    out = compute_standing(items, values)
    assert out["pct"] == pytest.approx(70.0)


@pytest.mark.parametrize("raw,expected", [
    (1, "numeric"), ("Numeric", "numeric"), ("numeric", "numeric"),
    (4, "text"), ("Text", "text"), (9, "category"), ("Category", "category"),
    (7, "finalgrade"), (None, "other"), ("weird", "other"), ("", "other"),
])
def test_grade_type_normalisation(raw, expected):
    """D2L sends ints in value blocks and strings in item metadata, for the
    same objects in the same course."""
    assert grade_type_name(raw) == expected
