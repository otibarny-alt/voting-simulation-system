import os
import re

import psycopg
from psycopg.rows import dict_row


# A dedicated master-register database remains preferred. Deployments that
# imported master_voters into the voting service's existing PostgreSQL database
# can use DATABASE_URL automatically instead of silently counting Kobo alone.
MASTER_REGISTER_DATABASE_URL = (
    os.getenv("MASTER_REGISTER_DATABASE_URL", "").strip()
    or os.getenv("DATABASE_URL", "").strip()
)
_SCHEMA_READY = False


def configured():
    return bool(MASTER_REGISTER_DATABASE_URL)


def connect(statement_timeout_ms=4000, lock_timeout_ms=2000):
    if not MASTER_REGISTER_DATABASE_URL:
        raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured.")
    # Never let a temporary Render PostgreSQL outage hold an entire web page
    # open indefinitely. Administrative pages catch this bounded failure and
    # remain usable while showing the database warning.
    return psycopg.connect(
        MASTER_REGISTER_DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=2,
        options=f"-c statement_timeout={int(statement_timeout_ms)} -c lock_timeout={int(lock_timeout_ms)}",
    )


def ensure_schema(force=False):
    """Ensure schema exists without running DDL during ordinary web reads.

    Recycled Gunicorn workers must not repeat CREATE/ALTER/INDEX statements
    during register lookups. Those statements require stronger locks and can
    time out behind a membership update. Normal calls use a catalog probe;
    force=True is reserved for the explicit administrator migration action.
    """
    global _SCHEMA_READY
    if not configured():
        return
    if _SCHEMA_READY and not force:
        return
    if not force:
        with connect(statement_timeout_ms=3000, lock_timeout_ms=1000) as conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT to_regclass('public.master_voters') AS master,
                                      to_regclass('public.voter_register_import_batches') AS batches,
                                      to_regclass('public.voter_register_stage') AS stage""")
                present=cur.fetchone()
        if present and present.get("master") and present.get("batches") and present.get("stage"):
            _SCHEMA_READY=True
            return
    with connect(statement_timeout_ms=120000, lock_timeout_ms=10000) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS master_voters (
                    national_id TEXT PRIMARY KEY,
                    serial_no TEXT NOT NULL,
                    party_membership_number TEXT,
                    first_name TEXT,
                    middle_name TEXT,
                    surname TEXT,
                    full_name TEXT,
                    phone TEXT,
                    membership_type TEXT NOT NULL DEFAULT 'Ordinary Member',
                    gender TEXT,
                    date_of_birth TEXT,
                    county TEXT,
                    constituency TEXT,
                    ward TEXT,
                    polling_station TEXT,
                    polling_station_code TEXT,
                    id_photo_ref TEXT,
                    passport_photo_ref TEXT,
                    source_submission_id TEXT,
                    source_updated_at TEXT,
                    import_batch_id UUID,
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("ALTER TABLE master_voters ADD COLUMN IF NOT EXISTS membership_type TEXT NOT NULL DEFAULT 'Ordinary Member'")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_master_voters_serial_ci ON master_voters (LOWER(serial_no))")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_master_voters_membership_ci ON master_voters (LOWER(party_membership_number)) WHERE NULLIF(party_membership_number, '') IS NOT NULL")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_master_voters_geo ON master_voters (LOWER(county), LOWER(constituency), LOWER(ward)) WHERE active")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_master_voters_station ON master_voters (LOWER(polling_station)) WHERE active")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_master_voters_station_code ON master_voters (polling_station_code) WHERE active")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS voter_register_import_batches (
                    batch_id UUID PRIMARY KEY,
                    filename TEXT NOT NULL,
                    mode TEXT NOT NULL CHECK (mode IN ('merge','replace')),
                    status TEXT NOT NULL DEFAULT 'STAGING',
                    staged_rows BIGINT NOT NULL DEFAULT 0,
                    valid_rows BIGINT NOT NULL DEFAULT 0,
                    rejected_rows BIGINT NOT NULL DEFAULT 0,
                    promoted_rows BIGINT NOT NULL DEFAULT 0,
                    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    staged_at TIMESTAMPTZ,
                    promoted_at TIMESTAMPTZ,
                    notes TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS voter_register_stage (
                    batch_id UUID NOT NULL REFERENCES voter_register_import_batches(batch_id) ON DELETE CASCADE,
                    row_number BIGINT NOT NULL,
                    national_id TEXT,
                    serial_no TEXT,
                    party_membership_number TEXT,
                    first_name TEXT,
                    middle_name TEXT,
                    surname TEXT,
                    full_name TEXT,
                    phone TEXT,
                    gender TEXT,
                    date_of_birth TEXT,
                    county TEXT,
                    constituency TEXT,
                    ward TEXT,
                    polling_station TEXT,
                    polling_station_code TEXT,
                    id_photo_ref TEXT,
                    passport_photo_ref TEXT,
                    source_submission_id TEXT,
                    source_updated_at TEXT,
                    validation_error TEXT,
                    PRIMARY KEY (batch_id, row_number)
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voter_stage_batch_serial ON voter_register_stage(batch_id, LOWER(serial_no))")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voter_stage_batch_national ON voter_register_stage(batch_id, national_id)")
        conn.commit()
    _SCHEMA_READY = True


def _digits(value):
    return re.sub(r"\D", "", str(value or ""))


def lookup_by_serial(serial_no):
    if not configured() or not str(serial_no or "").strip():
        return None
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM master_voters WHERE active AND LOWER(serial_no)=LOWER(%s) LIMIT 1", (str(serial_no).strip(),))
            return cur.fetchone()


def serial_exists(serial_no):
    """Return True when a serial is already active or present in a valid staged row."""
    value = str(serial_no or "").strip()
    if not configured() or not value:
        return False
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT EXISTS(
                    SELECT 1 FROM master_voters
                    WHERE LOWER(serial_no)=LOWER(%s)
                    UNION ALL
                    SELECT 1 FROM voter_register_stage
                    WHERE validation_error IS NULL AND LOWER(serial_no)=LOWER(%s)
                ) AS found
            """, (value, value))
            return bool(cur.fetchone()["found"])


