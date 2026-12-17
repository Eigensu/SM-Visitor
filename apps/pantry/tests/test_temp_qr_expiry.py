"""
Regression tests for KER-211: guest (temporary QR) entry failed with a 500.

MongoDB hands datetimes back without a timezone, but the app's clock
(``get_utc_now``) is timezone-aware, so comparing a stored ``expires_at`` with
"now" raised ``TypeError: can't compare offset-naive and offset-aware
datetimes``. The QR scan step already coped with this, so the guard saw
"Auto-approved for entry" and then "Failed to record entry" on submit.

Every datetime fed to the routers here is naive, exactly as Motor returns it.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

import routers.temp_qr as temp_qr_router
import routers.visits as visits_router
from utils.jwt_utils import create_qr_token

GUARD = {"role": "guard", "user_id": "guard-1"}
OWNER = {"role": "owner", "user_id": "507f1f77bcf86cd799439011"}


def naive_utc_in(**delta):
    """A UTC wall-clock time with no tzinfo, the way MongoDB returns it."""
    return (datetime.now(timezone.utc) + timedelta(**delta)).replace(tzinfo=None)


def make_temp_qr(expires_at, **overrides):
    doc = {
        "_id": ObjectId(),
        "owner_id": "A-101",
        "guest_name": "alok saini",
        "expires_at": expires_at,
        "used_at": None,
        "created_at": naive_utc_in(hours=-1),
    }
    doc.update(overrides)
    return doc


def temp_token(temp_qr):
    return create_qr_token({"type": "temporary", "temp_qr_id": str(temp_qr["_id"])})


class FakeTempQRCollection:
    def __init__(self, docs):
        self.docs = {doc["_id"]: doc for doc in docs}
        self.updates = []

    async def find_one(self, query):
        return self.docs.get(query["_id"])

    async def update_one(self, query, update):
        self.updates.append((query, update))
        self.docs[query["_id"]].update(update["$set"])

    def find(self, query=None):
        return FakeCursor([d for d in self.docs.values() if d["owner_id"] == query["owner_id"]])


class FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, key, direction):
        return self

    def limit(self, count):
        return self

    async def to_list(self, length=None):
        return self._docs


class FakeVisitsCollection:
    def __init__(self):
        self.docs = {}

    async def insert_one(self, doc):
        doc["_id"] = ObjectId()
        self.docs[doc["_id"]] = doc
        return SimpleNamespace(inserted_id=doc["_id"])

    async def find_one(self, query):
        return self.docs.get(query["_id"])


class FakeSSE:
    async def broadcast_to_flats(self, *args, **kwargs):
        return None

    async def broadcast_to_role(self, *args, **kwargs):
        return None


class FakeDB:
    """Resolves every owner to flat A-101, the flat the fake QRs belong to."""

    def __init__(self):
        async def find_one(query):
            return {"flat_id": "A-101"}

        self.residents = SimpleNamespace(find_one=find_one)
        self.users = SimpleNamespace(find_one=find_one)


@pytest.fixture
def temp_qrs(monkeypatch):
    """Install a temporary-QR collection and a visits collection."""

    def install(*docs):
        collection = FakeTempQRCollection(docs)
        visits = FakeVisitsCollection()
        for router in (visits_router, temp_qr_router):
            monkeypatch.setattr(router, "get_temporary_qr_collection", lambda: collection)
        monkeypatch.setattr(visits_router, "get_visits_collection", lambda: visits)
        monkeypatch.setattr(visits_router, "sse_manager", FakeSSE())
        monkeypatch.setattr(temp_qr_router, "get_database", lambda: FakeDB())
        return collection, visits

    return install


async def start_with(temp_qr):
    return await visits_router.start_visit(
        qr_request=visits_router.StartVisitQRRequest(
            qr_token=temp_token(temp_qr), owner_id="A-101", purpose="Guest visit"
        ),
        new_request=None,
        current_user=GUARD,
        db=FakeDB(),
    )


@pytest.mark.parametrize(
    ("guest_name", "expected_name"), [("alok saini", "alok saini"), (None, "Guest")]
)
async def test_start_visit_admits_guest_with_valid_temp_qr(temp_qrs, guest_name, expected_name):
    """Submit Entry works whether the owner supplied a guest name or left it blank."""
    qr = make_temp_qr(naive_utc_in(hours=3), guest_name=guest_name)
    collection, visits = temp_qrs(qr)

    visit = await start_with(qr)

    assert visit.name_snapshot == expected_name
    assert visit.status == "auto_approved"
    assert len(visits.docs) == 1
    # The one-time QR is consumed by a successful entry.
    assert qr["used_at"] is not None
    assert len(collection.updates) == 1


async def test_start_visit_rejects_expired_temp_qr_with_400(temp_qrs):
    """An expired QR must be refused cleanly, not crash the request."""
    qr = make_temp_qr(naive_utc_in(minutes=-5))
    collection, visits = temp_qrs(qr)

    with pytest.raises(HTTPException) as exc:
        await start_with(qr)

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid or expired temporary QR"
    assert visits.docs == {}
    assert collection.updates == []


async def test_start_visit_rejects_already_used_temp_qr(temp_qrs):
    qr = make_temp_qr(naive_utc_in(hours=3), used_at=naive_utc_in(minutes=-1))
    _, visits = temp_qrs(qr)

    with pytest.raises(HTTPException) as exc:
        await start_with(qr)

    assert exc.value.status_code == 400
    assert visits.docs == {}


@pytest.mark.parametrize(
    ("guest_name", "expected_name"), [("alok saini", "alok saini"), (None, "Guest")]
)
async def test_qr_scan_reports_guest_and_expiry(temp_qrs, guest_name, expected_name):
    """Without an offset the app reads the UTC time as local ("Valid Until")."""
    expires = naive_utc_in(hours=3)
    qr = make_temp_qr(expires, guest_name=guest_name)
    temp_qrs(qr)

    response = await visits_router.scan_qr_code(
        request=visits_router.QRScanRequest(qr_token=temp_token(qr)),
        _current_user=GUARD,
    )

    assert response.valid is True
    assert response.visitor_data["name"] == expected_name
    sent = datetime.fromisoformat(response.visitor_data["expires_at"])
    assert sent.tzinfo is not None
    assert sent == expires.replace(tzinfo=timezone.utc)


async def test_validate_temp_qr_handles_naive_expiry(temp_qrs):
    live = make_temp_qr(naive_utc_in(hours=3))
    expired = make_temp_qr(naive_utc_in(minutes=-5))
    temp_qrs(live, expired)

    ok = await temp_qr_router.validate_temporary_qr(temp_token(live))
    gone = await temp_qr_router.validate_temporary_qr(temp_token(expired))

    assert ok.valid is True
    assert gone.valid is False
    assert gone.error == "QR code expired"


async def test_owner_qr_list_marks_active_and_expired(temp_qrs):
    live = make_temp_qr(naive_utc_in(hours=3))
    expired = make_temp_qr(naive_utc_in(minutes=-5))
    used = make_temp_qr(naive_utc_in(hours=3), used_at=naive_utc_in(minutes=-1))
    temp_qrs(live, expired, used)

    rows = await temp_qr_router.list_temporary_qrs(current_user=OWNER)

    active = {row["id"]: row["is_active"] for row in rows}
    assert active == {
        str(live["_id"]): True,
        str(expired["_id"]): False,
        str(used["_id"]): False,
    }
