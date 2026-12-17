"""
Visit Lifecycle Router - Handle QR scanning, visit creation, approval/rejection, and checkout
"""

from fastapi import APIRouter, HTTPException, status, Depends, Body, Query
from pydantic import BaseModel, Field, ValidationError, field_validator
from typing import Optional, List
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
import random

from database import (
    get_visits_collection,
    get_visitors_collection,
    get_temporary_qr_collection,
    get_database,
)
from middleware.auth import get_current_guard, get_current_owner, get_current_user
from utils.jwt_utils import decode_qr_token
from utils.photo_urls import normalize_photo_ref, to_delivery_url
from utils.sse_manager import sse_manager
from utils.time_utils import get_ist_now, get_utc_now, is_within_schedule, normalize_datetime
from services.serializers.visitor import normalize_approval_status
from services.serializers.notification import serialize_notification


router = APIRouter(prefix="/visits", tags=["Visits"])


async def get_owner_profile(user_id: str, db) -> Optional[dict]:
    """Resolve owner profile from residents (primary) with users fallback for legacy data."""
    if not ObjectId.is_valid(user_id):
        return None

    owner_object_id = ObjectId(user_id)

    resident = await db.residents.find_one({"_id": owner_object_id})
    if resident:
        return resident

    # Backward compatibility for environments where owners may still exist in users.
    return await db.users.find_one({"_id": owner_object_id})


async def resolve_owner_flat_for_regular_visitor(visitor: dict, db) -> Optional[str]:
    """Resolve a stable owner flat_id for regular visitor flows."""
    valid_flats = visitor.get("valid_flats") or []
    if isinstance(valid_flats, list) and valid_flats:
        first = valid_flats[0]
        if isinstance(first, str) and first.strip():
            return first

    flat_id = visitor.get("flat_id")
    if isinstance(flat_id, str) and flat_id.strip():
        return flat_id

    assigned_owner_id = visitor.get("assigned_owner_id")
    if isinstance(assigned_owner_id, str) and assigned_owner_id.strip():
        owner = await get_owner_profile(assigned_owner_id, db)
        if owner and isinstance(owner.get("flat_id"), str):
            return owner["flat_id"]

    created_by = visitor.get("created_by")
    if created_by is not None:
        owner = await get_owner_profile(str(created_by), db)
        if owner and isinstance(owner.get("flat_id"), str):
            return owner["flat_id"]

    return None


# Request/Response Models
class QRScanRequest(BaseModel):
    qr_token: str


class QRScanResponse(BaseModel):
    valid: bool
    auto_approve: bool
    visitor_data: Optional[dict] = None
    error: Optional[str] = None


class StartVisitQRRequest(BaseModel):
    qr_token: str
    owner_id: Optional[str] = None
    purpose: Optional[str] = None


class StartVisitNewRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    phone: Optional[str] = Field(None, min_length=10, max_length=15)
    photo_url: str  # Local buffer path
    owner_id: str
    purpose: str = Field(..., min_length=1, max_length=200)
    id_type: Optional[str] = Field(None, pattern="^(aadhar|pan)$")
    id_number: Optional[str] = Field(None, max_length=20)
    id_photo_url: Optional[str] = None


class CheckoutVisitRequest(BaseModel):
    exit_reason: Optional[str] = Field(None, max_length=500)


class VisitResponse(BaseModel):
    id: str
    visitor_id: Optional[str]
    source_record_type: Optional[str] = None
    visitor_type: Optional[str] = None
    category: Optional[str] = None
    name_snapshot: str
    phone_snapshot: Optional[str]
    photo_snapshot_url: Optional[str]  # Made optional to handle temp QR codes
    purpose: str
    owner_id: str
    guard_id: str
    guard_name: Optional[str] = None
    entry_time: Optional[datetime]
    exit_time: Optional[datetime]
    exit_reason: Optional[str] = None
    # Computed from the same current-day lifecycle boundary used by Orbit.
    # This prevents legacy history without exit_time from being called active.
    is_current_active: bool = False
    status: str
    approval_status: Optional[str] = None
    approved_at: Optional[datetime] = None
    id_type: Optional[str] = None
    id_number: Optional[str] = None
    id_photo_url: Optional[str] = None
    vehicle_number: Optional[str] = None
    vehicle_type: Optional[str] = None
    qr_token: Optional[str] = None
    is_all_flats: bool = False
    valid_flats: Optional[List[str]] = None
    target_flat_ids: Optional[List[str]] = None

    # Visits are built in a dozen places across this router, all of them
    # copying a stored reference straight out of a document. Converting here
    # rather than at each site means a new construction site cannot forget to
    # do it and ship a raw storage key to the apps.
    @field_validator("photo_snapshot_url", "id_photo_url", mode="after")
    @classmethod
    def _build_photo_delivery_url(cls, value: Optional[str]) -> Optional[str]:
        return to_delivery_url(value)
    created_at: datetime


def map_visit_to_response(v: dict) -> VisitResponse:
    """Helper to map MongoDB visit document to VisitResponse"""
    status = normalize_approval_status(v.get("status"))
    created_at = v["created_at"]
    today_start_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc).replace(tzinfo=None)
    created_at_normalized = normalize_datetime(created_at, assume_utc=True)
    today_start_normalized = normalize_datetime(today_start_utc, assume_utc=True)
    is_current_active = bool(
        v.get("entry_time")
        and not v.get("exit_time")
        and created_at_normalized >= today_start_normalized
    )
    return VisitResponse(
        id=str(v["_id"]),
        visitor_id=v.get("visitor_id"),
        source_record_type="visit",
        visitor_type="regular" if v.get("visitor_id") else "guest",
        category=v.get("category"),
        name_snapshot=v["name_snapshot"],
        phone_snapshot=v.get("phone_snapshot"),
        photo_snapshot_url=v.get("photo_snapshot_url"),
        purpose=v["purpose"],
        owner_id=v["owner_id"],
        guard_id=v["guard_id"],
        entry_time=v.get("entry_time"),
        exit_time=v.get("exit_time"),
        exit_reason=v.get("exit_reason"),
        is_current_active=is_current_active,
        status=status,
        approval_status=status,
        approved_at=v.get("approved_at"),
        id_type=v.get("id_type"),
        id_number=v.get("id_number"),
        id_photo_url=v.get("id_photo_url"),
        vehicle_number=v.get("vehicle_number"),
        vehicle_type=v.get("vehicle_type"),
        qr_token=v.get("qr_token"),
        is_all_flats=v.get("is_all_flats", False),
        valid_flats=v.get("valid_flats"),
        target_flat_ids=v.get("target_flat_ids"),
        created_at=created_at,
    )


