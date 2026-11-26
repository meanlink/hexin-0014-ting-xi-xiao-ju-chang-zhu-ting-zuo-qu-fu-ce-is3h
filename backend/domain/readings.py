from core.errors import DomainError
from domain.rooms import overview


def record(conn, room, reading):
    revision = overview(conn, room, lock=True)["active_revision"]
    if reading.revision != revision:
        raise DomainError(409, "Measure again against the active furniture layout")
    return conn.execute(
        """INSERT INTO loop_readings
           (room_code,revision,zone,meter_ref,kind,hz100,hz500,hz1000,hz5000,noise)
           VALUES (%(room)s,%(revision)s,%(zone)s,%(meter_ref)s,%(kind)s,
                   %(hz100)s,%(hz500)s,%(hz1000)s,%(hz5000)s,%(noise)s)
           RETURNING *""",
        {"room": room, **reading.model_dump()},
    ).fetchone()


def list_readings(conn, room, revision, limit):
    return conn.execute(
        "SELECT * FROM loop_readings WHERE room_code=%s AND revision=%s ORDER BY id DESC LIMIT %s",
        (room, revision, limit),
    ).fetchall()


def maximum_id(conn, room, revision):
    return conn.execute(
        "SELECT max(id) AS latest FROM loop_readings WHERE room_code=%s AND revision=%s", (room, revision)
    ).fetchone()["latest"]


def latest_reading_id(conn, room, revision, *, kind=None, zone=None):
    """Return the newest reading cursor, optionally filtered by kind/zone.

    Identity order is the insertion order used by all currency checks.  Spot
    currency is zone-scoped; reference-sweep currency intentionally has no
    zone filter.
    """
    clauses = ["room_code=%s", "revision=%s"]
    params = [room, revision]
    if kind is not None:
        clauses.append("kind=%s")
        params.append(kind)
    if zone is not None:
        clauses.append("zone=%s")
        params.append(zone)
    result = conn.execute(
        f"SELECT max(id) AS latest FROM loop_readings WHERE {' AND '.join(clauses)}",
        params,
    ).fetchone()
    return result["latest"]


def latest_spot_id(conn, room, revision, zone):
    return latest_reading_id(conn, room, revision, kind="spot", zone=zone)


def latest_reference_id(conn, room, revision):
    return latest_reading_id(conn, room, revision, kind="reference")
