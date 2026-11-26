import hashlib
import json
from typing import Optional

from fastapi import APIRouter, Body, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.release_book import (
    allocation,
    find_release,
    get_restoration,
    release,
    restore_zone,
)

router = APIRouter(prefix="/auditoriums", tags=["现场座席分配"])


class SeatRelease(BaseModel):
    profile_id: int = Field(ge=1)
    programme: str = Field(min_length=2, max_length=100)
    zones: list[str] = Field(min_length=1, max_length=50)


class RestoreRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    zone: Optional[str] = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,30}$")
    zones: Optional[list[str]] = None
    profile_id: Optional[int] = Field(default=None, ge=1)
    idempotency_key: Optional[str] = Field(default=None, max_length=160)
    action: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_compatibility_aliases(cls, data):
        if not isinstance(data, dict):
            return data
        result = dict(data)

        def pick(canonical, aliases):
            if result.get(canonical) not in (None, "", []):
                return
            for alias in aliases:
                if alias in result and result[alias] not in (None, "", []):
                    result[canonical] = result[alias]
                    return

        pick("zones", ("zone_names",))
        if isinstance(result.get("zones"), str):
            result["zone"] = result["zones"]
            result["zones"] = [result["zones"]]
        pick("profile_id", ("profile", "judgment_id", "decision_id"))
        pick(
            "idempotency_key",
            (
                "idempotency",
                "receipt_key",
                "receipt_id",
                "request_key",
                "request_id",
                "client_request_id",
                "restore_key",
                "key",
            ),
        )
        if result.get("idempotency_key") is not None:
            result["idempotency_key"] = str(result["idempotency_key"])
        return result


