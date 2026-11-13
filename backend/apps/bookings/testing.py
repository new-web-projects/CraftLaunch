# File Path: backend/apps/bookings/testing.py
"""
Test-support helpers shared by more than one app's test suite.

A TransactionTestCase empties every table after each test method, and
that takes the ProjectStatus rows seeded by this app's data migrations
with it. Django's own answer (serialized_rollback=True) has a known bad
interaction with contenttypes' post-migrate hook when more than one
TransactionTestCase uses it in the same run, so the threaded tests
re-seed directly in setUp() instead. Keeping that in one place matters
beyond tidiness: it used to live only in the payments tests, and the
bookings threaded test silently depended on running *before* them —
fine in the default alphabetical order, an error the moment a different
label order ran them the other way round.
"""

from .models import ProjectStatus


def ensure_project_statuses_seeded() -> None:
    """Re-creates the lifecycle's ProjectStatus rows. Mirrors
    migrations/0004_seed_lifecycle_statuses.py's data exactly; kept as
    a plain function (not an import from the migration module) since
    migrations aren't meant to be imported from application or test
    code."""
    statuses = [
        ("draft", "Draft", False, True, "gray"),
        ("submitted", "Submitted", False, False, "blue"),
        ("awaiting_developer", "Awaiting Developer", False, False, "blue"),
        ("accepted", "Accepted", False, False, "blue"),
        ("in_progress", "In Progress", False, False, "amber"),
        ("waiting_for_customer", "Waiting For Customer", False, False, "amber"),
        ("revision_requested", "Revision Requested", False, False, "amber"),
        ("ready_for_delivery", "Ready For Delivery", False, False, "teal"),
        ("delivered", "Delivered", False, False, "teal"),
        ("completed", "Completed", True, False, "green"),
        ("cancelled", "Cancelled", True, False, "red"),
        ("rejected", "Rejected", True, False, "red"),
    ]
    for order, (code, label, is_terminal, is_default, color) in enumerate(statuses):
        ProjectStatus.objects.update_or_create(
            code=code,
            defaults={
                "label": label, "sort_order": order, "is_terminal": is_terminal,
                "is_default": is_default, "color": color,
            },
        )