def map_regular_visitor_to_today_response(visitor: dict) -> VisitResponse:
    """Map an approved regular visitor into the visit-shaped payload Orbit expects."""
    status = normalize_approval_status(visitor.get("approval_status"), "approved")
    is_temporary_guest = classify_regular_visitor_record(visitor) == "guest"
    owner_id = (
        visitor.get("flat_id")
        or visitor.get("assigned_owner_id")
        or visitor.get("created_by")
        or visitor["_id"]
    )
    created_at = visitor.get("created_at")

    return VisitResponse(
        id=str(visitor["_id"]),
        visitor_id=str(visitor["_id"]),
        source_record_type="regular_visitor",
        # Guest-mode registrations are saved in the visitors collection, but
        # they are temporary guest passes rather than permanent staff entries.
        # Orbit needs this distinction to keep guest/staff counts correct.
        visitor_type="guest" if is_temporary_guest else "regular",
        category=visitor.get("category"),
        name_snapshot=visitor.get("name") or "Unknown",
        phone_snapshot=visitor.get("phone"),
        photo_snapshot_url=visitor.get("photo_url"),
        purpose=visitor.get("default_purpose") or visitor.get("category_label") or "Staff",
        owner_id=str(owner_id),
        guard_id=str(visitor.get("created_by") or owner_id or visitor["_id"]),
        entry_time=created_at,
        exit_time=None,
        is_current_active=False,
        status=status,
        approval_status=status,
        approved_at=visitor.get("approved_at") or visitor.get("updated_at") or created_at,
        id_type=visitor.get("id_card_type"),
        id_number=visitor.get("id_card_number"),
        id_photo_url=visitor.get("id_card_photo_url"),
        vehicle_number=visitor.get("vehicle_number"),
        vehicle_type=visitor.get("vehicle_type"),
        qr_token=visitor.get("qr_token"),
        is_all_flats=visitor.get("is_all_flats", False),
        valid_flats=visitor.get("valid_flats"),
        target_flat_ids=None,
        created_at=created_at,
    )


def classify_regular_visitor_record(visitor: dict) -> str:
    """Classify a regular visitor using stored registration fields, not label text."""
    staff_categories = {"maid", "cook", "driver", "delivery", "supervisor"}
    category = (visitor.get("category") or "").lower()
    if category in staff_categories:
        return "staff"

    if visitor.get("qr_validity_hours"):
        return "guest"

    pass_type = (visitor.get("pass_type") or visitor.get("passType") or "").lower()
    visitor_type = (visitor.get("visitor_type") or "").lower()
    if pass_type == "temporary" or visitor_type == "temporary":
        return "guest"

    default_purpose = (visitor.get("default_purpose") or "").lower()
    if default_purpose == "visitor" or "guest" in default_purpose:
        return "guest"

    return "staff"


@router.post("/qr-scan", response_model=QRScanResponse)
async def scan_qr_code(
    request: QRScanRequest, _current_user: dict = Depends(get_current_guard)
):
    """
    Scan and validate a QR code

    Returns visitor details and whether auto-approval is granted
    """
    # Decode QR token
    payload = decode_qr_token(request.qr_token)

    if not payload:
        return QRScanResponse(
            valid=False, auto_approve=False, error="Invalid or expired QR code"
        )

    token_type = payload.get("type")

    # Handle regular visitor QR
    if token_type == "regular":
        visitors = get_visitors_collection()
        db = get_database()

        try:
            visitor = await visitors.find_one({"_id": ObjectId(payload["visitor_id"])})
        except (InvalidId, KeyError, TypeError):
            return QRScanResponse(
                valid=False, auto_approve=False, error="Invalid visitor ID"
            )

        if not visitor:
            return QRScanResponse(
                valid=False, auto_approve=False, error="Visitor record not found"
            )

        # Defensive Expiration Check (For Temporary Visitors)
        expires_at = visitor.get("qr_expires_at")
        if expires_at:
            try:
                # Ensure expires_at is datetime (might be string from DB)
                if isinstance(expires_at, str):
                    from dateutil import parser

                    expires_at = parser.isoparse(expires_at)

                # Normalize both to aware UTC for comparison
                now_aware = get_ist_now().astimezone(timezone.utc)
                expires_aware = (
                    expires_at
                    if expires_at.tzinfo
                    else expires_at.replace(tzinfo=timezone.utc)
                )

                if now_aware > expires_aware:
                    return QRScanResponse(
                        valid=False,
                        auto_approve=False,
                        error="This temporary entry pass has expired",
                    )
            except (TypeError, ValueError, OverflowError):
                # Log error internally and treat as invalid to be safe
                print(
                    f"[SECURITY] Malformed qr_expires_at for visitor {visitor.get('_id')}"
                )
                return QRScanResponse(
                    valid=False,
                    auto_approve=False,
                    error="Invalid pass data (expiration)",
                )

        if not visitor["is_active"]:
            return QRScanResponse(
                valid=False, auto_approve=False, error="Visitor has been deactivated"
            )

        # Check schedule
        schedule = visitor.get("schedule", {})
        within_schedule = is_within_schedule(schedule)

        # Determine auto-approval based on rules
        auto_approval_config = visitor.get("auto_approval", {})
        auto_approval_rule = auto_approval_config.get("rule", "always")
        resolved_owner_flat = await resolve_owner_flat_for_regular_visitor(visitor, db)

        if auto_approval_rule == "always":
            auto_approve = True
        elif auto_approval_rule == "within_schedule":
            auto_approve = within_schedule
        elif auto_approval_rule == "notify_only":
            auto_approve = True  # Always approve but will notify owner
        else:
            auto_approve = True  # Default to auto-approve

        return QRScanResponse(
            valid=True,
            auto_approve=auto_approve,
            visitor_data={
                "visitor_id": str(visitor["_id"]),
                "name": visitor["name"],
                "phone": visitor.get("phone"),
                "photo_url": to_delivery_url(visitor["photo_url"]),
                "purpose": visitor.get("default_purpose", "Visit"),
                "visitor_type": "regular",
                "owner_id": resolved_owner_flat,
                "is_all_flats": visitor.get("is_all_flats", False),
                "valid_flats": visitor.get("valid_flats", []),
                "category": visitor.get("category", "other"),
                "category_label": visitor.get("category_label", "Other"),
                "within_schedule": within_schedule,
                "auto_approval_rule": auto_approval_rule,
            },
        )

    # Handle temporary QR
    elif token_type == "temporary":
        temp_qr_collection = get_temporary_qr_collection()

        try:
            temp_qr = await temp_qr_collection.find_one(
                {"_id": ObjectId(payload["temp_qr_id"])}
            )
        except (InvalidId, KeyError, TypeError):
            return QRScanResponse(
                valid=False, auto_approve=False, error="Invalid temporary QR ID"
            )

        if not temp_qr:
            return QRScanResponse(
                valid=False, auto_approve=False, error="Temporary QR not found"
            )

        if temp_qr.get("used_at"):
            return QRScanResponse(
                valid=False, auto_approve=False, error="QR code already used"
            )

        now_aware = get_ist_now().astimezone(timezone.utc)
        expires_aware = (
            temp_qr["expires_at"]
            if temp_qr["expires_at"].tzinfo
            else temp_qr["expires_at"].replace(tzinfo=timezone.utc)
        )

        if now_aware > expires_aware:
            return QRScanResponse(
                valid=False, auto_approve=False, error="QR code expired"
            )

        return QRScanResponse(
            valid=True,
            auto_approve=True,
            visitor_data={
                "temp_qr_id": str(temp_qr["_id"]),
                "name": temp_qr.get("guest_name") or "Guest",
                "owner_id": temp_qr["owner_id"],
                "purpose": "Guest visit",
                "visitor_type": "temporary",
                # MongoDB hands back a naive datetime; without an explicit UTC
                # offset the app would read this as local time.
                "expires_at": normalize_datetime(temp_qr["expires_at"]).isoformat(),
            },
        )

    return QRScanResponse(valid=False, auto_approve=False, error="Unknown QR code type")