def lookup_by_national_id(national_id):
    value = _digits(national_id)
    if not configured() or not value:
        return None
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM master_voters WHERE active AND national_id=%s LIMIT 1", (value,))
            return cur.fetchone()


def phone_owner(phone, exclude_national_id=""):
    """Return the active member using a normalized Kenyan phone number."""
    value = _digits(phone)
    if value.startswith("254") and len(value) == 12:
        value = "0" + value[3:]
    elif len(value) == 9:
        value = "0" + value
    excluded = _digits(exclude_national_id)
    if not configured() or not value:
        return None
    ensure_schema()
    local = value[1:] if value.startswith("0") and len(value) == 10 else value
    variants = list(dict.fromkeys((value, local, "254" + local, "+254" + local)))
    # This is the only unavoidable whole-register phone comparison when the
    # imported database has no phone index. Give it a bounded maintenance-style
    # window instead of the four-second public lookup limit.
    with connect(statement_timeout_ms=30000, lock_timeout_ms=5000) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT national_id FROM master_voters WHERE active AND national_id<>%s "
                "AND phone=ANY(%s) LIMIT 1",
                (excluded, variants),
            )
            row = cur.fetchone()
            return row.get("national_id") if row else None


def backfill_missing_test_phones():
    """Permanently fill blank active-member phones with one set-based update."""
    ensure_schema()
    # This is a background maintenance job. Disable the lock timeout so an
    # active candidate-registration or membership transaction cannot turn a
    # temporary row lock into a failed backfill. The browser is not held open.
    with connect(statement_timeout_ms=0, lock_timeout_ms=0) as conn:
        with conn.cursor() as cur:
            cur.execute(r"""
                WITH source AS (
                    SELECT national_id,
                           regexp_replace(COALESCE(national_id,''),'[^0-9]','','g') AS id_digits
                    FROM master_voters
                    WHERE active AND NULLIF(BTRIM(phone),'') IS NULL
                ), candidates AS (
                    SELECT national_id,'07' || id_digits AS generated_phone
                    FROM source WHERE id_digits ~ '^[0-9]{7,8}$'
                ), occupied AS (
                    SELECT CASE
                        WHEN digits LIKE '254%' AND LENGTH(digits)=12 THEN '0' || SUBSTRING(digits FROM 4)
                        WHEN LENGTH(digits)=9 THEN '0' || digits
                        ELSE digits END AS normalized_phone
                    FROM (
                        SELECT regexp_replace(COALESCE(phone,''),'[^0-9]','','g') AS digits
                        FROM master_voters
                        WHERE active AND NULLIF(BTRIM(phone),'') IS NOT NULL
                    ) existing
                ), safe AS (
                    SELECT candidate.* FROM candidates candidate
                    WHERE NOT EXISTS (
                        SELECT 1 FROM occupied
                        WHERE occupied.normalized_phone=candidate.generated_phone
                    )
                ), updated AS (
                    UPDATE master_voters voter
                    SET phone=safe.generated_phone,updated_at=NOW()
                    FROM safe
                    WHERE voter.active AND voter.national_id=safe.national_id
                      AND NULLIF(BTRIM(voter.phone),'') IS NULL
                    RETURNING voter.national_id
                )
                SELECT (SELECT COUNT(*) FROM updated) AS updated,
                       (SELECT COUNT(*) FROM source WHERE id_digits !~ '^[0-9]{7,8}$') AS skipped_invalid_id,
                       (SELECT COUNT(*) FROM candidates)-(SELECT COUNT(*) FROM safe) AS skipped_conflict
            """)
            result=cur.fetchone()
        conn.commit()
    return {"updated":int(result["updated"] or 0),
            "skipped_invalid_id":int(result["skipped_invalid_id"] or 0),
            "skipped_conflict":int(result["skipped_conflict"] or 0)}


