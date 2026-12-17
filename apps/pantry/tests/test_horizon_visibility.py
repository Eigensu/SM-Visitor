from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId

from database import get_database
from main import app
from middleware.auth import get_current_owner
from routers import visitors, visits


OWNER_ID = "507f1f77bcf86cd799439011"
OTHER_OWNER_ID = "507f1f77bcf86cd799439012"
ENTERED_AT = datetime(2026, 12, 17, 7, 30)
EXITED_AT = ENTERED_AT + timedelta(minutes=15)


def matches_query(document, query):
    for field, condition in query.items():
        if field == "$or":
            if not any(matches_query(document, clause) for clause in condition):
                return False
            continue

        value = document.get(field)
        if isinstance(condition, dict):
            if "$in" in condition:
                matches = value in condition["$in"]
            elif "$ne" in condition:
                matches = value != condition["$ne"]
            else:
                raise AssertionError(f"Unsupported test query: {condition}")
        else:
            matches = condition in value if isinstance(value, list) else value == condition
        if not matches:
            return False
    return True


def collection_with(*documents):
    def find(query):
        records = [doc.copy() for doc in documents if matches_query(doc, query)]
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.__aiter__.return_value = records
        cursor.to_list = AsyncMock(return_value=records)
        return cursor

    return SimpleNamespace(find=find)


@pytest.fixture
def owner_session(monkeypatch):
    user = {"role": "owner", "user_id": OWNER_ID}
    resident = {"_id": ObjectId(OWNER_ID), "flat_id": "801"}
    db = SimpleNamespace(residents=SimpleNamespace(find_one=AsyncMock(return_value=resident)))
    monkeypatch.setitem(app.dependency_overrides, get_current_owner, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_database, lambda: db)
    monkeypatch.setattr(visitors, "get_database", lambda: db)


def visit(name, status="auto_approved", owner_id="801", **extra):
    return {
        "_id": ObjectId(),
        "name_snapshot": name,
        "purpose": "Guest visit",
        "owner_id": owner_id,
        "guard_id": "guard-1",
        "status": status,
        "entry_time": ENTERED_AT,
        "exit_time": EXITED_AT,
        "created_at": ENTERED_AT,
        **extra,
    }


async def test_owner_history_includes_auto_approved_qr_visits(client, monkeypatch, owner_session):
    history = collection_with(
        visit("QR guest"),
        visit("Shared QR guest", owner_id="800", target_flat_ids=["800", "801"]),
        visit("Approved supervisor", status="approved"),
        visit("Rejected guest", status="rejected", entry_time=None, exit_time=None),
        visit("Pending guest", status="pending"),
        visit("Other flat's guest", owner_id="800", target_flat_ids=["800"]),
    )
    monkeypatch.setattr(visits, "get_visits_collection", lambda: history)

    response = await client.get("/visits/history")

    assert response.status_code == 200
    rows = {row["name_snapshot"]: row for row in response.json()}
    assert set(rows) == {"QR guest", "Shared QR guest", "Approved supervisor", "Rejected guest"}
    assert rows["QR guest"]["status"] == "auto_approved"
    assert rows["QR guest"]["entry_time"] == ENTERED_AT.isoformat()
    assert rows["QR guest"]["exit_time"] == EXITED_AT.isoformat()


def supervisor(name, **extra):
    return {
        "_id": ObjectId(),
        "name": name,
        "photo_url": "https://example.com/photo.jpg",
        "visitor_type": "regular",
        "category": "supervisor",
        "category_label": "Supervisor",
        "approval_status": "approved",
        "is_active": True,
        "created_by": "guard-1",
        "created_by_role": "guard",
        "assigned_owner_id": OWNER_ID,
        "created_at": ENTERED_AT,
        **extra,
    }


async def test_regular_visitors_list_preserves_owner_scope(client, monkeypatch, owner_session):
    regulars = collection_with(
        supervisor("Assigned supervisor"),
        supervisor("Legacy assignment", assigned_owner_id=ObjectId(OWNER_ID)),
        supervisor(
            "Owner-created pass",
            created_by=ObjectId(OWNER_ID),
            created_by_role="owner",
            assigned_owner_id=None,
        ),
        supervisor(
            "Shared supervisor",
            assigned_owner_id=None,
            is_all_flats=True,
            valid_flats=["801", "802"],
        ),
        supervisor("Supervisor at another flat", assigned_owner_id=OTHER_OWNER_ID),
        supervisor(
            "Unrelated shared supervisor",
            assigned_owner_id=None,
            is_all_flats=True,
            valid_flats=["802"],
        ),
        supervisor(
            "Other owner's pass",
            created_by=OTHER_OWNER_ID,
            created_by_role="owner",
            assigned_owner_id=None,
            is_all_flats=True,
            valid_flats=["801"],
        ),
        supervisor("Pending supervisor", approval_status="pending"),
        supervisor("Inactive supervisor", is_active=False),
        supervisor("Temporary guard pass", qr_validity_hours=24),
        supervisor("Legacy temporary guard pass", pass_type="temporary"),
    )
    monkeypatch.setattr(visitors, "get_visitors_collection", lambda: regulars)

    response = await client.get("/visitors/regular")

    assert response.status_code == 200
    rows = {row["name"]: row for row in response.json()}
    assert set(rows) == {
        "Assigned supervisor",
        "Legacy assignment",
        "Owner-created pass",
        "Shared supervisor",
    }
    assert rows["Assigned supervisor"]["category_label"] == "Supervisor"
    assert rows["Assigned supervisor"]["assigned_owner_id"] == OWNER_ID
    assert rows["Shared supervisor"]["assigned_owner_id"] is None