@router.post(
    "/start", response_model=VisitResponse, status_code=status.HTTP_201_CREATED
)
async def start_visit(
    qr_request: Optional[StartVisitQRRequest] = Body(None),
    new_request: Optional[StartVisitNewRequest] = Body(None),
    current_user: dict = Depends(get_current_guard),
    db=Depends(get_database),
):
    """
    Start a visit

    Two modes:
    1. QR flow: Provide qr_token, owner_id, and optional purpose
    2. New visitor: Provide name, phone, photo_url, owner_id, and purpose
    """
    visits = get_visits_collection()

    # Validate that exactly one request type is provided
    if (qr_request is None and new_request is None) or (
        qr_request is not None and new_request is not None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either qr_request or new_request, not both",
        )

    # Handle QR flow
    if qr_request:
        # Validate QR first
        payload = decode_qr_token(qr_request.qr_token)
        if not payload:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid QR code"
            )

        token_type = payload.get("type")

        if token_type == "regular":
            visitors = get_visitors_collection()
            try:
                visitor_object_id = ObjectId(payload["visitor_id"])
            except (InvalidId, KeyError, TypeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Malformed regular visitor token",
                ) from exc

            visitor = await visitors.find_one({"_id": visitor_object_id})

            if not visitor or not visitor["is_active"]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid or inactive visitor",
                )

            # Determine target owners/flats
            is_all_flats = visitor.get("is_all_flats", False)
            valid_flats = visitor.get("valid_flats", [])

            target_flat_ids = []
            if is_all_flats:
                # Fetch all unique flat IDs from residents
                all_flats = [
                    flat
                    for flat in await db.residents.distinct("flat_id")
                    if isinstance(flat, str) and flat.strip()
                ]
                target_flat_ids = (
                    random.sample(all_flats, min(len(all_flats), 3))
                    if all_flats
                    else []
                )
            elif valid_flats:
                target_flat_ids = valid_flats
            else:
                fallback_owner_flat = qr_request.owner_id or await resolve_owner_flat_for_regular_visitor(
                    visitor, db
                )
                if not fallback_owner_flat:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Could not resolve target flat for this QR visitor",
                    )
                target_flat_ids = [fallback_owner_flat]

            # Determine status based on auto-approval rules
            auto_approval = visitor.get("auto_approval", {})
            rule = auto_approval.get("rule", "always")

            status_val = "auto_approved"
            entry_time = get_utc_now()

            if rule == "manual":
                status_val = "pending"
                entry_time = None
            elif rule == "within_schedule":
                if not is_within_schedule(visitor.get("schedule", {})):
                    status_val = "pending"
                    entry_time = None

            visit_doc = {
                "visitor_id": str(visitor["_id"]),
                "category": visitor.get("category"),
                "name_snapshot": visitor["name"],
                "phone_snapshot": visitor.get("phone"),
                "photo_snapshot_url": normalize_photo_ref(visitor["photo_url"]),
                "id_photo_url": normalize_photo_ref(visitor.get("id_card_photo_url")),
                "purpose": qr_request.purpose or visitor.get("default_purpose") or "Visit",
                "owner_id": (
                    target_flat_ids[0] if target_flat_ids else qr_request.owner_id
                ),
                "target_flat_ids": target_flat_ids,
                "guard_id": current_user["user_id"],
                "entry_time": entry_time,
                "exit_time": None,
                "status": status_val,
                "qr_token": qr_request.qr_token,
                "created_at": get_utc_now(),
                "updated_at": get_utc_now(),
            }

        elif token_type == "temporary":
            temp_qr_collection = get_temporary_qr_collection()
            try:
                temp_qr_object_id = ObjectId(payload["temp_qr_id"])
            except (InvalidId, KeyError, TypeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Malformed temporary QR token",
                ) from exc

            temp_qr = await temp_qr_collection.find_one({"_id": temp_qr_object_id})

            if (
                not temp_qr
                or temp_qr.get("used_at")
                or get_utc_now() > normalize_datetime(temp_qr["expires_at"])
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid or expired temporary QR",
                )

            # Determine target owners/flats
            is_all_flats = temp_qr.get("is_all_flats", False)
            valid_flats = temp_qr.get("valid_flats", [])

            target_flat_ids = []
            if is_all_flats:
                all_flats = [
                    flat
                    for flat in await db.residents.distinct("flat_id")
                    if isinstance(flat, str) and flat.strip()
                ]
                target_flat_ids = (
                    random.sample(all_flats, min(len(all_flats), 3))
                    if all_flats
                    else []
                )
            elif valid_flats:
                target_flat_ids = valid_flats
            else:
                target_flat_ids = [temp_qr["owner_id"]]

            # Mark temp QR as used
            await temp_qr_collection.update_one(
                {"_id": temp_qr_object_id},
                {"$set": {"used_at": get_utc_now()}},
            )

            visit_doc = {
                "visitor_id": None,
                "name_snapshot": temp_qr.get("guest_name") or "Guest",
                "phone_snapshot": None,
                "photo_snapshot_url": None,
                "purpose": "Guest visit",
                "owner_id": (
                    target_flat_ids[0] if target_flat_ids else temp_qr["owner_id"]
                ),
                "target_flat_ids": target_flat_ids,
                "guard_id": current_user["user_id"],
                "entry_time": get_utc_now(),
                "exit_time": None,
                "status": "auto_approved",
                "qr_token": qr_request.qr_token,
                "created_at": get_utc_now(),
                "updated_at": get_utc_now(),
            }
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown QR type"
            )

        # Insert visit
        result = await visits.insert_one(visit_doc)

        # Send SSE notification based on status
        if visit_doc["status"] == "pending":
            await sse_manager.broadcast_to_flats(
                visit_doc["target_flat_ids"],
                "new_visit_pending",
                {
                    "visit_id": str(result.inserted_id),
                    "visitor_name": visit_doc["name_snapshot"],
                    "visitor_phone": visit_doc["phone_snapshot"],
                    "purpose": visit_doc["purpose"],
                    "photo_url": to_delivery_url(visit_doc["photo_snapshot_url"]),
                    "guard_id": current_user["user_id"],
                },
                db,
            )

            # Broadcast to guards for real-time dashboard update
            await sse_manager.broadcast_to_role(
                "guard",
                "new_visit_pending",
                {
                    "id": str(result.inserted_id),
                    "visitor_id": visit_doc.get("visitor_id"),
                    "name_snapshot": visit_doc["name_snapshot"],
                    "phone_snapshot": visit_doc["phone_snapshot"],
                    "photo_snapshot_url": to_delivery_url(visit_doc["photo_snapshot_url"]),
                    "purpose": visit_doc["purpose"],
                    "owner_id": visit_doc["owner_id"],
                    "guard_id": visit_doc["guard_id"],
                    "entry_time": (
                        visit_doc["entry_time"].isoformat()
                        if visit_doc["entry_time"]
                        else None
                    ),
                    "exit_time": None,
                    "status": visit_doc["status"],
                    "qr_token": visit_doc["qr_token"],
                    "created_at": visit_doc["created_at"].isoformat(),
                },
            )
        else:
            await sse_manager.broadcast_to_flats(
                visit_doc["target_flat_ids"],
                "visit_auto_approved",
                {
                    "visit_id": str(result.inserted_id),
                    "visitor_name": visit_doc["name_snapshot"],
                    "purpose": visit_doc["purpose"],
                    "entry_time": (
                        visit_doc["entry_time"].isoformat()
                        if visit_doc["entry_time"]
                        else None
                    ),
                },
                db,
            )

            # Broadcast to guards for real-time dashboard update
            await sse_manager.broadcast_to_role(
                "guard",
                "visit_auto_approved",
                {
                    "id": str(result.inserted_id),
                    "visitor_id": visit_doc.get("visitor_id"),
                    "name_snapshot": visit_doc["name_snapshot"],
                    "phone_snapshot": visit_doc["phone_snapshot"],
                    "photo_snapshot_url": to_delivery_url(visit_doc["photo_snapshot_url"]),
                    "purpose": visit_doc["purpose"],
                    "owner_id": visit_doc["owner_id"],
                    "guard_id": visit_doc["guard_id"],
                    "entry_time": (
                        visit_doc["entry_time"].isoformat()
                        if visit_doc["entry_time"]
                        else None
                    ),
                    "exit_time": None,
                    "status": visit_doc["status"],
                    "qr_token": visit_doc["qr_token"],
                    "created_at": visit_doc["created_at"].isoformat(),
                },
            )

    # Handle new visitor flow
    else:
        assert new_request is not None
        # Determine target owners/flats for New Visitor
        target_flat_ids = []
        if new_request.owner_id == "all":
            all_flats = [
                flat
                for flat in await db.residents.distinct("flat_id")
                if isinstance(flat, str) and flat.strip()
            ]
            target_flat_ids = (
                random.sample(all_flats, min(len(all_flats), 3)) if all_flats else []
            )
        else:
            target_flat_ids = [new_request.owner_id]

        visit_doc = {
            "visitor_id": None,
            "name_snapshot": new_request.name,
            "phone_snapshot": new_request.phone,
            # Orbit posts back whatever /uploads returned it. Reducing it to a
            # storage key here keeps the stored shape identical to every other
            # write, whichever client version sent it.
            "photo_snapshot_url": normalize_photo_ref(new_request.photo_url),
            # The guard photographs the visitor's ID card during registration
            # and Orbit posts it here. Without these the upload succeeded and
            # the reference was then dropped, so the visit is the only place
            # that ID would have lived and it was lost every time.
            "id_type": new_request.id_type,
            "id_number": new_request.id_number,
            "id_photo_url": normalize_photo_ref(new_request.id_photo_url),
            "purpose": new_request.purpose,
            "owner_id": target_flat_ids[0] if target_flat_ids else new_request.owner_id,
            "target_flat_ids": target_flat_ids,
            "guard_id": current_user["user_id"],
            "entry_time": None,  # Set after approval
            "exit_time": None,
            "status": "pending",
            "qr_token": None,
            "created_at": get_utc_now(),
            "updated_at": get_utc_now(),
        }

        # Insert visit
        result = await visits.insert_one(visit_doc)

        # Send SSE notification to all targeted flats for approval
        await sse_manager.broadcast_to_flats(
            target_flat_ids,
            "new_visit_pending",
            {
                "visit_id": str(result.inserted_id),
                "visitor_name": new_request.name,
                "visitor_phone": new_request.phone,
                "purpose": new_request.purpose,
                "photo_url": to_delivery_url(visit_doc["photo_snapshot_url"]),
                "guard_id": current_user["user_id"],
            },
            db,
        )

        # Broadcast to guards for real-time dashboard update
        await sse_manager.broadcast_to_role(
            "guard",
            "new_visit_pending",
            {
                "id": str(result.inserted_id),
                "visitor_id": None,
                "name_snapshot": visit_doc["name_snapshot"],
                "phone_snapshot": visit_doc["phone_snapshot"],
                "photo_snapshot_url": to_delivery_url(visit_doc["photo_snapshot_url"]),
                "purpose": visit_doc["purpose"],
                "owner_id": visit_doc["owner_id"],
                "guard_id": visit_doc["guard_id"],
                "entry_time": None,
                "exit_time": None,
                "status": visit_doc["status"],
                "qr_token": None,
                "created_at": visit_doc["created_at"].isoformat(),
            },
        )

    # Fetch and return created visit
    created_visit = await visits.find_one({"_id": result.inserted_id})
    if created_visit is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch created visit",
        )

    return map_visit_to_response(created_visit)