def apply_membership_change(national_id, request_type, updates, request_id=None):
    """Apply an approved self-service membership request to the master register."""
    ensure_schema()
    national_id = _digits(national_id)
    request_type = str(request_type or "").strip().lower()
    updates = dict(updates or {})
    if not national_id:
        raise ValueError("The membership request has no valid National ID.")
    if request_type not in ("new", "edit"):
        raise ValueError("Unsupported membership request type.")
    source_ref = f"membership-request:{request_id}" if request_id is not None else "membership-request"
    mapping = {
        "serial_no": "serial_no",
        "odm_membership_no": "party_membership_number",
        "first_name": "first_name",
        "middle_name": "middle_name",
        "surname": "surname",
        "gender": "gender",
        "dob": "date_of_birth",
        "phone_no": "phone",
        "county": "county",
        "constituency": "constituency",
        "ward": "ward",
        "poll_station": "polling_station",
        "poll_station_code": "polling_station_code",
        "member_id_photo": "id_photo_ref",
        "member_passport_photo": "passport_photo_ref",
    }
    with connect(statement_timeout_ms=30000, lock_timeout_ms=5000) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM master_voters WHERE national_id=%s FOR UPDATE", (national_id,))
            existing = cur.fetchone()
            if request_type == "edit" and not existing:
                raise ValueError("The member record to be edited is no longer present in the master voters register.")
            if request_type == "new" and existing and existing.get("source_submission_id") != source_ref:
                raise ValueError("This National ID is already present in the master voters register.")
            values = dict(existing or {})
            fill_blank_only = request_type == "edit" and updates.get("_fill_blank_only") is True
            for request_key, database_key in mapping.items():
                if fill_blank_only:
                    if not str(updates.get(request_key) or "").strip():
                        continue
                    if str(values.get(database_key) or "").strip():
                        if existing.get("source_submission_id") == source_ref and str(values[database_key]).strip() == str(updates[request_key]).strip():
                            continue
                        raise ValueError("A field was filled in another session. Reload your voter details.")
                if request_key in updates:
                    values[database_key] = str(updates.get(request_key) or "").strip()
            if request_type == "new" and not str(values.get("serial_no") or "").strip():
                raise ValueError("This new membership request has no generated serial number.")
            if not fill_blank_only and not str(values.get("party_membership_number") or "").strip():
                values["party_membership_number"] = "ODM" + national_id
            if not fill_blank_only or any(updates.get(key) for key in ("first_name", "middle_name", "surname")):
                values["full_name"] = " ".join(
                    str(values.get(key) or "").strip()
                    for key in ("first_name", "middle_name", "surname")
                    if str(values.get(key) or "").strip()
                )
            columns = (
                "serial_no", "party_membership_number", "first_name", "middle_name", "surname",
                "full_name", "phone", "gender", "date_of_birth", "county", "constituency",
                "ward", "polling_station", "polling_station_code", "id_photo_ref", "passport_photo_ref",
            )
            params = [national_id] + [str(values.get(column) or "").strip() for column in columns] + [source_ref]
            cur.execute(f"""
                INSERT INTO master_voters
                    (national_id,{','.join(columns)},source_submission_id,source_updated_at,active,updated_at)
                VALUES (%s,{','.join(['%s'] * len(columns))},%s,NOW()::text,TRUE,NOW())
                ON CONFLICT (national_id) DO UPDATE SET
                    {','.join(f'{column}=EXCLUDED.{column}' for column in columns)},
                    source_submission_id=EXCLUDED.source_submission_id,
                    source_updated_at=EXCLUDED.source_updated_at,
                    active=TRUE,updated_at=NOW()
            """, params)
        conn.commit()


