from core.errors import DomainError
from domain.profiles import get_profile
from domain.readings import latest_reference_id, latest_spot_id
from domain.rooms import overview
from domain.seats import zone_inventory


def profile_reference_id(profile):
    """Return the reference cursor captured by a profile.

    New rows have a real column.  The report fallbacks keep older databases or
    manually inserted profile rows readable.
    """
    value = profile.get("last_reference_reading") if hasattr(profile, "get") else None
    if value is not None:
        return value
    report = profile["report"] or {}
    return (
        report.get("last_reference_reading")
        or report.get("reference_reading_id")
        or report.get("latest_reference_id")
    )


def profile_reference_cursor(conn, profile):
    value = profile_reference_id(profile)
    if value is not None:
        return value
    # Compatibility for profiles created before the explicit cursor existed.
    return conn.execute(
        """SELECT max(id) AS latest
           FROM loop_readings
           WHERE room_code=%s AND revision=%s AND kind='reference' AND id <= %s""",
        (profile["room_code"], profile["revision"], profile["last_reading"]),
    ).fetchone()["latest"]


def profile_zone_judgment(profile, zone):
    for entry in (profile["report"] or {}).get("zones", []):
        if entry.get("zone") == zone:
            return entry
    return None


def ensure_profile_zone_current(conn, room, revision, profile, zone):
    """Validate the exact evidence a zone judgment was built from."""
    profile_reference = profile_reference_cursor(conn, profile)
    current_reference = latest_reference_id(conn, room, revision)
    if profile_reference is None or profile_reference != current_reference:
        raise DomainError(
            409,
            "Reference sweeps changed; recalculate coverage before restoring a zone",
        )

    judgment = profile_zone_judgment(profile, zone)
    if judgment is None:
        raise DomainError(409, f"Profile has no judgment for zone {zone}")

    judged_spot = judgment.get("spot_reading_id") or judgment.get("reading_id")
    current_spot = latest_spot_id(conn, room, revision, zone)
    if current_spot is None or judged_spot != current_spot:
        raise DomainError(
            409,
            f"Zone {zone} has a newer spot measurement; recalculate before restore",
        )
    if judgment.get("disposition") != "assignable" and not judgment.get("assignable", False):
        reasons = ", ".join(judgment.get("reasons") or []) or "coverage criteria not met"
        raise DomainError(409, f"Zone {zone} requires loop retest: {reasons}")
    return {
        "judgment": judgment,
        "reference_reading_id": current_reference,
        "spot_reading_id": current_spot,
    }


def approve_zones(conn, room, profile_id, requested):
    revision = overview(conn, room, lock=True)["active_revision"]
    profile = get_profile(conn, room, profile_id)
    if revision != profile["revision"]:
        raise DomainError(409, "Remeasure coverage and recalculate before allocation")

    requested_zones = sorted(set(requested))
    current_reference = latest_reference_id(conn, room, revision)
    if profile_reference_cursor(conn, profile) != current_reference:
        raise DomainError(409, "Reference sweeps are not the latest used by this profile")

    inventory = {row["zone"]: row for row in zone_inventory(conn, room)}
    missing_inventory = [zone for zone in requested_zones if zone not in inventory]
    if missing_inventory:
        raise DomainError(404, f"Unknown seat zone(s): {', '.join(missing_inventory)}")

    stale = []
    blocked = []
    approved_inventory = []
    contexts = []
    for zone in requested_zones:
        judgment = profile_zone_judgment(profile, zone)
        if judgment is None:
            blocked.append(zone)
            continue
        judged_spot = judgment.get("spot_reading_id") or judgment.get("reading_id")
        if latest_spot_id(conn, room, revision, zone) != judged_spot:
            stale.append(zone)
            continue
        if judgment.get("disposition") != "assignable" and not judgment.get("assignable", False):
            blocked.append(zone)
            continue
        approved_inventory.append(inventory[zone])
        contexts.append({
            **inventory[zone],
            "profile_id": profile["id"],
            "reference_reading_id": current_reference,
            "spot_reading_id": judged_spot,
        })

    if stale:
        raise DomainError(409, f"Zone measurements are not latest: {', '.join(stale)}")
    if blocked:
        raise DomainError(409, f"Zones require loop retest: {', '.join(blocked)}")
    return revision, approved_inventory, contexts


def approved_zones(conn, room, profile_id, requested):
    revision, inventory, _contexts = approve_zones(conn, room, profile_id, requested)
    return revision, inventory
