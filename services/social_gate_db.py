"""services/social_gate_db.py: the approval gate's own tables in paperclip's Postgres.

Studio Social approval gate, step 2 (sections 5.3, 5.4, 5.5, 7; S2-A, S2-F).

Tables:
  social_gate_approvals       append-only approval records (5.4). A trigger refuses
                              UPDATE, DELETE and TRUNCATE (S2-F). Code has no update
                              or delete path, and insert_approval() is callable only
                              from social_gate_release.verify_and_release().
  social_gate_rule_passes     append-only: each item the release rules passed
                              (services/social_gate_rules.py). Written only by
                              social_gate_release.release_by_rules(); the same
                              kind of trigger refuses UPDATE, DELETE and TRUNCATE.
  social_gate_engine_packets  append-only: every packet paperclip's own engine wrote
                              (fingerprint, item id, path). Written only by
                              studio_social_engine._write_packet(), BEFORE the packet
                              goes to avo-telemetry. release_by_rules() refuses any item
                              without a row here, so a packet written to avo-telemetry
                              by anything else is never released (Security C1).
  social_gate_claims          one row per Zernio post, taken BEFORE it is created, so
                              the same item can't be created twice.
  social_gate_sessions        sign-in sessions: only the SHA-256 of the session ID
                              is stored; 15 min idle, 60 min hard (5.3).
  social_gate_nonces          single-use server nonces, 5 min (5.3, A1).
  social_gate_signin_failures failed sign-ins, for the 5-per-15-min limit (5.3).
  social_gate_sign_counts     the pinned key's sign counts, for S2-B.
  social_gate_registrations   every attempt in the one-time registration window (S2-A).
  social_gate_uploads         every media upload the lock made: URL and SHA-256 (S2-2).
  social_gate_texts           every text sent to Michael, for the 15 min limit (7).

Two implementations with one interface: PgGateDB (production) and MemoryGateDB
(tests). get_db() returns the production one; tests swap it with use_db(). There
is no setting that changes what either one allows.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

SESSION_IDLE = timedelta(minutes=15)
SESSION_HARD = timedelta(minutes=60)
NONCE_TTL = timedelta(minutes=5)
SIGNIN_FAIL_WINDOW = timedelta(minutes=15)
SIGNIN_FAIL_LIMIT = 5

APPROVAL_COLUMNS = ("road", "item_ids", "fingerprints", "post_id", "nonce", "expiry",
                    "credential_id", "authenticator_data", "client_data_json",
                    "signature", "sign_count")

DDL = """
CREATE TABLE IF NOT EXISTS social_gate_approvals (
    id                 BIGSERIAL PRIMARY KEY,
    road               TEXT NOT NULL,
    item_ids           TEXT[] NOT NULL,
    fingerprints       TEXT[] NOT NULL,
    post_id            TEXT,
    nonce              TEXT NOT NULL,
    expiry             TEXT NOT NULL,
    credential_id      TEXT NOT NULL,
    authenticator_data TEXT NOT NULL,
    client_data_json   TEXT NOT NULL,
    signature          TEXT NOT NULL,
    sign_count         BIGINT NOT NULL,
    verified_at        TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS social_gate_approvals_fp ON social_gate_approvals
    USING GIN (fingerprints);
CREATE OR REPLACE FUNCTION social_gate_approvals_refuse_change() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'social_gate_approvals is append-only' USING DETAIL = TG_OP;
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_approvals_append_only') THEN
        CREATE TRIGGER social_gate_approvals_append_only
            BEFORE UPDATE OR DELETE ON social_gate_approvals
            FOR EACH ROW EXECUTE FUNCTION social_gate_approvals_refuse_change();
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_approvals_no_truncate') THEN
        CREATE TRIGGER social_gate_approvals_no_truncate
            BEFORE TRUNCATE ON social_gate_approvals
            FOR EACH STATEMENT EXECUTE FUNCTION social_gate_approvals_refuse_change();
    END IF;
END $$;
REVOKE UPDATE, DELETE, TRUNCATE ON social_gate_approvals FROM PUBLIC;
CREATE TABLE IF NOT EXISTS social_gate_rule_passes (
    id            BIGSERIAL PRIMARY KEY,
    fingerprint   TEXT NOT NULL,
    road          TEXT NOT NULL,
    item_id       TEXT NOT NULL,
    brand         TEXT NOT NULL,
    week          TEXT NOT NULL,
    platform      TEXT NOT NULL,
    day           TEXT NOT NULL,
    image_sha256  TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    passed_at     TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS social_gate_rule_passes_fp
    ON social_gate_rule_passes (fingerprint);
CREATE UNIQUE INDEX IF NOT EXISTS social_gate_rule_passes_day
    ON social_gate_rule_passes (road, brand, platform, day);
CREATE INDEX IF NOT EXISTS social_gate_rule_passes_img
    ON social_gate_rule_passes (image_sha256);
CREATE OR REPLACE FUNCTION social_gate_rule_passes_refuse_change() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'social_gate_rule_passes is append-only' USING DETAIL = TG_OP;
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_rule_passes_append_only') THEN
        CREATE TRIGGER social_gate_rule_passes_append_only
            BEFORE UPDATE OR DELETE ON social_gate_rule_passes
            FOR EACH ROW EXECUTE FUNCTION social_gate_rule_passes_refuse_change();
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_rule_passes_no_truncate') THEN
        CREATE TRIGGER social_gate_rule_passes_no_truncate
            BEFORE TRUNCATE ON social_gate_rule_passes
            FOR EACH STATEMENT EXECUTE FUNCTION social_gate_rule_passes_refuse_change();
    END IF;
END $$;
REVOKE UPDATE, DELETE, TRUNCATE ON social_gate_rule_passes FROM PUBLIC;
CREATE TABLE IF NOT EXISTS social_gate_engine_packets (
    id          BIGSERIAL PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    path        TEXT NOT NULL,
    written_at  TIMESTAMPTZ NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS social_gate_engine_packets_fp
    ON social_gate_engine_packets (fingerprint, item_id, path);
CREATE OR REPLACE FUNCTION social_gate_engine_packets_refuse_change() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'social_gate_engine_packets is append-only' USING DETAIL = TG_OP;
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_engine_packets_append_only') THEN
        CREATE TRIGGER social_gate_engine_packets_append_only
            BEFORE UPDATE OR DELETE ON social_gate_engine_packets
            FOR EACH ROW EXECUTE FUNCTION social_gate_engine_packets_refuse_change();
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'social_gate_engine_packets_no_truncate') THEN
        CREATE TRIGGER social_gate_engine_packets_no_truncate
            BEFORE TRUNCATE ON social_gate_engine_packets
            FOR EACH STATEMENT EXECUTE FUNCTION social_gate_engine_packets_refuse_change();
    END IF;
END $$;
REVOKE UPDATE, DELETE, TRUNCATE ON social_gate_engine_packets FROM PUBLIC;
CREATE TABLE IF NOT EXISTS social_gate_claims (
    fingerprint TEXT PRIMARY KEY,
    item_id     TEXT NOT NULL,
    post_id     TEXT,
    claimed_at  TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS social_gate_sessions (
    id_sha256    TEXT PRIMARY KEY,
    created_at   TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS social_gate_nonces (
    nonce      TEXT PRIMARY KEY,
    purpose    TEXT NOT NULL,
    payload    TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS social_gate_signin_failures (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS social_gate_sign_counts (
    id         BIGSERIAL PRIMARY KEY,
    at         TIMESTAMPTZ NOT NULL,
    sign_count BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS social_gate_registrations (
    id            BIGSERIAL PRIMARY KEY,
    at            TIMESTAMPTZ NOT NULL,
    credential_id TEXT,
    user_agent    TEXT,
    public_key    TEXT,
    sign_count    BIGINT,
    outcome       TEXT NOT NULL,
    window_id     TEXT
);
ALTER TABLE social_gate_registrations ADD COLUMN IF NOT EXISTS window_id TEXT;
CREATE TABLE IF NOT EXISTS social_gate_uploads (
    url         TEXT PRIMARY KEY,
    sha256      TEXT NOT NULL,
    uploaded_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS social_gate_texts (
    id      BIGSERIAL PRIMARY KEY,
    sent_at TIMESTAMPTZ NOT NULL
);
"""


class GateDBError(RuntimeError):
    pass


RULE_PASS_COLUMNS = ("fingerprint", "road", "item_id", "brand", "week", "platform", "day",
                     "image_sha256", "rules_version")


def _only_from_release_by_rules() -> None:
    """release_by_rules() is the only code that records a rules pass. Checked at run
    time on the caller's frame, and by a static test."""
    frame = sys._getframe(2)
    if not (frame.f_code.co_name == "release_by_rules"
            and frame.f_globals.get("__name__") == "services.social_gate_release"):
        raise GateDBError("rule passes are written only by release_by_rules()")


ENGINE_PACKET_COLUMNS = ("fingerprint", "item_id", "path")


def _only_from_engine_write() -> None:
    """Security C1: only the engine's own packet writer records a packet as written by
    paperclip. Checked at run time on the caller's frame, and by a static test."""
    frame = sys._getframe(2)
    if not (frame.f_code.co_name == "_write_packet"
            and frame.f_globals.get("__name__") == "services.studio_social_engine"):
        raise GateDBError("engine packets are recorded only by studio_social_engine._write_packet()")


def _engine_packet_row(row: Dict[str, Any]) -> Dict[str, Any]:
    bad = [c for c in ENGINE_PACKET_COLUMNS if not isinstance(row.get(c), str) or not row[c]]
    if bad:
        raise GateDBError(f"engine packet record missing {bad}")
    return {c: row[c] for c in ENGINE_PACKET_COLUMNS}


def _rule_pass_row(row: Dict[str, Any]) -> Dict[str, Any]:
    bad = [c for c in RULE_PASS_COLUMNS if not isinstance(row.get(c), str) or not row[c]]
    if bad:
        raise GateDBError(f"rule pass missing {bad}")
    return {c: row[c] for c in RULE_PASS_COLUMNS}


def _only_from_verify_and_release() -> None:
    """5.4: verify_and_release() is the only code that writes an approval record.
    Checked at run time on the caller's frame, and by a static test."""
    frame = sys._getframe(2)
    if not (frame.f_code.co_name == "verify_and_release"
            and frame.f_globals.get("__name__") == "services.social_gate_release"):
        raise GateDBError("approval records are written only by verify_and_release()")


def _approval_row(row: Dict[str, Any]) -> Dict[str, Any]:
    missing = [c for c in APPROVAL_COLUMNS if c not in row]
    if missing:
        raise GateDBError(f"approval record missing {missing}")
    if not isinstance(row["item_ids"], list) or not isinstance(row["fingerprints"], list):
        raise GateDBError("item_ids and fingerprints are lists")
    return {c: row[c] for c in APPROVAL_COLUMNS}


# --------------------------------------------------------------------------- memory
class MemoryGateDB:
    """Test twin of PgGateDB. Same interface, same refusals."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.approvals: List[Dict[str, Any]] = []
        self.rule_passes: List[Dict[str, Any]] = []
        self.engine_packets: List[Dict[str, Any]] = []
        self.claims: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.nonces: Dict[str, Dict[str, Any]] = {}
        self.failures: List[datetime] = []
        self.sign_counts: List[int] = []
        self.registrations: List[Dict[str, Any]] = []
        self.uploads: Dict[str, str] = {}
        self.texts: List[datetime] = []

    # approvals (append-only)
    def insert_approval(self, row: Dict[str, Any], now: datetime) -> int:
        _only_from_verify_and_release()
        clean = _approval_row(row)
        with self._lock:
            rid = len(self.approvals) + 1
            self.approvals.append({**json.loads(json.dumps(clean)), "id": rid,
                                   "verified_at": now})
            return rid

    def approvals_for(self, fp: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.approvals if fp in r["fingerprints"]]

    # rule passes (append-only)
    def insert_rule_pass(self, row: Dict[str, Any], now: datetime) -> None:
        _only_from_release_by_rules()
        clean = _rule_pass_row(row)
        with self._lock:
            day = ("road", "brand", "platform", "day")
            if not any(r["fingerprint"] == clean["fingerprint"]
                       or all(r[k] == clean[k] for k in day) for r in self.rule_passes):
                self.rule_passes.append({**clean, "passed_at": now})

    def rule_passes_for(self, fp: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.rule_passes if r["fingerprint"] == fp]

    def rule_passes_for_image(self, sha256: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.rule_passes if r["image_sha256"] == sha256]

    def rule_passes_for_week(self, brand: str, week: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.rule_passes if (r["brand"], r["week"]) == (brand, week)]

    # engine packets (append-only)
    def record_engine_packet(self, row: Dict[str, Any], now: datetime) -> None:
        _only_from_engine_write()
        clean = _engine_packet_row(row)
        with self._lock:
            if clean not in [{c: r[c] for c in ENGINE_PACKET_COLUMNS} for r in self.engine_packets]:
                self.engine_packets.append({**clean, "written_at": now})

    def engine_packets_for(self, fp: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.engine_packets if r["fingerprint"] == fp]

    # claims: one per Zernio post
    def claim_post(self, fp: str, item_id: str, now: datetime) -> bool:
        with self._lock:
            if fp in self.claims:
                return False
            self.claims[fp] = {"item_id": item_id, "post_id": None, "claimed_at": now}
            return True

    def post_claim(self, fp: str) -> Optional[Dict[str, Any]]:
        row = self.claims.get(fp)
        return dict(row) if row else None

    def set_claim_post(self, fp: str, post_id: str) -> None:
        with self._lock:
            if self.claims[fp]["post_id"] is None:
                self.claims[fp]["post_id"] = post_id

    def drop_claim(self, fp: str, claimed_at: datetime) -> None:
        with self._lock:
            row = self.claims.get(fp)
            if row and row["post_id"] is None and row["claimed_at"] == claimed_at:
                del self.claims[fp]

    def max_sign_count(self) -> int:
        return max(self.sign_counts or [0])

    def add_sign_count(self, count: int, now: datetime) -> None:
        self.sign_counts.append(int(count))

    # sessions
    def create_session(self, id_sha256: str, now: datetime) -> None:
        self.sessions[id_sha256] = {"created_at": now, "last_seen_at": now}

    def touch_session(self, id_sha256: str, now: datetime) -> bool:
        s = self.sessions.get(id_sha256)
        if not s or now - s["last_seen_at"] > SESSION_IDLE or now - s["created_at"] > SESSION_HARD:
            return False
        s["last_seen_at"] = now
        return True

    def delete_session(self, id_sha256: str) -> None:
        self.sessions.pop(id_sha256, None)

    # nonces
    def put_nonce(self, nonce: str, purpose: str, payload: Dict[str, Any],
                  expires_at: datetime) -> None:
        self.nonces[nonce] = {"purpose": purpose, "payload": json.dumps(payload),
                              "expires_at": expires_at, "used_at": None}

    def take_nonce(self, nonce: str, purpose: str, now: datetime) -> Optional[Dict[str, Any]]:
        with self._lock:
            n = self.nonces.get(nonce)
            if not n or n["purpose"] != purpose or n["used_at"] is not None \
                    or n["expires_at"] <= now:
                return None
            n["used_at"] = now
            return json.loads(n["payload"])

    # sign-in failures
    def add_signin_failure(self, now: datetime) -> None:
        self.failures.append(now)

    def signin_failures_since(self, since: datetime) -> int:
        return sum(1 for t in self.failures if t > since)

    # registration window log
    def log_registration(self, row: Dict[str, Any], now: datetime) -> None:
        self.registrations.append({**row, "at": now})

    def registrations_all(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.registrations]

    # uploads
    def record_upload(self, url: str, sha256: str, now: datetime) -> None:
        self.uploads[url] = sha256

    def upload_sha(self, url: str) -> Optional[str]:
        return self.uploads.get(url)

    # texts
    def record_text(self, now: datetime) -> None:
        self.texts.append(now)

    def last_text(self) -> Optional[datetime]:
        return max(self.texts) if self.texts else None


# --------------------------------------------------------------------------- postgres
class PgGateDB:
    """Production: paperclip's Postgres through services.database."""

    def __init__(self, url: Optional[str] = None) -> None:
        self._url = url
        self._ready = False

    def _x(self, sql: str, params: tuple = ()) -> None:
        from services.database import execute_query
        self._ensure()
        execute_query(sql, params, url=self._url)

    def _q(self, sql: str, params: tuple = ()) -> List[tuple]:
        from services.database import fetch_all
        self._ensure()
        return fetch_all(sql, params, url=self._url)

    def _ensure(self) -> None:
        if self._ready:
            return
        from services.database import execute_query
        execute_query(DDL, (), url=self._url)
        self._ready = True

    # approvals (append-only: INSERT and SELECT only)
    def insert_approval(self, row: Dict[str, Any], now: datetime) -> int:
        _only_from_verify_and_release()
        r = _approval_row(row)
        rows = self._q(
            "INSERT INTO social_gate_approvals (road, item_ids, fingerprints, post_id, nonce, "
            "expiry, credential_id, authenticator_data, client_data_json, signature, "
            "sign_count, verified_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (r["road"], list(r["item_ids"]), list(r["fingerprints"]), r["post_id"], r["nonce"],
             r["expiry"], r["credential_id"], r["authenticator_data"], r["client_data_json"],
             r["signature"], int(r["sign_count"]), now))
        return int(rows[0][0])

    def approvals_for(self, fp: str) -> List[Dict[str, Any]]:
        cols = ("id",) + APPROVAL_COLUMNS + ("verified_at",)
        rows = self._q(f"SELECT {', '.join(cols)} FROM social_gate_approvals "
                       "WHERE %s = ANY(fingerprints) ORDER BY id", (fp,))
        out = []
        for row in rows:
            d = dict(zip(cols, row))
            d["item_ids"], d["fingerprints"] = list(d["item_ids"]), list(d["fingerprints"])
            out.append(d)
        return out

    # rule passes (append-only: INSERT and SELECT only)
    def insert_rule_pass(self, row: Dict[str, Any], now: datetime) -> None:
        _only_from_release_by_rules()
        r = _rule_pass_row(row)
        self._x(f"INSERT INTO social_gate_rule_passes ({', '.join(RULE_PASS_COLUMNS)}, "
                "passed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                tuple(r[c] for c in RULE_PASS_COLUMNS) + (now,))

    def _rule_rows(self, column: str, value: str) -> List[Dict[str, Any]]:
        cols = RULE_PASS_COLUMNS + ("passed_at",)
        return [dict(zip(cols, r)) for r in self._q(
            f"SELECT {', '.join(cols)} FROM social_gate_rule_passes "
            f"WHERE {column} = %s ORDER BY id", (value,))]

    def rule_passes_for(self, fp: str) -> List[Dict[str, Any]]:
        return self._rule_rows("fingerprint", fp)

    def rule_passes_for_image(self, sha256: str) -> List[Dict[str, Any]]:
        return self._rule_rows("image_sha256", sha256)

    def rule_passes_for_week(self, brand: str, week: str) -> List[Dict[str, Any]]:
        return [r for r in self._rule_rows("week", week) if r["brand"] == brand]

    # engine packets (append-only: INSERT and SELECT only)
    def record_engine_packet(self, row: Dict[str, Any], now: datetime) -> None:
        _only_from_engine_write()
        r = _engine_packet_row(row)
        self._x("INSERT INTO social_gate_engine_packets (fingerprint, item_id, path, written_at) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (r["fingerprint"], r["item_id"], r["path"], now))

    def engine_packets_for(self, fp: str) -> List[Dict[str, Any]]:
        cols = ENGINE_PACKET_COLUMNS + ("written_at",)
        return [dict(zip(cols, r)) for r in self._q(
            f"SELECT {', '.join(cols)} FROM social_gate_engine_packets "
            "WHERE fingerprint = %s ORDER BY id", (fp,))]

    # claims: one per Zernio post
    def claim_post(self, fp: str, item_id: str, now: datetime) -> bool:
        return bool(self._q("INSERT INTO social_gate_claims (fingerprint, item_id, claimed_at) "
                            "VALUES (%s, %s, %s) ON CONFLICT (fingerprint) DO NOTHING "
                            "RETURNING fingerprint", (fp, item_id, now)))

    def post_claim(self, fp: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT item_id, post_id, claimed_at FROM social_gate_claims "
                       "WHERE fingerprint = %s", (fp,))
        return dict(zip(("item_id", "post_id", "claimed_at"), rows[0])) if rows else None

    def set_claim_post(self, fp: str, post_id: str) -> None:
        self._x("UPDATE social_gate_claims SET post_id = %s WHERE fingerprint = %s AND "
                "post_id IS NULL", (post_id, fp))

    def drop_claim(self, fp: str, claimed_at: datetime) -> None:
        # Only the claim that was read: never one another run has taken since.
        self._x("DELETE FROM social_gate_claims WHERE fingerprint = %s AND post_id IS NULL "
                "AND claimed_at = %s", (fp, claimed_at))

    def max_sign_count(self) -> int:
        rows = self._q("SELECT COALESCE(MAX(sign_count), 0) FROM social_gate_sign_counts")
        return int(rows[0][0]) if rows else 0

    def add_sign_count(self, count: int, now: datetime) -> None:
        self._x("INSERT INTO social_gate_sign_counts (at, sign_count) VALUES (%s, %s)",
                (now, int(count)))

    # sessions
    def create_session(self, id_sha256: str, now: datetime) -> None:
        self._x("INSERT INTO social_gate_sessions (id_sha256, created_at, last_seen_at) "
                "VALUES (%s, %s, %s)", (id_sha256, now, now))

    def touch_session(self, id_sha256: str, now: datetime) -> bool:
        rows = self._q("UPDATE social_gate_sessions SET last_seen_at = %s WHERE id_sha256 = %s "
                       "AND last_seen_at >= %s AND created_at >= %s RETURNING id_sha256",
                       (now, id_sha256, now - SESSION_IDLE, now - SESSION_HARD))
        return bool(rows)

    def delete_session(self, id_sha256: str) -> None:
        self._x("DELETE FROM social_gate_sessions WHERE id_sha256 = %s", (id_sha256,))

    # nonces
    def put_nonce(self, nonce: str, purpose: str, payload: Dict[str, Any],
                  expires_at: datetime) -> None:
        self._x("INSERT INTO social_gate_nonces (nonce, purpose, payload, expires_at) "
                "VALUES (%s, %s, %s, %s)", (nonce, purpose, json.dumps(payload), expires_at))

    def take_nonce(self, nonce: str, purpose: str, now: datetime) -> Optional[Dict[str, Any]]:
        rows = self._q("UPDATE social_gate_nonces SET used_at = %s WHERE nonce = %s AND "
                       "purpose = %s AND used_at IS NULL AND expires_at > %s RETURNING payload",
                       (now, nonce, purpose, now))
        return json.loads(rows[0][0]) if rows else None

    # sign-in failures
    def add_signin_failure(self, now: datetime) -> None:
        self._x("INSERT INTO social_gate_signin_failures (at) VALUES (%s)", (now,))

    def signin_failures_since(self, since: datetime) -> int:
        rows = self._q("SELECT COUNT(*) FROM social_gate_signin_failures WHERE at > %s", (since,))
        return int(rows[0][0]) if rows else 0

    # registration window log
    def log_registration(self, row: Dict[str, Any], now: datetime) -> None:
        self._x("INSERT INTO social_gate_registrations (at, credential_id, user_agent, "
                "public_key, sign_count, outcome, window_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (now, row.get("credential_id"), (row.get("user_agent") or "")[:400],
                 row.get("public_key"), row.get("sign_count"), row.get("outcome") or "?",
                 row.get("window_id")))

    def registrations_all(self) -> List[Dict[str, Any]]:
        cols = ("at", "credential_id", "user_agent", "public_key", "sign_count", "outcome",
                "window_id")
        return [dict(zip(cols, r)) for r in self._q(
            f"SELECT {', '.join(cols)} FROM social_gate_registrations ORDER BY id")]

    # uploads
    def record_upload(self, url: str, sha256: str, now: datetime) -> None:
        self._x("INSERT INTO social_gate_uploads (url, sha256, uploaded_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (url) DO NOTHING", (url, sha256, now))

    def upload_sha(self, url: str) -> Optional[str]:
        rows = self._q("SELECT sha256 FROM social_gate_uploads WHERE url = %s", (url,))
        return rows[0][0] if rows else None

    # texts
    def record_text(self, now: datetime) -> None:
        self._x("INSERT INTO social_gate_texts (sent_at) VALUES (%s)", (now,))

    def last_text(self) -> Optional[datetime]:
        rows = self._q("SELECT MAX(sent_at) FROM social_gate_texts")
        return rows[0][0] if rows and rows[0][0] else None


_DB: Any = None


def get_db():
    global _DB
    if _DB is None:
        _DB = PgGateDB()
    return _DB


def use_db(db) -> None:
    """Tests swap in MemoryGateDB (or a PgGateDB on a throwaway local server)."""
    global _DB
    _DB = db