def registered_total():
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM master_voters WHERE active")
            return int(cur.fetchone()["n"] or 0)


def registered_breakdown():
    # Dashboard aggregation is background work and must not inherit the
    # four-second interactive lookup timeout. A busy Render PostgreSQL service
    # otherwise reports a false zero even though the register is populated.
    ensure_schema()
    with connect(statement_timeout_ms=120000, lock_timeout_ms=10000) as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT county, constituency, ward, COUNT(*) AS registered_voters
                           FROM master_voters WHERE active
                           GROUP BY county, constituency, ward
                           ORDER BY LOWER(county), LOWER(constituency), LOWER(ward)""")
            return list(cur.fetchall())


def existing_active_national_ids(national_ids, batch_size=5000):
    """Return IDs already represented by active master-register voters.

    Dashboard totals use this to add only Kobo-only members to the database
    electorate.  Checking the comparatively small Kobo ID set in batches is
    considerably faster than loading the complete master register into each
    dashboard worker.
    """
    ids = sorted({str(value or "").strip() for value in national_ids
                  if str(value or "").strip()})
    if not ids:
        return set()
    ensure_schema()
    found = set()
    with connect(statement_timeout_ms=120000) as conn:
        with conn.cursor() as cur:
            for start in range(0, len(ids), max(1, int(batch_size))):
                batch = ids[start:start + max(1, int(batch_size))]
                cur.execute("""SELECT national_id FROM master_voters
                               WHERE active AND national_id = ANY(%s)""", (batch,))
                found.update(str(row["national_id"] or "").strip()
                             for row in cur.fetchall())
    return found


def existing_national_ids(national_ids, batch_size=5000):
    """Return IDs represented by any master row, including deletion tombstones."""
    ids = sorted({str(value or "").strip() for value in national_ids
                  if str(value or "").strip()})
    if not ids:
        return set()
    ensure_schema()
    found = set()
    with connect(statement_timeout_ms=120000) as conn:
        with conn.cursor() as cur:
            for start in range(0, len(ids), max(1, int(batch_size))):
                batch = ids[start:start + max(1, int(batch_size))]
                cur.execute("SELECT national_id FROM master_voters WHERE national_id=ANY(%s)", (batch,))
                found.update(str(row["national_id"] or "").strip() for row in cur.fetchall())
    return found


def deactivate_voter(national_id):
    """Soft-delete a voter and retain a tombstone that suppresses legacy copies."""
    value = _digits(national_id)
    if not value:
        raise ValueError("The voter has no valid National ID.")
    ensure_schema()
    with connect(statement_timeout_ms=30000, lock_timeout_ms=5000) as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE master_voters SET active=FALSE,updated_at=NOW(),
                           source_updated_at=NOW()::text
                           WHERE national_id=%s RETURNING national_id""", (value,))
            changed = bool(cur.fetchone())
            if not changed:
                cur.execute("""INSERT INTO master_voters
                    (national_id,serial_no,full_name,source_submission_id,
                     source_updated_at,active,updated_at)
                    VALUES(%s,%s,'','admin-register-delete',NOW()::text,FALSE,NOW())""",
                    (value, "DELETED-" + value))
        conn.commit()
    return True