@router.patch("/{visit_id}/approve", response_model=VisitResponse)
async def approve_visit(
    visit_id: str,
    current_user: dict = Depends(get_current_owner),
    db=Depends(get_database),
):
    """
    Approve a pending visit

    Only the owner of the visit can approve it
    """
    visits = get_visits_collection()

    try:
        visit = await visits.find_one({"_id": ObjectId(visit_id)})
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit ID"
        ) from exc

    if not visit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Visit not found"
        )

    # Check ownership (match user_id OR flat_id OR target_flat_ids)
    is_owner = visit["owner_id"] == current_user["user_id"]

    # If not direct match, check flat_id
    if not is_owner:
        resident = await get_owner_profile(current_user["user_id"], db)
        if resident:
            flat_id = resident.get("flat_id")
            if flat_id == visit["owner_id"] or flat_id in visit.get(
                "target_flat_ids", []
            ):
                is_owner = True

    if not is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )

    if visit["status"] != "pending":
        # Check if it's already approved to avoid error
        if visit["status"] == "approved":
            return map_visit_to_response(visit)

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Visit is {visit['status']}, cannot approve",
        )

    # Update visit
    await visits.update_one(
        {"_id": ObjectId(visit_id)},
        {
            "$set": {
                "status": "approved",
                "entry_time": get_utc_now(),
                "updated_at": get_utc_now(),
                "approved_at": get_utc_now(),
            }
        },
    )

    # Send SSE notification to guard
    await sse_manager.send_event(
        visit["guard_id"],
        "visit_approved",
        {
            "visit_id": visit_id,
            "visitor_name": visit["name_snapshot"],
            "approved_at": get_ist_now().isoformat(),
        },
    )

    # Fetch updated visit
    updated_visit = await visits.find_one({"_id": ObjectId(visit_id)})
    if updated_visit is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Visit not found",
        )

    return VisitResponse(
        id=str(updated_visit["_id"]),
        visitor_id=updated_visit.get("visitor_id"),
        name_snapshot=updated_visit["name_snapshot"],
        phone_snapshot=updated_visit.get("phone_snapshot"),
        photo_snapshot_url=updated_visit["photo_snapshot_url"],
        purpose=updated_visit["purpose"],
        owner_id=updated_visit["owner_id"],
        guard_id=updated_visit["guard_id"],
        entry_time=updated_visit.get("entry_time"),
        exit_time=updated_visit.get("exit_time"),
        status=updated_visit["status"],
        approved_at=updated_visit.get("approved_at"),
        qr_token=updated_visit.get("qr_token"),
        id_type=updated_visit.get("id_type"),
        id_number=updated_visit.get("id_number"),
        id_photo_url=updated_visit.get("id_photo_url"),
        vehicle_number=updated_visit.get("vehicle_number"),
        vehicle_type=updated_visit.get("vehicle_type"),
        created_at=updated_visit["created_at"],
    )


