from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.coverage import grade
from domain.profile_data import assemble
from domain.projection import fit, matrix, reconstruction
from domain.rooms import overview


def get_profile(conn, room, profile_id):
    record = conn.execute(
        "SELECT * FROM loop_profiles WHERE id=%s AND room_code=%s", (profile_id, room)
    ).fetchone()
    if record is None:
        raise DomainError(404, "Loop profile does not exist")
    return record


def measure_profile(conn, room, expected_revision):
    revision = overview(conn, room, lock=True)["active_revision"]
    if revision != expected_revision:
        raise DomainError(409, "Profile request references an obsolete layout")
    references, spots, last_reading = assemble(conn, room, revision)
    last_reference = max(row["id"] for row in references)
    scaler, reducer, threshold = fit(references)
    coords, residuals = reconstruction(scaler.transform(matrix(spots.values())), reducer)
    report = {
        "method": "RobustScaler/PCA",
        "reference_count": len(references),
        "explained_variance": [round(float(ratio), 4) for ratio in reducer.explained_variance_ratio_],
        "residual_limit": round(threshold, 4),
        "last_reading": last_reading,
        "last_reference_reading": last_reference,
        "reference_reading_id": last_reference,
        "latest_reference_id": last_reference,
        "latest_reference_reading": last_reference,
        "last_sweep_reading_id": last_reference,
        "sweep_reading_id": last_reference,
        "latest_sweep_id": last_reference,
        "reference_cursor": last_reference,
        "spot_reading_ids": {zone: spot["id"] for zone, spot in spots.items()},
        "zones": [grade(spot, coords[i], residuals[i], threshold) for i, spot in enumerate(spots.values())],
    }
    profile = conn.execute(
        """INSERT INTO loop_profiles
               (room_code,revision,last_reading,last_reference_reading,report)
           VALUES (%s,%s,%s,%s,%s)
           ON CONFLICT DO NOTHING RETURNING id""",
        (room, revision, last_reading, last_reference, Jsonb(report)),
    ).fetchone()
    if profile is None:
        profile = conn.execute(
            "SELECT id FROM loop_profiles WHERE room_code=%s AND revision=%s AND last_reading=%s",
            (room, revision, last_reading),
        ).fetchone()
    return {"profile_id": profile["id"], "revision": revision, **report}