def inactive_national_ids():
    """Return the small deletion-tombstone set used to suppress legacy rows."""
    ensure_schema()
    with connect(statement_timeout_ms=30000) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT national_id FROM master_voters WHERE NOT active")
            return {str(row["national_id"] or "").strip() for row in cur.fetchall()}


def _register_where(filters=None):
    filters = filters or {}
    clauses = ["active"]
    params = []
    columns = {
        "county": "county", "constituency": "constituency", "ward": "ward",
        "polling_station": "polling_station", "national_id": "national_id",
        "membership_type": "membership_type",
    }
    for key, column in columns.items():
        value = str(filters.get(key) or "").strip()
        if value:
            # National ID is the primary key. Preserve an indexable equality
            # predicate instead of wrapping it in LOWER(), which forces a scan.
            clauses.append(f"{column}=%s" if key == "national_id" else f"LOWER({column})=LOWER(%s)")
            params.append(value)
    return " AND ".join(clauses), params


def voters_register_count(filters=None):
    """Count active voters for the selected register geography."""
    ensure_schema()
    where, params = _register_where(filters)
    with connect(statement_timeout_ms=30000) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n FROM master_voters WHERE {where}", params)
            return int(cur.fetchone()["n"] or 0)


def voters_register_summary_rows(filters=None):
    """Return only the fields needed for full-filter station/voting totals."""
    ensure_schema()
    where, params = _register_where(filters)
    with connect(statement_timeout_ms=30000) as conn:
        with conn.cursor() as cur:
            cur.execute(f"""SELECT national_id AS member_id,county,constituency,
                                     ward,polling_station
                              FROM master_voters WHERE {where}""", params)
            return [dict(row) for row in cur.fetchall()]


def voters_register_distinct_stations(filters=None):
    """Return distinct filtered station keys without loading voter rows."""
    ensure_schema()
    where, params = _register_where(filters)
    with connect(statement_timeout_ms=30000) as conn:
        with conn.cursor() as cur:
            cur.execute(f"""SELECT DISTINCT county,constituency,ward,polling_station
                              FROM master_voters WHERE {where}
                                AND COALESCE(polling_station,'')<>''""", params)
            return [dict(row) for row in cur.fetchall()]


