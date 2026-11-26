from core.errors import DomainError
from domain.rooms import overview


def install(conn, room, expected_revision, note):
    current = overview(conn, room, lock=True)["active_revision"]
    if current != expected_revision:
        raise DomainError(409, "Furniture layout revision has already changed")
    revision = current + 1
    conn.execute("INSERT INTO layouts VALUES (%s,%s,%s)", (room, revision, note))
    conn.execute("UPDATE auditoriums SET active_revision=%s WHERE code=%s", (revision, room))
    # The old signed list remains archived, but every zone on every prior
    # release is stopped because furniture/layout evidence no longer applies.
    conn.execute(
        """UPDATE seat_releases AS r
           SET disabled_zones = (
               SELECT COALESCE(jsonb_agg(zone_entry ->> 'zone'), '[]'::jsonb)
               FROM jsonb_array_elements(r.zones) AS zone_entry
           )
           WHERE r.room_code=%s AND r.revision=%s""",
        (room, current),
    )
    return {"room_code": room, "revision": revision, "furniture_note": note}


def layout(conn, room, revision):
    entry = conn.execute(
        "SELECT * FROM layouts WHERE room_code=%s AND revision=%s", (room, revision)
    ).fetchone()
    if entry is None:
        raise DomainError(404, "Layout revision does not exist")
    return entry