@router.patch("/{visit_id}/reject", response_model=VisitResponse)
async def reject_visit(
    visit_id: str,
    current_user: dict = Depends(get_current_owner),
    db=Depends(get_database),
):
    """
    Reject a pending visit

    Only the owner of the visit can reject it
    """
    visits = get_visits_collection()

    try:
        visit = await visits.find_one({"_id": ObjectId(visit_id)})
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit ID"
        ) from exc

    if not visit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Visit not found"
        )

    # Check ownership (match user_id OR flat_id)
    is_owner = visit["owner_id"] == current_user["user_id"]

    # If not direct match, check flat_id
    if not is_owner:
        resident = await get_owner_profile(current_user["user_id"], db)
        if resident and resident.get("flat_id") == visit["owner_id"]:
            is_owner = True

    if not is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
        )

    if visit["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Visit is {visit['status']}, cannot reject",
        )

    # Update visit
    await visits.update_one(
        {"_id": ObjectId(visit_id)},
        {"$set": {"status": "rejected", "updated_at": get_utc_now()}},
    )

    # Send SSE notification to guard
    await sse_manager.send_event(
        visit["guard_id"],
        "visit_rejected",
        {
            "visit_id": visit_id,
            "visitor_name": visit["name_snapshot"],
            "rejected_at": get_ist_now().isoformat(),
        },
    )

    # Fetch updated visit
    updated_visit = await visits.find_one({"_id": ObjectId(visit_id)})
    if updated_visit is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Visit not found",
        )

    return VisitResponse(
        id=str(updated_visit["_id"]),
        visitor_id=updated_visit.get("visitor_id"),
        name_snapshot=updated_visit["name_snapshot"],
        phone_snapshot=updated_visit.get("phone_snapshot"),
        photo_snapshot_url=updated_visit["photo_snapshot_url"],
        purpose=updated_visit["purpose"],
        owner_id=updated_visit["owner_id"],
        guard_id=updated_visit["guard_id"],
        entry_time=updated_visit.get("entry_time"),
        exit_time=updated_visit.get("exit_time"),
        status=updated_visit["status"],
        approved_at=updated_visit.get("approved_at"),
        qr_token=updated_visit.get("qr_token"),
        id_type=updated_visit.get("id_type"),
        id_number=updated_visit.get("id_number"),
        id_photo_url=updated_visit.get("id_photo_url"),
        vehicle_number=updated_visit.get("vehicle_number"),
        vehicle_type=updated_visit.get("vehicle_type"),
        created_at=updated_visit["created_at"],
    )


@router.get("/today", response_model=List[VisitResponse])
async def get_todays_visits(
    guard_id: Optional[str] = None,
    owner_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_database),
):
    """
    Get today's visits

    - Guards see all society visits for the day
    - Owners see visits for their property
    - Admins can filter by guard_id or owner_id

    Regular staff approvals live in the visitors collection, so a visits-only
    query would exclude approved regular visitors from Orbit's daily counts.
    """
    visits = get_visits_collection()
    visitors = get_visitors_collection()

    # Build query for today in IST
    # Get today start in IST and convert to UTC for MongoDB query
    today_start_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc).replace(tzinfo=None)
    query: dict[str, object] = {"created_at": {"$gte": today_start_utc}}

    # Apply filters based on role
    if current_user["role"] == "owner":
        query["owner_id"] = await get_owner_flat_id(current_user["user_id"], db)
    elif guard_id:
        query["guard_id"] = guard_id
    elif owner_id:
        query["owner_id"] = owner_id

    # Fetch visits
    cursor = visits.find(query).sort("created_at", -1)
    visit_list = await cursor.to_list(length=200)

    # Approved regular visitors are not stored in the visits collection.
    # Without this second query, Orbit's dashboard would miss active staff and
    # only show ad-hoc visit rows.
    # IMPORTANT: Apply the same date filter as for visits to ensure we only count
    # today's approved regular visitors, not all-time approved records.
    regular_query: dict[str, object] = {
        "visitor_type": "regular",
        "approval_status": {"$in": ["approved", "auto_approved"]},
        "is_active": True,
        # A guard-approved regular visitor now has a real visit document. Do
        # not emit the registration as a second, synthetic Today row.
        "checked_in_visit_id": {"$exists": False},
        "created_at": {"$gte": today_start_utc},
    }

    if current_user["role"] == "owner":
        owner_flat_id = await get_owner_flat_id(current_user["user_id"], db)
        regular_query["$or"] = [
            {"flat_id": owner_flat_id},
            {"assigned_owner_id": current_user["user_id"]},
            {"assigned_owner_id": ObjectId(current_user["user_id"])}
            if ObjectId.is_valid(current_user["user_id"])
            else {"assigned_owner_id": current_user["user_id"]},
        ]

    regular_cursor = visitors.find(regular_query).sort("created_at", -1)
    regular_list = await regular_cursor.to_list(length=200)

    today_population = [
        *[map_visit_to_response(v) for v in visit_list],
        *[map_regular_visitor_to_today_response(v) for v in regular_list],
    ]

    today_population.sort(
        key=lambda item: normalize_datetime(item.created_at, assume_utc=True),
        reverse=True,
    )

    return today_population


@router.patch("/{visit_id}/checkout", response_model=VisitResponse)
async def checkout_visit(
    visit_id: str,
    request: Optional[CheckoutVisitRequest] = None,
    _current_user: dict = Depends(get_current_guard),
):
    """
    Checkout a visit (set exit time)

    Guards can checkout any visit
    """
    visits = get_visits_collection()

    try:
        visit = await visits.find_one({"_id": ObjectId(visit_id)})
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit ID"
        ) from exc

    if not visit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Visit not found"
        )

    if not visit.get("entry_time"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visit has not been checked in",
        )

    if visit.get("exit_time"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Visit already checked out"
        )

    checkout_fields: dict[str, datetime | str] = {}
    if visit.get("category") == "supervisor":
        exit_reason = (request.exit_reason or "").strip() if request else ""
        if not exit_reason:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An exit reason is required for supervisors",
            )
        checkout_fields["exit_reason"] = exit_reason

    # Match the active state so the first checkout keeps its original time and reason.
    checkout_time = get_utc_now()
    checkout_fields.update(exit_time=checkout_time, updated_at=checkout_time)
    updated_visit = await visits.find_one_and_update(
        {"_id": ObjectId(visit_id), "entry_time": {"$ne": None}, "exit_time": None},
        {"$set": checkout_fields},
        return_document=ReturnDocument.AFTER,
    )

    if updated_visit is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Visit was already checked out",
        )

    return map_visit_to_response(updated_visit)