def voters_register_grouped_totals(group_fields, filters=None):
    """Count active master-register voters by approved geography columns."""
    allowed = ("county", "constituency", "ward", "polling_station")
    fields = tuple(str(field or "").strip() for field in group_fields or ())
    if not fields or any(field not in allowed for field in fields):
        raise ValueError("Unsupported voters-register grouping.")
    # Keep the hierarchy ordered and prevent callers from creating ambiguous
    # combinations such as county + ward without constituency.
    if fields != allowed[:len(fields)]:
        raise ValueError("Voter totals must follow the electoral hierarchy.")
    ensure_schema()
    where, params = _register_where(filters)
    columns = ",".join(fields)
    order = ",".join(f"LOWER({field})" for field in fields)
    with connect(statement_timeout_ms=120000, lock_timeout_ms=10000) as conn:
        with conn.cursor() as cur:
            cur.execute(f"""SELECT {columns},COUNT(*) AS registered_voters
                              FROM master_voters WHERE {where}
                              GROUP BY {columns} ORDER BY {order}""", params)
            return [dict(row) for row in cur.fetchall()]


def matching_active_national_ids(national_ids, filters=None, batch_size=2000):
    """Return voted IDs that belong to the selected register filter."""
    ids=sorted({str(value or '').strip() for value in national_ids if str(value or '').strip()})
    if not ids:
        return set()
    ensure_schema()
    where, base_params=_register_where(filters)
    found=set()
    with connect(statement_timeout_ms=30000) as conn:
        with conn.cursor() as cur:
            for start in range(0,len(ids),max(1,int(batch_size))):
                batch=ids[start:start+max(1,int(batch_size))]
                cur.execute(f"SELECT national_id FROM master_voters WHERE {where} AND national_id=ANY(%s)",
                            [*base_params,batch])
                found.update(str(row['national_id'] or '').strip() for row in cur.fetchall())
    return found


def voters_register_rows(filters=None, limit=None):
    """Return active register rows without consulting Kobo or the fallback CSV."""
    ensure_schema()
    where, params = _register_where(filters)
    sql = f"""SELECT national_id AS member_id, serial_no,phone AS phone_no,
                     COALESCE(NULLIF(membership_type,''),'Ordinary Member') AS membership_type,
                     CONCAT_WS(' ',first_name,middle_name,surname) AS full_name,
                     party_membership_number AS odm_registration_no,
                     county,constituency,ward,polling_station
              FROM master_voters WHERE {where}
              ORDER BY LOWER(county),LOWER(constituency),LOWER(ward),
                       LOWER(polling_station),
                       CASE WHEN national_id ~ '^[0-9]+$' THEN national_id::numeric END,
                       national_id"""
    if limit is not None:
        sql += " LIMIT %s"
        params = [*params, int(limit)]
    with connect(statement_timeout_ms=120000) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def iter_voters_register_rows(filters=None):
    """Stream a complete filtered register without holding it in web-worker memory."""
    ensure_schema()
    where, params = _register_where(filters)
    sql = f"""SELECT national_id AS member_id, serial_no,phone AS phone_no,
                     COALESCE(NULLIF(membership_type,''),'Ordinary Member') AS membership_type,
                     CONCAT_WS(' ',first_name,middle_name,surname) AS full_name,
                     party_membership_number AS odm_registration_no,
                     county,constituency,ward,polling_station
              FROM master_voters WHERE {where}
              ORDER BY LOWER(county),LOWER(constituency),LOWER(ward),
                       LOWER(polling_station),
                       CASE WHEN national_id ~ '^[0-9]+$' THEN national_id::numeric END,
                       national_id"""
    with connect(statement_timeout_ms=0) as conn:
        with conn.cursor(name="voters_register_export") as cur:
            cur.itersize = 10000
            cur.execute(sql, params)
            for row in cur:
                yield dict(row)


def registered_for_station(polling_station_code="", polling_station=""):
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            if str(polling_station_code or "").strip():
                cur.execute("SELECT COUNT(*) AS n FROM master_voters WHERE active AND polling_station_code=%s", (str(polling_station_code).strip(),))
                count = int(cur.fetchone()["n"] or 0)
                if count or not str(polling_station or "").strip():
                    return count
            cur.execute("SELECT COUNT(*) AS n FROM master_voters WHERE active AND LOWER(polling_station)=LOWER(%s)", (str(polling_station).strip(),))
            return int(cur.fetchone()["n"] or 0)
