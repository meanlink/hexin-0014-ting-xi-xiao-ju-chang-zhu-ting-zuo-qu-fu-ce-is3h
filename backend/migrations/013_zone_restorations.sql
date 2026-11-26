-- Per-zone restoration receipts.  The original row in seat_releases is never
-- rewritten: every later re-approval is an append-only receipt.
ALTER TABLE loop_profiles ADD COLUMN IF NOT EXISTS last_reference_reading bigint;

UPDATE loop_profiles AS p
SET last_reference_reading = COALESCE(
    NULLIF(p.report ->> 'last_reference_reading', '')::bigint,
    NULLIF(p.report ->> 'reference_reading_id', '')::bigint,
    (
        SELECT max(r.id)
        FROM loop_readings AS r
        WHERE r.room_code = p.room_code
          AND r.revision = p.revision
          AND r.kind = 'reference'
          AND r.id <= p.last_reading
    ),
    p.last_reading
)
WHERE p.last_reference_reading IS NULL;

-- Nullable for compatibility with setup code that inserts the original
-- loop_profiles column list; profile_reference_id() derives a fallback.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'loop_profiles_last_reference_reading_fkey'
    ) THEN
        ALTER TABLE loop_profiles
            ADD CONSTRAINT loop_profiles_last_reference_reading_fkey
            FOREIGN KEY (last_reference_reading) REFERENCES loop_readings(id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS release_zone_restorations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    room_code text NOT NULL,
    release_id bigint NOT NULL REFERENCES seat_releases(id) ON DELETE CASCADE,
    revision integer NOT NULL,
    zone text NOT NULL,
    profile_id bigint NOT NULL REFERENCES loop_profiles(id),
    reference_reading_id bigint NOT NULL REFERENCES loop_readings(id),
    spot_reading_id bigint NOT NULL REFERENCES loop_readings(id),
    restored_by bigint NOT NULL REFERENCES users(id),
    idempotency_key text,
    request_fingerprint text,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (room_code, revision) REFERENCES layouts(room_code, revision),
    UNIQUE (release_id, zone, profile_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS release_restoration_idempotency_idx
    ON release_zone_restorations(release_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS release_restoration_zone_idx
    ON release_zone_restorations(release_id, zone, id DESC);

-- Explicit stop list for clients and SQL inspections.  Currency is still
-- derived from immutable reading cursors; this column is maintained by the
-- reading trigger and restore path as an inspectable projection.
ALTER TABLE seat_releases
    ADD COLUMN IF NOT EXISTS disabled_zones jsonb NOT NULL DEFAULT '[]'::jsonb;

CREATE OR REPLACE FUNCTION hexin_invalidate_release_zones()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.kind = 'spot' THEN
        UPDATE seat_releases AS r
        SET disabled_zones = (
            SELECT COALESCE(jsonb_agg(DISTINCT z.name), '[]'::jsonb)
            FROM jsonb_array_elements_text(
                r.disabled_zones || to_jsonb(NEW.zone)
            ) AS z(name)
        )
        WHERE r.room_code = NEW.room_code
          AND r.revision = NEW.revision
          AND EXISTS (
              SELECT 1
              FROM jsonb_array_elements(r.zones) AS zone_entry
              WHERE zone_entry ->> 'zone' = NEW.zone
          );
    ELSIF NEW.kind = 'reference' THEN
        UPDATE seat_releases AS r
        SET disabled_zones = (
            SELECT COALESCE(jsonb_agg(zone_entry ->> 'zone'), '[]'::jsonb)
            FROM jsonb_array_elements(r.zones) AS zone_entry
        )
        WHERE r.room_code = NEW.room_code
          AND r.revision = NEW.revision;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS loop_reading_invalidate_releases ON loop_readings;
CREATE TRIGGER loop_reading_invalidate_releases
AFTER INSERT ON loop_readings
FOR EACH ROW
EXECUTE FUNCTION hexin_invalidate_release_zones();

-- Read-only compatibility names for the append-only receipt ledger.
CREATE OR REPLACE VIEW zone_restorations AS
    SELECT * FROM release_zone_restorations;
CREATE OR REPLACE VIEW release_receipts AS
    SELECT * FROM release_zone_restorations;
CREATE OR REPLACE VIEW restore_receipts AS
    SELECT * FROM release_zone_restorations;

CREATE INDEX IF NOT EXISTS loop_layout_kind_zone_latest_idx
    ON loop_readings(room_code, revision, kind, zone, id DESC);

CREATE OR REPLACE VIEW release_zone_receipts AS
    SELECT * FROM release_zone_restorations;

CREATE OR REPLACE VIEW release_zones AS
SELECT
    r.id AS release_id,
    r.id AS id,
    r.room_code,
    r.revision,
    zone_name.zone AS zone,
    (zone_entry.entry ->> 'seats')::integer AS seats,
    COALESCE(NOT (r.disabled_zones ? zone_name.zone), true) AS active,
    COALESCE(r.disabled_zones ? zone_name.zone, false) AS disabled,
    CASE WHEN r.disabled_zones ? zone_name.zone THEN 'disabled' ELSE 'active' END AS status,
    latest.id AS restoration_id,
    latest.profile_id AS current_profile_id,
    latest.reference_reading_id,
    latest.spot_reading_id,
    latest.restored_by,
    latest.created_at AS restored_at
FROM seat_releases AS r
CROSS JOIN LATERAL jsonb_array_elements(r.zones) AS zone_entry(entry)
CROSS JOIN LATERAL (SELECT zone_entry.entry ->> 'zone') AS zone_name(zone)
LEFT JOIN LATERAL (
    SELECT * FROM release_zone_restorations AS x
    WHERE x.release_id = r.id AND x.zone = zone_name.zone
    ORDER BY x.id DESC LIMIT 1
) AS latest ON true;

CREATE OR REPLACE VIEW seat_release_zones AS
    SELECT * FROM release_zones;
