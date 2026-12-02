"""Grades API — read-only projection of the LMS gradebook.

One global route for the Grades page and one per-course route for the agent
tool and the assignment chip. Both come from `sync.grades.compute_standing`
via `api.services`, so there is exactly one implementation of the math.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from api import services

router = APIRouter(prefix="/api/grades", tags=["grades"])


@router.get("")
def grades_overview():
    """Every active course's standing — the sidebar's course list, with numbers."""
    return services.grades_overview()


@router.get("/{course_id}")
def course_grades(course_id: int):
    """One course's standing plus per-item rows (expanded row on the page)."""
    out = services.course_grades(course_id)
    if not out:
        raise HTTPException(404, "Course not found")
    return out