@router.delete("/{visit_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_visit(visit_id: str, current_user: dict = Depends(get_current_guard)):
    """
    Delete/Cancel a pending visit request

    Only the guard who created it can delete it, and only if it's still pending
    """
    visits = get_visits_collection()

    try:
        visit = await visits.find_one({"_id": ObjectId(visit_id)})
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit ID"
        ) from exc

    if not visit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Visit not found"
        )

    # Check ownership (guard who created it)
    if visit["guard_id"] != current_user["user_id"] and current_user["role"] != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Only the creator can cancel this request.",
        )

    if visit["status"] != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel a visit that is not pending",
        )

    # Delete visit
    await visits.delete_one({"_id": ObjectId(visit_id)})

    # Notify owner that request was cancelled (optional, but good UX)
    # We can use a new event type or just let the pending list update
    await sse_manager.send_event(
        visit["owner_id"],
        "visit_cancelled",
        {"visit_id": visit_id, "visitor_name": visit["name_snapshot"]},
    )

    return None


# ===== GET ENDPOINTS FOR HORIZON DASHBOARD =====


@router.get("/notifications", response_model=List[dict])
async def get_notifications(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get notifications for the current owner based on recent activity
    """
    visits_collection = get_visits_collection()

    # Get owner's flat_id
    user_id = current_user.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return []
    resident = await get_owner_profile(user_id, db)
    if not resident:
        return []

    flat_id = resident.get("flat_id")
    if not flat_id:
        return []

    # Fetch recent visits (last 50) where specifically for this flat or broadcast to this flat
    cursor = (
        visits_collection.find(
            {
                "$or": [{"owner_id": flat_id}, {"target_flat_ids": flat_id}],
                "status": {"$in": ["approved", "rejected", "auto_approved"]},
            }
        )
        .sort("updated_at", -1)
        .limit(50)
    )

    visits = await cursor.to_list(length=50)

    notifications = []
    for visit in visits:
        # Determine type and message based on status
        notif_type = "general"
        title = "Visit Update"
        message = f"Update for {visit['name_snapshot']}"

        if visit["status"] == "approved":
            notif_type = "approval"
            title = "Visitor Approved"
            message = f"{visit['name_snapshot']} has been approved for entry."
        elif visit["status"] == "rejected":
            notif_type = "rejection"
            title = "Visitor Rejected"
            message = f"Entry denied for {visit['name_snapshot']}."
        elif visit["status"] == "auto_approved":
            notif_type = "qr"
            title = "QR Code Used"
            message = f"{visit['name_snapshot']} entered using QR code."

        # Calculate relative time - normalize both to aware UTC for safe subtraction
        updated_at = visit.get("updated_at", visit["created_at"])
        updated_at_aware = normalize_datetime(updated_at, assume_utc=True)
        now_aware = get_ist_now().astimezone(timezone.utc)
        diff = now_aware - updated_at_aware

        if diff.days > 0:
            timestamp = f"{diff.days}d ago"
        elif diff.seconds >= 3600:
            timestamp = f"{diff.seconds // 3600}h ago"
        elif diff.seconds >= 60:
            timestamp = f"{diff.seconds // 60}m ago"
        else:
            timestamp = "Just now"

        is_broadcast = visit.get("is_all_flats") or (
            visit.get("target_flat_ids") and len(visit["target_flat_ids"]) > 1
        )

        notifications.append(
            serialize_notification(
                {
                    "_id": str(visit["_id"]),
                    "type": notif_type,
                    "title": title,
                    "message": message,
                    "body": message,
                    "text": message,
                    "created_at": timestamp,
                    "is_read": True,
                    "data": {
                        "visit_id": str(visit["_id"]),
                        "is_broadcast": is_broadcast,
                    },
                }
            )
        )

    return notifications


@router.get("/pending", response_model=List[VisitResponse])
async def get_pending_visits(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get all pending visits for the current owner
    Used by Horizon approvals page
    """
    visits_collection = get_visits_collection()

    # Look up owner's flat_id from database (JWT doesn't have it)
    user_id = current_user.get("user_id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id missing from JWT",
        )

    resident = await get_owner_profile(user_id, db)

    if not resident:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Owner not found with user_id: {user_id}",
        )

    flat_id = resident.get("flat_id")
    if not flat_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Owner {resident.get('name')} missing flat_id",
        )

    visits = (
        await visits_collection.find(
            {
                "$or": [{"owner_id": flat_id}, {"target_flat_ids": flat_id}],
                "status": "pending",
            }
        )
        .sort("created_at", -1)
        .to_list(length=100)
    )

    return [map_visit_to_response(visit) for visit in visits]


@router.get("/history", response_model=List[VisitResponse])
async def get_history_visits(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """Get completed approval decisions for visits that target the owner's flat."""
    visits_collection = get_visits_collection()
    user_id = current_user.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id missing from JWT",
        )
    flat_id = await get_owner_flat_id(user_id, db)

    query = {
        "$or": [{"owner_id": flat_id}, {"target_flat_ids": flat_id}],
        "status": {"$in": ["approved", "auto_approved", "rejected"]},
    }

    visits = []
    async for visit in visits_collection.find(query).sort("created_at", -1).limit(1000):
        visits.append(map_visit_to_response(visit))
    return visits


@router.get("/history/guard", response_model=List[VisitResponse])
async def get_guard_visit_history(
    limit: int = Query(1000, ge=1, le=5000),
    _current_user: dict = Depends(get_current_guard),
):
    """
    Society-wide visit history for the guard app.

    Guards need past visits to autofill a returning visitor's details, but
    /visits/history is owner-scoped (owner role + owner's flat_id), so it is
    unusable from Orbit. This returns the most recent visits across all flats,
    collapsed to one entry per person so a frequent visitor yields a single
    autofill match instead of one row per visit.
    """
    visits_collection = get_visits_collection()

    seen: set[tuple[str, str]] = set()
    results: List[VisitResponse] = []

    # Scan a bounded window: repeat visitors collapse, so read more documents
    # than the requested limit without letting a large collection run away.
    scan_limit = min(max(limit * 5, 2000), 20000)

    cursor = visits_collection.find({}).sort("created_at", -1).limit(scan_limit)
    async for visit in cursor:
        name = visit.get("name_snapshot")
        if not isinstance(name, str) or not name.strip():
            # Legacy/partial documents cannot be mapped or matched on.
            continue

        phone = visit.get("phone_snapshot") or ""
        identity = (name.strip().casefold(), str(phone).strip())
        if identity in seen:
            continue
        seen.add(identity)

        try:
            results.append(map_visit_to_response(visit))
        except (KeyError, TypeError, ValidationError):
            # Historical documents can be missing required fields (e.g. a null
            # owner_id). Skip them instead of failing the whole lookup.
            continue

        if len(results) >= limit:
            break

    return results


async def get_owner_flat_id(user_id: str, db) -> str:
    """Helper to get flat_id for an owner"""
    resident = await get_owner_profile(user_id, db)
    if not resident or not resident.get("flat_id"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Owner not found or missing flat_id",
        )
    return resident["flat_id"]


async def enrich_visit_with_guard_info(visit: dict, db) -> dict:
    """Add guard name to visit data for timeline view"""
    if visit.get("guard_id"):
        try:
            guard = await db.users.find_one({"_id": ObjectId(visit["guard_id"])})
            visit["guard_name"] = (
                guard.get("name", "Unknown Guard") if guard else "Unknown Guard"
            )
        except (InvalidId, TypeError, ValueError):
            visit["guard_name"] = "Unknown Guard"
    else:
        visit["guard_name"] = "Unknown Guard"
    return visit