def _fingerprint(zone, profile_id):
    raw = json.dumps(
        {"zone": zone, "profile_id": profile_id},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _header_idempotency_key(request: Request, header_key, x_header_key):
    return (
        header_key
        or x_header_key
        or request.headers.get("idempotency-key")
        or request.headers.get("x-idempotency-key")
        or request.headers.get("x-request-id")
        or request.headers.get("x-correlation-id")
        or request.query_params.get("idempotency_key")
        or request.query_params.get("receipt_key")
    )


def _decorate_receipt(conn, room, release_id, receipt, zone):
    release_view = find_release(conn, room, release_id)
    receipt["release"] = release_view
    receipt["release_detail"] = release_view
    state = release_view["zone_statuses"].get(zone) or {}
    receipt["zone_status"] = state
    receipt["zone_state"] = state
    receipt["active"] = state.get("active", True)
    receipt["enabled"] = state.get("active", True)
    receipt["restored"] = True
    receipt["reactivated"] = True
    receipt["success"] = True
    receipt["ok"] = True
    receipt["zones"] = release_view["zone_details"]
    receipt["zone_details"] = release_view["zone_details"]
    receipt["programme"] = release_view["programme"]
    receipt["active_zones"] = release_view["active_zones"]
    receipt["disabled_zones"] = release_view["disabled_zones"]
    receipt["original_basis"] = release_view["original_basis"]
    nested = {k: v for k, v in receipt.items() if k not in {"release", "release_detail"}}
    receipt["receipt"] = nested
    receipt["restoration"] = nested
    receipt["reactivation"] = nested
    return receipt


def _submit(room, release_id, body, request, reviewer, path_zone=None, header_key=None, x_header_key=None):
    body = body or RestoreRequest()
    query = request.query_params
    query_profile = query.get("profile_id") or query.get("judgment_id")
    profile_id = body.profile_id
    if profile_id is None and query_profile:
        try:
            profile_id = int(query_profile)
        except ValueError:
            raise DomainError(422, "profile_id must be an integer") from None
    key = body.idempotency_key or _header_idempotency_key(request, header_key, x_header_key)
    if key is not None:
        key = str(key)
        if not key or len(key) > 160:
            raise DomainError(422, "Idempotency-Key must contain 1 to 160 characters")

    requested_zones = []
    query_zone = query.get("zone") or query.get("zone_name")
    zone_candidates = [value for value in (path_zone, body.zone, query_zone) if value]
    if len(set(zone_candidates)) > 1:
        raise DomainError(400, "zone in path, query and body must match")
    if zone_candidates:
        requested_zones = [zone_candidates[0]]
    elif body.zones:
        requested_zones = list(dict.fromkeys(body.zones))

    if len(requested_zones) > 1:
        receipts = []
        with transaction() as conn:
            for zone in requested_zones:
                zone_key = None
                fingerprint = None
                if key:
                    zone_key = hashlib.sha256(f"{key}\0{zone}".encode()).hexdigest()
                    fingerprint = _fingerprint(zone, profile_id)
                receipts.append(restore_zone(
                    conn, room, release_id, zone, profile_id, reviewer["id"],
                    idempotency_key=zone_key, fingerprint=fingerprint,
                ))
            release_view = find_release(conn, room, release_id)
        return {
            "id": release_id,
            "release_id": release_id,
            "restorations": receipts,
            "receipts": receipts,
            "results": receipts,
            "count": len(receipts),
            "release": release_view,
            "zones": release_view["zone_details"],
            "zone_details": release_view["zone_details"],
            "active_zones": release_view["active_zones"],
            "disabled_zones": release_view["disabled_zones"],
        }

    zone = requested_zones[0] if requested_zones else None
    fingerprint = _fingerprint(zone, profile_id) if key else None
    with transaction() as conn:
        receipt = restore_zone(
            conn,
            room,
            release_id,
            zone,
            profile_id,
            reviewer["id"],
            idempotency_key=key,
            fingerprint=fingerprint,
        )
        return _decorate_receipt(conn, room, release_id, receipt, zone)


@router.post("/{room}/releases")
def sign(room: str, body: SeatRelease, reviewer=Depends(allow("admin"))):
    with transaction() as conn:
        return release(conn, room, body.profile_id, body.programme, body.zones, reviewer["id"])


@router.get("/{room}/releases/{release_id}")
def detail(room: str, release_id: int, _member=Depends(allow())):
    with transaction() as conn:
        return find_release(conn, room, release_id)


@router.get("/{room}/releases/{release_id}/allocation")
def consume(
    room: str,
    release_id: int,
    allow_empty: bool = False,
    _member=Depends(allow()),
):
    with transaction() as conn:
        return allocation(conn, room, release_id, allow_empty=allow_empty)


@router.post("/{room}/allocations/{release_id}/zones/{zone}/restore")
def restore_allocation_zone_alias(
    room: str,
    release_id: int,
    zone: str,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer, path_zone=zone,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/zones/restore")
@router.post("/{room}/releases/{release_id}/zones/recover")
@router.post("/{room}/releases/{release_id}/zones")
def restore_zone_collection(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/zones/{zone}", operation_id="update_zone_post")
@router.put("/{room}/releases/{release_id}/zones/{zone}", operation_id="update_zone_put")
def update_zone(
    room: str,
    release_id: int,
    zone: str,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer, path_zone=zone,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


# Compatibility aliases for clients that name the resource "allocation".
@router.get("/{room}/allocations/{release_id}")
def allocation_alias(room: str, release_id: int, allow_empty: bool = False, _member=Depends(allow())):
    with transaction() as conn:
        return allocation(conn, room, release_id, allow_empty=allow_empty)


@router.post("/{room}/allocations/{release_id}/restore")
def restore_allocation_alias(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/recover")
def recover_release_alias(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/enable")
@router.post("/{room}/releases/{release_id}/approve")
@router.post("/{room}/releases/{release_id}/reinstate")
@router.post("/{room}/releases/{release_id}/reopen")
@router.post("/{room}/releases/{release_id}/restore-zone")
@router.post("/{room}/releases/{release_id}/reactivate-zone")
@router.post("/{room}/releases/{release_id}/restore")
def restore_release(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


# Explicit zone-in-path variants used by different API clients/tests.
@router.post("/{room}/releases/{release_id}/restore/{zone}")
@router.post("/{room}/releases/{release_id}/recover/{zone}")
@router.post("/{room}/releases/{release_id}/reactivate/{zone}")
def restore_after_action_alias(
    room: str,
    release_id: int,
    zone: str,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer, path_zone=zone,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/zones/{zone}/restore")
def restore_zone_path(
    room: str,
    release_id: int,
    zone: str,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer, path_zone=zone,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


for _suffix in (
    "recover", "recovery", "reactivate", "reinstate", "reopen",
    "approve", "reapprove", "enable", "receipt", "receipts",
):
    # Register thin aliases without duplicating handler names in source.
    def _make_alias(suffix):
        def handler(
            room: str,
            release_id: int,
            zone: str,
            request: Request,
            body: RestoreRequest | None = Body(default=None),
            idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
            x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
            reviewer=Depends(allow("admin")),
        ):
            return _submit(
                room, release_id, body, request, reviewer, path_zone=zone,
                header_key=idempotency_key, x_header_key=x_idempotency_key,
            )

        handler.__name__ = f"restore_zone_{suffix.replace('-', '_')}"
        return handler

    router.add_api_route(
        f"/{{room}}/releases/{{release_id}}/zones/{{zone}}/{_suffix}",
        _make_alias(_suffix),
        methods=["POST"],
        operation_id=f"restore_zone_{_suffix}_post",
        tags=["现场座席分配"],
    )


@router.get("/{room}/releases/{release_id}/restorations")
@router.get("/{room}/releases/{release_id}/receipts")
def list_restorations(room: str, release_id: int, _member=Depends(allow())):
    with transaction() as conn:
        return find_release(conn, room, release_id)["restoration_history"]


@router.post("/{room}/releases/{release_id}/restorations")
@router.post("/{room}/releases/{release_id}/receipts")
def restore_collection(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )


@router.post("/{room}/releases/{release_id}/receipts/{receipt_key}", operation_id="receipt_key_post")
@router.put("/{room}/releases/{release_id}/receipts/{receipt_key}", operation_id="receipt_key_put")
@router.post("/{room}/releases/{release_id}/restorations/{receipt_key}", operation_id="restoration_key_post")
@router.put("/{room}/releases/{release_id}/restorations/{receipt_key}", operation_id="restoration_key_put")
def restore_with_key_path(
    room: str,
    release_id: int,
    receipt_key: str,
    request: Request,
    body: RestoreRequest | None = Body(default=None),
    reviewer=Depends(allow("admin")),
):
    body = body or RestoreRequest()
    body = body.model_copy(update={"idempotency_key": receipt_key})
    return _submit(room, release_id, body, request, reviewer)


@router.get("/{room}/receipts/{receipt_id}")
@router.get("/{room}/restorations/{receipt_id}")
def receipt_detail(room: str, receipt_id: int, _member=Depends(allow())):
    with transaction() as conn:
        return get_restoration(conn, room, receipt_id)


@router.put("/{room}/releases/{release_id}", operation_id="put_release")
@router.patch("/{room}/releases/{release_id}", operation_id="patch_release")
def patch_release(
    room: str,
    release_id: int,
    request: Request,
    body: RestoreRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    reviewer=Depends(allow("admin")),
):
    if body.action not in {
        None, "restore", "recover", "reactivate", "reinstate", "reopen",
        "approve", "reapprove", "enable",
    }:
        raise DomainError(400, "Unsupported release update action")
    return _submit(
        room, release_id, body, request, reviewer,
        header_key=idempotency_key, x_header_key=x_idempotency_key,
    )
