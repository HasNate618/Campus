"""Grades: turn the LMS gradebook into a standing.

Everything grade-arithmetic lives here and nowhere else. The API, the agent
tool and the digest all call `compute_standing`, so a number can only be wrong
in one place.

The one rule that matters, measured against the live deployment on 2026-12-02:

    D2L nests grade objects. An item inside a category reports its
    WITHIN-category share and an unscaled Weighted*; the category object itself
    carries the course-level contribution. Summing every valued row
    double-counts: ECE 4436A came out 93.69% where D2L's own final grade was
    91.5%. Summing top-level objects only reproduces it exactly,
    (28.5 + 26.4) / (30.0 + 30.0) = 54.9/60 = 91.5%.

Two other things the probe established and this module assumes:

- `Weighted*` is null in some courses even when scores exist (SE 3351A, SE
  3352A). The fallback is weight x percent over the same top-level set.
- `ReleasedDate` is null on every value row and on the only final grade object
  that existed. It is not a visibility signal; `points_numerator is not None`
  is.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

# D2L GRADEOBJ_T. The API sends numbers in value blocks and strings
# ("Numeric") in grade-item metadata, for the same objects in the same course,
# so both spellings have to resolve.
_TYPE_NAMES = {
    1: "numeric",
    2: "passfail",
    3: "selectbox",
    4: "text",
    5: "date",
    6: "time",
    7: "finalgrade",
    8: "formula",
    9: "category",
}

# Types with a number we may divide by. Everything else is displayed only.
_NUMERIC_TYPES = {"numeric", "formula", "passfail", "selectbox"}

# A gradebook whose weights sum to less than this is not the whole course:
# somewhere between "the final exam is not a grade item yet" and "the
# instructor only weighted half the work". Used for the coverage sentence.
WEIGHT_SUM_TOLERANCE = 2.0


def grade_type_name(raw: Any) -> str:
    """Normalise a D2L grade type given as int (value blocks) or str (items)."""
    if raw is None:
        return "other"
    if isinstance(raw, str):
        name = raw.strip().lower()
        return name if name in set(_TYPE_NAMES.values()) else "other"
    try:
        return _TYPE_NAMES.get(int(raw), "other")
    except (TypeError, ValueError):
        return "other"


def _points(raw: Any) -> float | None:
    """A score, clipped to the precision a human reads.

    D2L divides and hands back the remainder: "Assignment" in one course
    arrives as 98.3333333333 / 100 because five items share a 25% category.
    Two decimals keep 88.67 and 4.75 exact while dropping the repeating tail,
    which is an artefact of the division, not information about the grade.
    Applied at the row boundary only — the weights and weighted sums that the
    standing is computed from stay exactly as the LMS sent them.
    """
    n = _num(raw)
    return None if n is None else round(n, 2)


def _num(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def compute_standing(
    items: Iterable[Mapping[str, Any]],
    values: Iterable[Mapping[str, Any]],
) -> dict:
    """Standing for one course.

    `items` are grade_items rows (or dicts with the same keys) and `values` are
    grade_values rows, joined on `brightspace_grade_object_id`. Returns:

        {
          "pct": float | None,          # None when nothing is graded yet
          "method": "weighted" | "weighted_fallback" | "points" | None,
          "graded_weight": float,
          "total_weight": float,
          "coverage": float | None,     # graded/total, 0-100
          "coverage_note": str,
          "final": {...} | None,        # the LMS's own final grade object
          "rows": [ ... ],              # display rows, nesting resolved
        }

    Never raises on junk: a missing or unparsable field degrades that row to
    "not counted" instead of failing the whole course.
    """
    item_list = [dict(i) for i in items]
    by_id: dict[int, dict] = {
        int(i["brightspace_grade_object_id"]): i for i in item_list
        if i.get("brightspace_grade_object_id") is not None
    }
    value_by_id: dict[int, dict] = {}
    for v in values:
        vid = v.get("brightspace_grade_object_id")
        # DB rows arrive joined; accept either spelling so tests can pass raw
        # LMS blocks without a join step.
        if vid is None:
            vid = v.get("grade_item_id")
        if vid is not None:
            value_by_id[int(vid)] = dict(v)

    # An id is a category only if some OTHER item points at it and it is
    # actually present. A dangling CategoryId (category not returned) must not
    # turn its children into invisible orphans.
    category_ids = {
        int(i["parent_category_id"]) for i in item_list
        if i.get("parent_category_id") and int(i["parent_category_id"]) in by_id
    }

    rows: list[dict] = []
    final: dict | None = None
    graded_weight = 0.0
    total_weight = 0.0
    counted_rows: list[dict] = []

    for gid, item in by_id.items():
        gtype = grade_type_name(item.get("grade_type"))
        value = value_by_id.get(gid) or {}
        numerator = _num(value.get("points_numerator"))
        denominator = _num(value.get("points_denominator"))
        weighted_num = _num(value.get("weighted_numerator"))
        weighted_den = _num(value.get("weighted_denominator"))
        weight = _num(item.get("weight"))
        parent_id = item.get("parent_category_id")
        is_nested = bool(parent_id) and int(parent_id) in category_ids

        graded = numerator is not None and denominator is not None and denominator > 0
        pct = (100.0 * numerator / denominator) if graded else None

        reason = None
        if gtype == "finalgrade":
            # The LMS's own answer. Shown verbatim, never summed into itself.
            reason = "final grade"
            final = {
                "displayed_grade": value.get("displayed_grade"),
                "points_numerator": _points(numerator),
                "points_denominator": _points(denominator),
                "weighted_numerator": weighted_num,
                "weighted_denominator": weighted_den,
            }
        elif not graded:
            reason = "not graded"
        elif is_nested:
            reason = "collection total"  # counted through its category row
        elif item.get("is_bonus"):
            reason = "bonus"
        elif item.get("exclude_from_final"):
            reason = "excluded from final grade"
        elif gtype not in _NUMERIC_TYPES and gid not in category_ids:
            # Category-ness is decided by structure (some item points at this
            # id), not by the type string: a category row that carries the
            # course-level contribution MUST be summed, and D2L has been seen
            # spelling its type more than one way.
            reason = f"{gtype} grade"

        counted = reason is None
        if counted:
            counted_rows.append({
                "wn": weighted_num, "wd": weighted_den,
                "weight": weight, "pct": pct,
                "num": numerator, "den": denominator,
            })
            if weighted_num is not None and weighted_den is not None and weighted_den > 0:
                graded_weight += weighted_den
            elif weight is not None:
                graded_weight += weight
            else:
                graded_weight += denominator

        # Course-level weight: a graded top-level object's WeightedDenominator
        # already IS its course weight; an ungraded one only has `weight`.
        if counted or (reason == "not graded" and not is_nested and gtype == "numeric"):
            if weighted_den is not None and weighted_den > 0:
                total_weight += weighted_den
            elif weight is not None:
                total_weight += weight
            elif denominator:
                total_weight += denominator

        rows.append({
            "brightspace_grade_object_id": gid,
            "name": item.get("name") or "",
            "grade_type": gtype,
            "category": (by_id[int(parent_id)].get("name") if is_nested else None),
            "weight": weight,
            "max_points": _num(item.get("max_points")),
            "points_numerator": _points(numerator),
            "points_denominator": _points(denominator),
            "weighted_numerator": weighted_num,
            "weighted_denominator": weighted_den,
            "pct": pct,
            "displayed_grade": value.get("displayed_grade"),
            "comments": value.get("comments"),
            "last_modified": value.get("last_modified"),
            "is_bonus": bool(item.get("is_bonus")),
            "excluded_from_final": bool(item.get("exclude_from_final")),
            "is_hidden": bool(item.get("is_hidden")),
            "is_category": gid in category_ids,
            "is_nested": is_nested,
            "parent_category_id": int(parent_id) if is_nested else None,
            "counted": counted,
            "reason": reason,
        })

    pct: float | None = None
    method: str | None = None
    # Each method needs the WHOLE counted set to be usable, because mixing
    # course-level rows with rows that lack Weighted* silently averages two
    # different scales. An incomplete weighted set falls through to the
    # fallback, which is approximate by design and says so.
    if counted_rows and all(r["wd"] is not None and r["wd"] > 0 for r in counted_rows):
        wn = sum(r["wn"] or 0.0 for r in counted_rows)
        wd = sum(r["wd"] for r in counted_rows)
        if wd > 0:
            pct, method = 100.0 * wn / wd, "weighted"
    if pct is None and counted_rows and all(
            r["weight"] is not None and r["pct"] is not None for r in counted_rows):
        tw = sum(r["weight"] for r in counted_rows)
        if tw > 0:
            pct = sum(r["weight"] * r["pct"] for r in counted_rows) / tw
            method = "weighted_fallback"
    if pct is None and counted_rows and all(
            r["num"] is not None and r["den"] for r in counted_rows):
        tn = sum(r["num"] for r in counted_rows)
        td = sum(r["den"] for r in counted_rows)
        if td > 0:
            pct, method = 100.0 * tn / td, "points"

    # Catalogue order, but each category is followed by its own children: the
    # LMS returns valued items before unvalued ones, which left ungraded
    # 'Assignment 02' stranded below unrelated rows instead of under the
    # 'Assignments' category it rolls up into.
    rows = _group_rows(rows)

    coverage = None
    if total_weight > 0:
        coverage = 100.0 * graded_weight / total_weight

    return {
        "pct": pct,
        "method": method,
        "graded_weight": round(graded_weight, 4),
        "total_weight": round(total_weight, 4),
        "coverage": round(coverage, 1) if coverage is not None else None,
        "coverage_note": _coverage_note(total_weight, graded_weight, coverage, final),
        "final": final,
        "rows": rows,
    }


def _group_rows(rows: list[dict]) -> list[dict]:
    """Catalogue order, with each category's children directly beneath it.

    Ordering is presentation, but it is the difference between a readable
    gradebook and a list where an ungraded assignment sits four rows away from
    the category it rolls up into. The final grade sorts last because it
    restates the headline, and `sort` is stable so nothing else moves.
    """
    children: dict[int, list[dict]] = {}
    for row in rows:
        parent = row.get("parent_category_id")
        if row.get("is_nested") and parent is not None:
            children.setdefault(int(parent), []).append(row)

    out: list[dict] = []
    placed: set[int] = set()
    for row in rows:
        if row.get("is_nested"):
            continue  # emitted under its category instead
        out.append(row)
        placed.add(row["brightspace_grade_object_id"])
        for child in children.get(row["brightspace_grade_object_id"], []):
            out.append(child)
            placed.add(child["brightspace_grade_object_id"])
    # A nested row whose category was never returned must still be visible —
    # dropping a grade because its parent is missing would be worse than a
    # slightly odd order.
    for row in rows:
        if row["brightspace_grade_object_id"] not in placed:
            out.append(row)
    out.sort(key=lambda r: r["grade_type"] == "finalgrade")
    return out


def read_course_grades(conn, course_id: int) -> dict:
    """Standing for one course straight out of SQLite.

    The single read path: API, agent tool and digest all come through here, so
    the schema is joined in exactly one place.
    """
    items = [dict(r) for r in conn.execute(
        "SELECT brightspace_grade_object_id, name, grade_type, weight, max_points,"
        " parent_category_id, is_bonus, exclude_from_final, is_hidden"
        " FROM grade_items WHERE course_id=?", (course_id,)).fetchall()]
    values = [dict(r) for r in conn.execute(
        "SELECT i.brightspace_grade_object_id, v.points_numerator,"
        " v.points_denominator, v.weighted_numerator, v.weighted_denominator,"
        " v.displayed_grade, v.comments, v.last_modified"
        " FROM grade_values v JOIN grade_items i ON i.id = v.grade_item_id"
        " WHERE i.course_id=?", (course_id,)).fetchall()]
    return compute_standing(items, values)


def _coverage_note(total_weight: float, graded_weight: float,
                   coverage: float | None, final: dict | None) -> str:
    """The sentence that stops a week-6 percentage from reading as a fact."""
    if final and final.get("displayed_grade"):
        return "final grade released by the course"
    if graded_weight <= 0:
        return "no graded work yet"
    if coverage is None:
        return "nothing graded yet"
    if total_weight < 100.0 - WEIGHT_SUM_TOLERANCE:
        # The gradebook is not the whole course: usually the final exam is not
        # an LMS grade item yet, sometimes the instructor weighted half the work.
        return (f"gradebook accounts for {total_weight:.0f} of 100; "
                f"the rest is not an LMS grade item")
    # Weights above 100 mean the course does not use percentage weights
    # (SE 3351A: eighteen items at 10 each). Percentages of the gradebook are
    # still honest; "180 of 100" would not be.
    return f"{coverage:.0f}% of the gradebook weight is in"