@router.get("/pending/count")
async def get_pending_count(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get count of pending visits for the current owner
    Used by Horizon dashboard stats
    """
    visits_collection = get_visits_collection()
    flat_id = await get_owner_flat_id(current_user["user_id"], db)

    count = await visits_collection.count_documents(
        {
            "$or": [{"owner_id": flat_id}, {"target_flat_ids": flat_id}],
            "status": "pending",
        }
    )

    return {"count": count}


@router.get("/today/count")
async def get_today_count(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get count of today's visits for the current owner
    Used by Horizon dashboard stats
    """
    visits_collection = get_visits_collection()
    flat_id = await get_owner_flat_id(current_user["user_id"], db)

    # Get start of today (midnight) in IST and convert to UTC
    today_start_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc).replace(tzinfo=None)

    count = await visits_collection.count_documents(
        {"owner_id": flat_id, "created_at": {"$gte": today_start_utc}}
    )

    return {"count": count}


@router.get("/recent")
async def get_recent_activity(
    limit: int = 10,
    current_user: dict = Depends(get_current_owner),
    db=Depends(get_database),
):
    """
    Get recent visits for the current owner
    Used by Horizon dashboard recent activity
    """
    visits_collection = get_visits_collection()
    visitors_collection = get_visitors_collection()
    flat_id = await get_owner_flat_id(current_user["user_id"], db)
    user_id = current_user["user_id"]
    now = get_ist_now()

    # 1. Recent visits (Ad-hoc)
    visits_task = (
        visits_collection.find({"owner_id": flat_id})
        .sort("created_at", -1)
        .limit(limit)
        .to_list(length=limit)
    )

    owner_ids = [user_id, str(user_id)]
    if ObjectId.is_valid(user_id):
        owner_ids.append(ObjectId(user_id))

    # 2. Recent regular visitors assigned to this owner
    visitors_task = (
        visitors_collection.find(
            {"assigned_owner_id": {"$in": owner_ids}, "visitor_type": "regular"}
        )
        .sort("created_at", -1)
        .limit(limit)
        .to_list(length=limit)
    )

    import asyncio

    visits, visitors = await asyncio.gather(visits_task, visitors_task)

    # Unified results
    merged = []

    for v in visits or []:
        merged.append(
            {
                "id": str(v.get("_id", "unknown")),
                "_id": str(v.get("_id", "unknown")),
                "visitor_id": v.get("visitor_id"),
                "name_snapshot": v.get("name_snapshot", "Unknown"),
                "phone_snapshot": v.get("phone_snapshot"),
                "photo_snapshot_url": to_delivery_url(v.get("photo_snapshot_url")),
                "purpose": v.get("purpose", "Visit"),
                "owner_id": v.get("owner_id", flat_id),
                "guard_id": v.get("guard_id", "system"),
                "status": normalize_approval_status(v.get("status"), "pending"),
                "approval_status": normalize_approval_status(v.get("status"), "pending"),
                "created_at": v.get("created_at") or now,
                "is_regular": False,
            }
        )

    for r in visitors or []:
        # Map regular visitor to visit format for the card
        merged.append(
            {
                "id": str(r.get("_id", "unknown")),
                "_id": str(r.get("_id", "unknown")),
                "visitor_id": str(r.get("_id", "unknown")),
                "name_snapshot": r.get("name", "Unknown"),
                "phone_snapshot": r.get("phone"),
                "photo_snapshot_url": to_delivery_url(r.get("photo_url")),
                "purpose": f"Staff Registration: {r.get('category_label') or r.get('category') or 'Staff'}",
                "owner_id": flat_id,
                "guard_id": str(r.get("created_by", "system")),
                "status": normalize_approval_status(r.get("approval_status"), "pending"),
                "approval_status": normalize_approval_status(r.get("approval_status"), "pending"),
                "created_at": r.get("created_at") or now,
                "is_regular": True,
            }
        )

    # Sort by created_at descending and limit
    # CRITICAL: Ensure we are sorting by datetime objects, fallback to now if missing
    def get_sort_key(x):
        ts = x.get("created_at")
        if isinstance(ts, datetime):
            return ts
        return now

    merged.sort(key=get_sort_key, reverse=True)
    return merged[:limit]


