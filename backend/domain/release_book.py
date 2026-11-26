from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.entitlements import (
    ensure_profile_zone_current,
    profile_reference_cursor,
    profile_zone_judgment,
)
from domain.profiles import get_profile
from domain.readings import latest_reference_id, latest_spot_id
from domain.rooms import overview


def release(conn, room, profile_id, programme, zones, reviewer):
    # Imported here to keep the historical public function name stable.
    from domain.entitlements import approve_zones

    revision, seats, _contexts = approve_zones(conn, room, profile_id, zones)
    return conn.execute(
        """INSERT INTO seat_releases(room_code,revision,profile_id,reviewer,programme,zones)
           VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
        (room, revision, profile_id, reviewer, programme, Jsonb(seats)),
    ).fetchone()


def _release_row(conn, room, release_id):
    return conn.execute(
        """SELECT sr.*, lp.last_reading, lp.report,
                  lp.last_reference_reading AS profile_reference_reading_id,
                  lp.report AS profile_report
           FROM seat_releases sr
           JOIN loop_profiles lp ON sr.profile_id=lp.id
           WHERE sr.id=%s AND sr.room_code=%s""",
        (release_id, room),
    ).fetchone()


def find_release(conn, room, release_id):
    row = _release_row(conn, room, release_id)
    if row is None:
        raise DomainError(404, "Allocation release not found")

    active_revision = overview(conn, room)["active_revision"]
    restorations = restoration_history(conn, release_id)
    original_zones = list(row["zones"] or [])
    states = zone_states(conn, room, active_revision, row, restorations)
    active_names = [name for name, state in states.items() if state["active"]]
    disabled_names = [name for name, state in states.items() if not state["active"]]
    revision_current = row["revision"] == active_revision

    row["revision_current"] = revision_current
    row["layout_current"] = revision_current
    row["obsolete"] = not revision_current
    row["expired"] = not revision_current
    row["superseded"] = not revision_current
    # Historical meaning: every originally signed zone is still current.
    row["current"] = not disabled_names
    row["all_zones_current"] = not disabled_names
    row["active"] = bool(active_names)
    row["allocatable"] = bool(active_names)
    row["status"] = _overall_status(revision_current, active_names, disabled_names)
    row["lifecycle"] = row["status"]
    row["currency"] = "current" if not disabled_names and revision_current else (
        "obsolete" if not revision_current else "stale"
    )
    row["active_revision"] = active_revision
    row["zone_states"] = list(states.values())
    row["zone_details"] = list(states.values())
    row["zone_statuses"] = states
    # Detail clients receive status-enriched zone rows; the immutable signed
    # JSON remains available as original_zones/original_basis and in the DB.
    row["zones"] = [states[entry["zone"]] for entry in original_zones]
    row["active_zones"] = active_names
    row["enabled_zones"] = active_names
    row["available_zones"] = active_names
    row["eligible_zone_names"] = active_names
    row["disabled_zones"] = disabled_names
    row["deactivated_zones"] = disabled_names
    row["inactive_zones"] = disabled_names
    row["invalid_zones"] = disabled_names
    row["invalidated_zones"] = disabled_names
    row["revoked_zones"] = disabled_names
    row["stopped_zones"] = disabled_names
    row["stale_zones"] = disabled_names
    row["suspended_zones"] = disabled_names
    row["ineligible_zones"] = disabled_names
    row["valid_zones"] = active_names
    row["current_zones"] = active_names
    row["restored_zones"] = active_names
    row["reactivated_zones"] = active_names
    row["allocatable_zone_names"] = active_names
    row["restorations"] = restorations
    row["restoration_history"] = restorations
    row["original_zones"] = original_zones
    row["original_basis"] = {
        "release_id": row["id"],
        "profile_id": row["profile_id"],
        "revision": row["revision"],
        "reviewer": row["reviewer"],
        "programme": row["programme"],
        "zones": original_zones,
        "released_at": row["released_at"],
    }
    return row


def _overall_status(revision_current, active_names, disabled_names):
    if not revision_current:
        return "layout_changed"
    if not disabled_names:
        return "active"
    if not active_names:
        return "disabled"
    return "partially_disabled"


def restoration_history(conn, release_id):
    rows = conn.execute(
        """SELECT id, room_code, release_id, revision, zone, profile_id,
                  reference_reading_id, spot_reading_id, restored_by,
                  idempotency_key, request_fingerprint, created_at
           FROM release_zone_restorations
           WHERE release_id=%s
           ORDER BY id""",
        (release_id,),
    ).fetchall()
    for row in rows:
        row["receipt_id"] = row["id"]
        row["restoration_id"] = row["id"]
        row["reviewer"] = row["restored_by"]
        row["status"] = "restored"
    return rows


def get_restoration(conn, room, receipt_id):
    row = conn.execute(
        """SELECT id, room_code, release_id, revision, zone, profile_id,
                  reference_reading_id, spot_reading_id, restored_by,
                  idempotency_key, request_fingerprint, created_at
           FROM release_zone_restorations
           WHERE id=%s AND room_code=%s""",
        (receipt_id, room),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Restoration receipt not found")
    row["receipt_id"] = row["id"]
    row["restoration_id"] = row["id"]
    row["reviewer"] = row["restored_by"]
    row["status"] = "restored"
    row["duplicate"] = False
    row["replayed"] = False
    return row


def _latest_restorations(history):
    latest = {}
    for receipt in history:
        latest[receipt["zone"]] = receipt  # history is ordered by id
    return latest


def _basis_for_zone(row, zone, latest_receipt):
    if latest_receipt is not None:
        return {
            "profile_id": latest_receipt["profile_id"],
            "reference_reading_id": latest_receipt["reference_reading_id"],
            "spot_reading_id": latest_receipt["spot_reading_id"],
            "receipt_id": latest_receipt["id"],
            "restored_at": latest_receipt["created_at"],
        }

    judgment = profile_zone_judgment(row, zone) or {}
    return {
        "profile_id": row["profile_id"],
        "reference_reading_id": (
            row.get("profile_reference_reading_id")
            or (row.get("profile_report") or {}).get("reference_reading_id")
        ),
        "spot_reading_id": judgment.get("spot_reading_id") or judgment.get("reading_id"),
        "receipt_id": None,
        "restored_at": row["released_at"],
    }


def zone_states(conn, room, active_revision, row, history=None):
    if history is None:
        history = restoration_history(conn, row["id"])
    latest = _latest_restorations(history)
    current_reference = latest_reference_id(conn, room, active_revision)
    fallback_reference = profile_reference_cursor(conn, row)
    revision_current = row["revision"] == active_revision
    states = {}

    for zone_entry in row["zones"] or []:
        zone = zone_entry["zone"]
        basis = _basis_for_zone(row, zone, latest.get(zone))
        if basis["reference_reading_id"] is None:
            basis["reference_reading_id"] = fallback_reference
        current_spot = latest_spot_id(conn, room, active_revision, zone)
        reasons = []
        if not revision_current:
            reasons.append("layout_changed")
        if basis["reference_reading_id"] != current_reference:
            reasons.append("reference_sweep_updated")
        if basis["spot_reading_id"] != current_spot:
            reasons.append("spot_measurement_updated")

        active = not reasons
        status = "active" if active else ("layout_changed" if "layout_changed" in reasons else "disabled")
        states[zone] = {
            "zone": zone,
            "seats": zone_entry["seats"],
            "active": active,
            "enabled": active,
            "current": active,
            "inactive": not active,
            "available": active,
            "allocatable": active,
            "disabled": not active,
            "suspended": not active,
            "revoked": not active,
            "obsolete": not revision_current,
            "expired": not revision_current,
            "superseded": not revision_current,
            "layout_changed": not revision_current,
            "status": status,
            "state": status,
            "currency": "current" if active else ("obsolete" if not revision_current else "stale"),
            "validity": "valid" if active else ("obsolete" if not revision_current else "stale"),
            "availability": "available" if active else "unavailable",
            "disposition": "assignable" if active else "retest",
            "reasons": reasons,
            "stale_reasons": reasons,
            "reason": reasons[0] if reasons else None,
            "disabled_reason": reasons[0] if reasons else None,
            "disabled_reasons": reasons,
            "profile_id": basis["profile_id"],
            "basis_profile_id": basis["profile_id"],
            "reference_reading_id": basis["reference_reading_id"],
            "basis_reference_reading_id": basis["reference_reading_id"],
            "last_reference_reading_id": basis["reference_reading_id"],
            "latest_reference_reading_id": basis["reference_reading_id"],
            "current_reference_reading_id": current_reference,
            "spot_reading_id": basis["spot_reading_id"],
            "basis_spot_reading_id": basis["spot_reading_id"],
            "last_spot_reading_id": basis["spot_reading_id"],
            "latest_spot_reading_id": basis["spot_reading_id"],
            "current_spot_reading_id": current_spot,
            "disabled_by_reading_id": current_spot if "spot_measurement_updated" in reasons else (
                current_reference if "reference_sweep_updated" in reasons else None
            ),
            "receipt_id": basis["receipt_id"],
            "restored_at": basis["restored_at"],
        }
    return states


def allocation(conn, room, release_id, *, allow_empty=False):
    row = find_release(conn, room, release_id)
    if not row["revision_current"]:
        raise DomainError(409, "Seat eligibility has expired for this layout; sign a new release")

    states = row["zone_statuses"]
    zone_items = []
    eligible_zones = []
    eligible_details = []
    eligible_seats = 0
    total_seats = 0
    for zone_entry in row["original_zones"]:
        state = states[zone_entry["zone"]]
        item = {**zone_entry, **state}
        zone_items.append(item)
        total_seats += zone_entry["seats"]
        if state["active"]:
            eligible_zones.append(dict(zone_entry))
            eligible_details.append(item)
            eligible_seats += zone_entry["seats"]

    if eligible_seats == 0 and not allow_empty:
        raise DomainError(
            409,
            "All zones on this release are stopped; remeasure, recalculate and restore or sign a new release",
        )

    return {
        "release_id": release_id,
        "allocation_id": release_id,
        "id": release_id,
        "programme": row["programme"],
        "revision": row["revision"],
        "profile_id": row["profile_id"],
        "original_profile_id": row["profile_id"],
        "original_basis": row["original_basis"],
        "release_detail": row,
        "current": row["current"],
        "active": eligible_seats > 0,
        "status": row["status"] if eligible_seats else "disabled",
        # The allocation list contains only currently allocatable zones.
        # zone_details retains active/inactive state for every signed zone.
        "zones": eligible_zones,
        "original_zones": row["original_zones"],
        "signed_zones": row["original_zones"],
        "all_zones": row["zones"],
        "items": eligible_zones,
        "all_items": zone_items,
        "zone_details": zone_items,
        "zone_states": zone_items,
        "zone_statuses": states,
        "eligible_zones": eligible_zones,
        "valid_zones": eligible_zones,
        "current_zones": eligible_zones,
        "restored_zones": eligible_zones,
        "reactivated_zones": eligible_zones,
        "allocatable_zones": eligible_details,
        "active_zone_details": eligible_details,
        "active_zones": row["active_zones"],
        "enabled_zones": row["enabled_zones"],
        "available_zones": row["available_zones"],
        "disabled_zones": row["disabled_zones"],
        "deactivated_zones": row["deactivated_zones"],
        "inactive_zones": row["inactive_zones"],
        "invalid_zones": row["invalid_zones"],
        "invalidated_zones": row["invalidated_zones"],
        "revoked_zones": row["revoked_zones"],
        "stopped_zones": row["stopped_zones"],
        "stale_zones": row["stale_zones"],
        "suspended_zones": row["suspended_zones"],
        "eligible_seats": eligible_seats,
        "allocatable_seats": eligible_seats,
        "available_seats": eligible_seats,
        "seat_count": eligible_seats,
        "total_seats": total_seats,
        "disabled_seats": total_seats - eligible_seats,
    }


def _idempotent_receipt(conn, release_id, idempotency_key, fingerprint):
    if not idempotency_key:
        return None
    existing = conn.execute(
        """SELECT * FROM release_zone_restorations
           WHERE release_id=%s AND idempotency_key=%s""",
        (release_id, idempotency_key),
    ).fetchone()
    if existing is None:
        return None
    if fingerprint is not None and existing["request_fingerprint"] != fingerprint:
        raise DomainError(409, "Idempotency key was already used with a different restore request")
    view = dict(existing)
    view["receipt_id"] = view["id"]
    view["restoration_id"] = view["id"]
    view["reviewer"] = view["restored_by"]
    view["status"] = "restored"
    view["duplicate"] = True
    view["replayed"] = True
    return view


def _enable_stored_zone(conn, release_id, zone):
    conn.execute(
        """UPDATE seat_releases
           SET disabled_zones = (
               SELECT COALESCE(jsonb_agg(element), '[]'::jsonb)
               FROM jsonb_array_elements(disabled_zones) AS element
               WHERE element #>> '{}' <> %s
           )
           WHERE id=%s""",
        (zone, release_id),
    )


def _natural_duplicate(conn, release_id, zone, profile_id, idempotency_key, fingerprint):
    natural = conn.execute(
        "SELECT * FROM release_zone_restorations WHERE release_id=%s AND zone=%s AND profile_id=%s",
        (release_id, zone, profile_id),
    ).fetchone()
    if natural is None:
        return None
    if idempotency_key and natural["idempotency_key"] is None:
        conn.execute(
            "UPDATE release_zone_restorations SET idempotency_key=%s, request_fingerprint=%s WHERE id=%s",
            (idempotency_key, fingerprint, natural["id"]),
        )
        natural = conn.execute(
            "SELECT * FROM release_zone_restorations WHERE id=%s", (natural["id"],)
        ).fetchone()
    view = dict(natural)
    view["receipt_id"] = view["id"]
    view["restoration_id"] = view["id"]
    view["reviewer"] = view["restored_by"]
    view["status"] = "restored"
    view["duplicate"] = True
    view["replayed"] = True
    return view


def restore_zone(
    conn,
    room,
    release_id,
    zone,
    profile_id,
    reviewer,
    *,
    idempotency_key=None,
    fingerprint=None,
):
    # The auditorium row is the same lock used by layout changes and reading
    # posting, making measurement/post vs restore ordering serializable.
    active_revision = overview(conn, room, lock=True)["active_revision"]
    row = _release_row(conn, room, release_id)
    if row is None:
        raise DomainError(404, "Allocation release not found")

    duplicate = _idempotent_receipt(conn, release_id, idempotency_key, fingerprint)
    if duplicate is not None:
        return duplicate

    if not zone:
        raise DomainError(422, "zone is required to restore a zone")

    original_names = {entry["zone"] for entry in row["zones"] or []}
    if zone not in original_names:
        raise DomainError(404, f"Zone {zone} is not on the original release")

    if row["revision"] != active_revision:
        raise DomainError(409, "Layout revision changed; restore is not allowed on the old release")

    if profile_id is None:
        profile = conn.execute(
            "SELECT * FROM loop_profiles WHERE room_code=%s AND revision=%s ORDER BY id DESC LIMIT 1",
            (room, active_revision),
        ).fetchone()
        if profile is None:
            raise DomainError(409, "Calculate a current coverage profile before restoring a zone")
        profile_id = profile["id"]
    else:
        profile = get_profile(conn, room, profile_id)
    if profile["revision"] != active_revision or profile["revision"] != row["revision"]:
        raise DomainError(409, "Profile does not judge the active layout")

    current = ensure_profile_zone_current(conn, room, active_revision, profile, zone)

    # An immediate keyless retry of the same still-current decision returns
    # the existing receipt rather than inserting a duplicate registration.
    duplicate = _natural_duplicate(
        conn, release_id, zone, profile_id, idempotency_key, fingerprint
    )
    if duplicate is not None:
        return duplicate

    created = conn.execute(
        """INSERT INTO release_zone_restorations
               (room_code, release_id, revision, zone, profile_id,
                reference_reading_id, spot_reading_id, restored_by,
                idempotency_key, request_fingerprint)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING *""",
        (
            room,
            release_id,
            active_revision,
            zone,
            profile_id,
            current["reference_reading_id"],
            current["spot_reading_id"],
            reviewer,
            idempotency_key,
            fingerprint,
        ),
    ).fetchone()
    _enable_stored_zone(conn, release_id, zone)
    created = dict(created)
    created["receipt_id"] = created["id"]
    created["restoration_id"] = created["id"]
    created["reviewer"] = created["restored_by"]
    created["status"] = "restored"
    created["duplicate"] = False
    created["replayed"] = False
    return created