@router.get("/stats/summary")
async def get_dashboard_stats(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get summary statistics for the dashboard
    Returns counts for Today, Pending, Approved Today, and Active QR
    """
    visits_collection = get_visits_collection()
    temp_qr_collection = get_temporary_qr_collection()
    flat_id = await get_owner_flat_id(current_user["user_id"], db)

    # Time ranges
    today_start_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc).replace(tzinfo=None)
    now = get_utc_now()

    # Unified metrics (Ad-hoc + Staff)
    visitors_collection = get_visitors_collection()
    curr_uid = current_user["user_id"]
    owner_id_candidates = [curr_uid, str(curr_uid)]
    if ObjectId.is_valid(curr_uid):
        owner_id_candidates.append(ObjectId(curr_uid))

    # 1. Today's Arrivals (Ad-hoc + Staff created today)
    today_count_visits = await visits_collection.count_documents(
        {"owner_id": flat_id, "created_at": {"$gte": today_start_utc}}
    )
    today_count_staff = await visitors_collection.count_documents(
        {
            "assigned_owner_id": {"$in": owner_id_candidates},
            "visitor_type": "regular",
            "created_at": {"$gte": today_start_utc},
        }
    )
    total_today = today_count_visits + today_count_staff

    # 2. Pending Approvals (Total: Ad-hoc + Staff)
    pending_count = await visits_collection.count_documents(
        {
            "$or": [{"owner_id": flat_id}, {"target_flat_ids": flat_id}],
            "status": "pending",
        }
    )

    pending_staff_count = await visitors_collection.count_documents(
        {
            "$or": [
                {"assigned_owner_id": {"$in": owner_id_candidates}},
                {"is_all_flats": True, "valid_flats": flat_id},
            ],
            "visitor_type": "regular",
            "approval_status": "pending",
        }
    )
    total_pending = pending_count + pending_staff_count

    # 3. Approved Today (Status approved/auto_approved and created today)
    approved_visits_count = await visits_collection.count_documents(
        {
            "owner_id": flat_id,
            "status": {"$in": ["approved", "auto_approved"]},
            "created_at": {"$gte": today_start_utc},
        }
    )
    # NOTE: Staff approved today (We check both approval_status and recent creation or activity)
    # Since we don't have an 'approved_at' field yet, we use updated_at if it exists or today's creation
    # or just anyone who is active and created today
    approved_staff_count = await visitors_collection.count_documents(
        {
            "assigned_owner_id": {"$in": owner_id_candidates},
            "approval_status": "approved",
            "created_at": {"$gte": today_start_utc},
        }
    )
    total_approved = approved_visits_count + approved_staff_count

    # 4. Active QR Codes (Temporary QRs + Active Staff QRs)
    active_temp_qr_count = await temp_qr_collection.count_documents(
        {"owner_id": flat_id, "expires_at": {"$gt": now}, "used_at": None}
    )
    # All active staff have permanent QRs
    active_staff_count = await visitors_collection.count_documents(
        {
            "assigned_owner_id": {"$in": owner_id_candidates},
            "is_active": True,
            "visitor_type": "regular",
        }
    )
    total_active_qrs = active_temp_qr_count + active_staff_count

    return {
        "today_count": total_today,
        "pending_count": total_pending,
        "pending_adhoc_count": pending_count,
        "pending_staff_count": pending_staff_count,
        "approved_count": total_approved,
        "active_qr_count": total_active_qrs,
    }


@router.get("/dashboard/stats")
async def get_guard_dashboard_stats(
    current_user: dict = Depends(get_current_guard), db=Depends(get_database)
):
    """Get Orbit dashboard stats from live MongoDB data.

    Today's metrics are date-filtered to the current IST calendar day.
    All-time metrics intentionally have no date filter.
    """
    visits_collection = get_visits_collection()
    visitors_collection = get_visitors_collection()

    today_start_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_ist.astimezone(timezone.utc).replace(tzinfo=None)

    pending_visit_count = await visits_collection.count_documents({"status": "pending"})
    pending_staff_count = await visitors_collection.count_documents(
        {"visitor_type": "regular", "approval_status": "pending", "is_active": True}
    )

    today_visit_count = await visits_collection.count_documents(
        {"created_at": {"$gte": today_start_utc}}
    )
    today_staff_count = await visitors_collection.count_documents(
        {
            "visitor_type": "regular",
            "approval_status": {"$in": ["approved", "auto_approved"]},
            "is_active": True,
            "checked_in_visit_id": {"$exists": False},
            "created_at": {"$gte": today_start_utc},
        }
    )

    # Active Now is the current-day visit lifecycle, not every legacy record
    # which predates exit_time. The guard's Today view uses this same boundary.
    active_now_count = await visits_collection.count_documents(
        {
            "created_at": {"$gte": today_start_utc},
            "entry_time": {"$ne": None},
            "exit_time": None,
        }
    )

    approved_regular_visitors = await visitors_collection.find(
        {
            "visitor_type": "regular",
            "approval_status": {"$in": ["approved", "auto_approved"]},
            "is_active": True,
        }
    ).to_list(length=1000)

    total_guest_count = 0
    total_staff_count = 0
    for visitor in approved_regular_visitors:
        if classify_regular_visitor_record(visitor) == "guest":
            total_guest_count += 1
        else:
            total_staff_count += 1

    return {
        "pending_actions_count": pending_visit_count + pending_staff_count,
        "pending_visit_count": pending_visit_count,
        "pending_staff_count": pending_staff_count,
        "today_visits_count": today_visit_count + today_staff_count,
        "today_visit_count": today_visit_count,
        "today_staff_count": today_staff_count,
        "active_now_count": active_now_count,
        "total_guest_count": total_guest_count,
        "total_staff_count": total_staff_count,
    }


@router.get("/stats/weekly")
async def get_weekly_stats(
    current_user: dict = Depends(get_current_owner), db=Depends(get_database)
):
    """
    Get weekly visitor statistics for the current owner
    Used by Horizon dashboard weekly activity chart
    Returns visitor counts for the last 7 days (IST-aware daily boundaries)
    """
    visits_collection = get_visits_collection()
    flat_id = await get_owner_flat_id(current_user["user_id"], db)

    # Get last 7 days using IST midnight for daily boundaries
    # This ensures Indian users see correct daily aggregation (midnight in IST, not UTC)
    today_ist = get_ist_now().replace(hour=0, minute=0, second=0, microsecond=0)
    week_ago_ist = today_ist - timedelta(days=6)
    
    # Convert IST boundaries to UTC for MongoDB query (which stores UTC)
    week_ago_utc = week_ago_ist.astimezone(timezone.utc)

    # Aggregate by day in IST timezone
    pipeline = [
        {
            "$match": {
                "owner_id": flat_id,
                "created_at": {"$gte": week_ago_utc},
            }
        },
        {
            "$group": {
                # Group by date string in IST - convert UTC to IST, then format as date
                "_id": {
                    "$dateToString": {
                        "format": "%Y-%m-%d",
                        "date": "$created_at",
                        "timezone": "Asia/Kolkata"  # Convert to IST for grouping
                    }
                },
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"_id": 1}},
    ]

    results = await visits_collection.aggregate(pipeline).to_list(length=7)

    # Create a map of date -> count
    counts_by_date = {result["_id"]: result["count"] for result in results}

    # Fill in missing days with 0 - use IST dates
    weekly_data = []
    for i in range(7):
        date_ist = week_ago_ist + timedelta(days=i)
        date_str = date_ist.strftime("%Y-%m-%d")
        day_name = date_ist.strftime("%a")  # Mon, Tue, etc.

        weekly_data.append(
            {
                "day": day_name,
                "date": date_str,
                "count": counts_by_date.get(date_str, 0),
            }
        )

    return {"weekly_stats": weekly_data}


@router.get("/{visit_id}")
async def get_visit_details(
    visit_id: str,
    current_user: dict = Depends(get_current_user),
    db=Depends(get_database),
):
    """
    Get detailed information for a single visit including guard name
    Guards can view visits they created; owners can view visits for their property
    """
    visits_collection = get_visits_collection()

    try:
        visit = await visits_collection.find_one({"_id": ObjectId(visit_id)})
    except InvalidId as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit ID"
        ) from exc

    if not visit:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Visit not found"
        )

    # Guards can only view visits they created
    if current_user["role"] == "guard":
        if visit["guard_id"] != current_user["user_id"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
            )
    elif current_user["role"] == "owner":
        flat_id = await get_owner_flat_id(current_user["user_id"], db)
        target_flat_ids = visit.get("target_flat_ids", [])
        if visit["owner_id"] != flat_id and flat_id not in target_flat_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Access denied"
            )

    # Enrich with guard name
    visit = await enrich_visit_with_guard_info(visit, db)

    entry_time = visit.get("entry_time")
    exit_time = visit.get("exit_time")
    updated_at = visit.get("updated_at")
    approved_at = visit.get("approved_at") or updated_at

    return {
        "id": str(visit["_id"]),
        "visitor_id": visit.get("visitor_id"),
        "category": visit.get("category"),
        "name_snapshot": visit["name_snapshot"],
        "phone_snapshot": visit.get("phone_snapshot"),
        "photo_snapshot_url": to_delivery_url(visit["photo_snapshot_url"]),
        "purpose": visit["purpose"],
        "owner_id": visit["owner_id"],
        "guard_id": visit["guard_id"],
        "guard_name": visit.get("guard_name", "Unknown Guard"),
        "entry_time": entry_time.isoformat() if isinstance(entry_time, datetime) else None,
        "exit_time": exit_time.isoformat() if isinstance(exit_time, datetime) else None,
        "exit_reason": visit.get("exit_reason"),
        "status": visit["status"],
        "qr_token": visit.get("qr_token"),
        "id_type": visit.get("id_type"),
        "id_number": visit.get("id_number"),
        "id_photo_url": to_delivery_url(visit.get("id_photo_url")),
        "vehicle_number": visit.get("vehicle_number"),
        "vehicle_type": visit.get("vehicle_type"),
        "approved_at": approved_at.isoformat() if isinstance(approved_at, datetime) else None,
        "created_at": visit["created_at"].isoformat(),
        "updated_at": updated_at.isoformat()
        if isinstance(updated_at, datetime)
        else visit["created_at"].isoformat(),
    }
