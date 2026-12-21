"""Studio Social approval gate, step 2: the approval record is evidence (spec 5.4;
section 9 tests 13 and 21, S2-F).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Test 13 runs on the in-memory twin and, with test 21, on a REAL Postgres: a
throwaway local server (pgserver, a test-only package) on a Unix socket in a temp
folder. No network. If pgserver isn't installed the Postgres tests are skipped,
never passed.
"""
from __future__ import annotations

import pytest

from services import social_gate_db as gdb
from services import social_gate_release as R
from services import social_gate_store as st
from tests import social_gate_helpers as H


@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


def _approved_export(gate_fakes, key, item_id="e1"):
    path = H.write_export(item_id)
    H.iris_pass(gate_fakes, path)
    H.approve(key, H.ref_of(path))
    return path, st.load_item(path).fingerprint


# --------------------------------------------------------------------------- test 13 (memory)
@pytest.mark.parametrize("field,value", [
    ("signature", None), ("authenticator_data", None), ("client_data_json", None),
    ("sign_count", 99), ("nonce", "other-nonce"), ("expiry", "2099-01-01T00:00:00Z"),
    ("item_ids", ["other-item"]), ("credential_id", "AAAA")])
def test_an_edited_approval_row_moves_nothing(gate_fakes, key, field, value):
    path, fp = _approved_export(gate_fakes, key)
    assert R.verified_approval_for(fp) is not None
    row = gate_fakes.db.approvals[0]
    if value is None:                      # flip one byte of the stored base64url value
        s = row[field]
        row[field] = s[:-2] + ("A" if s[-2] != "A" else "B") + s[-1]
    else:
        row[field] = value
    assert R.verified_approval_for(fp) is None
    H.set_label(gate_fakes, path, state="approved")
    assert R.release_pack("wd", H.WEEK, "week-of-2027-01-04", now=H.NOW)["released"] is False


def test_an_approval_row_moved_to_another_fingerprint_moves_nothing(gate_fakes, key):
    p1, fp1 = _approved_export(gate_fakes, key, "e1")
    p2 = H.write_export("e2", text="Second words.")
    H.iris_pass(gate_fakes, p2)
    fp2 = st.load_item(p2).fingerprint
    gate_fakes.db.approvals[0]["fingerprints"] = [fp2]
    assert R.verified_approval_for(fp2) is None
    assert R.verified_approval_for(fp1) is None


def test_a_forged_row_with_no_valid_signature_moves_nothing(gate_fakes, key):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    fp = st.load_item(path).fingerprint
    gate_fakes.db.approvals.append({
        "id": 1, "road": "export", "item_ids": ["e1"], "fingerprints": [fp], "post_id": None,
        "nonce": "n", "expiry": "2027-01-04T15:05:00Z", "credential_id": H.b64url(key.cred_id),
        "authenticator_data": "AAAA", "client_data_json": "AAAA", "signature": "AAAA",
        "sign_count": 0, "verified_at": H.NOW})
    assert R.verified_approval_for(fp) is None


# --------------------------------------------------------------------------- real Postgres
@pytest.fixture(scope="module")
def pg_url(tmp_path_factory):
    pgserver = pytest.importorskip("pgserver")
    srv = pgserver.get_server(str(tmp_path_factory.mktemp("gate-pg")), cleanup_mode="stop")
    yield srv.get_uri()
    try:
        srv.cleanup()
    except Exception:
        pass


@pytest.fixture
def pg(pg_url, monkeypatch):
    from services.database import execute_query
    execute_query("DROP TABLE IF EXISTS social_gate_approvals, social_gate_sessions, "
                  "social_gate_nonces, social_gate_signin_failures, social_gate_sign_counts, "
                  "social_gate_registrations, social_gate_uploads, social_gate_texts CASCADE",
                  url=pg_url)
    db = gdb.PgGateDB(pg_url)
    monkeypatch.setattr(gdb, "_DB", db)
    return db


def _sql(url, sql, params=()):
    from services.database import execute_query
    execute_query(sql, params, url=url)


def test_pg_an_approval_round_trips_and_verifies(gate_fakes, key, pg):
    path, fp = _approved_export(gate_fakes, key)
    rows = pg.approvals_for(fp)
    assert len(rows) == 1 and rows[0]["fingerprints"] == [fp]
    assert R.verified_approval_for(fp) is not None


@pytest.mark.parametrize("stmt", [
    "UPDATE social_gate_approvals SET sign_count = 7",
    "UPDATE social_gate_approvals SET fingerprints = ARRAY['x']",
    "DELETE FROM social_gate_approvals",
    "TRUNCATE social_gate_approvals"])
def test_pg_update_delete_and_truncate_are_refused_by_the_database(gate_fakes, key, pg,
                                                                   pg_url, stmt):
    from services.database import DatabaseError
    path, fp = _approved_export(gate_fakes, key)
    with pytest.raises(DatabaseError, match="append-only"):
        _sql(pg_url, stmt)
    assert len(pg.approvals_for(fp)) == 1 and R.verified_approval_for(fp) is not None


def test_pg_a_row_edited_behind_the_trigger_moves_nothing(gate_fakes, key, pg, pg_url):
    """Even if someone with owner rights switches the trigger off and edits a row,
    the edited row doesn't verify, so nothing moves."""
    path, fp = _approved_export(gate_fakes, key)
    _sql(pg_url, "ALTER TABLE social_gate_approvals DISABLE TRIGGER social_gate_approvals_append_only")
    _sql(pg_url, "UPDATE social_gate_approvals SET signature = 'AAAA'")
    _sql(pg_url, "ALTER TABLE social_gate_approvals ENABLE TRIGGER social_gate_approvals_append_only")
    assert R.verified_approval_for(fp) is None


def test_pg_nonces_are_single_use_and_sessions_expire(pg):
    pg.put_nonce("n1", "approve", {"a": 1}, H.later(minutes=5))
    assert pg.take_nonce("n1", "signin", H.NOW) is None            # wrong purpose
    assert pg.take_nonce("n1", "approve", H.NOW) == {"a": 1}
    assert pg.take_nonce("n1", "approve", H.NOW) is None            # used
    pg.put_nonce("n2", "approve", {}, H.later(minutes=5))
    assert pg.take_nonce("n2", "approve", H.later(minutes=6)) is None   # expired
    pg.create_session("h1", H.NOW)
    assert pg.touch_session("h1", H.later(minutes=10)) is True
    assert pg.touch_session("h1", H.later(minutes=26)) is False     # idle > 15
    pg.create_session("h2", H.NOW)
    pg.delete_session("h2")
    assert pg.touch_session("h2", H.NOW) is False


def test_pg_insert_is_refused_outside_verify_and_release(pg):
    with pytest.raises(gdb.GateDBError):
        pg.insert_approval({}, H.NOW)


def test_pg_registration_rows_carry_their_window_id(pg):
    """Q1: the registration log keeps each row's window id, so a new window
    ignores the rows of an old one."""
    pg.log_registration({"credential_id": "c1", "outcome": "verify_failed",
                         "window_id": "w-old"}, H.NOW)
    pg.log_registration({"credential_id": "c2", "outcome": "registered", "public_key": "k",
                         "window_id": "w-new"}, H.NOW)
    rows = pg.registrations_all()
    assert [(r["credential_id"], r["window_id"]) for r in rows] == [("c1", "w-old"),
                                                                    ("c2", "w-new")]


# --------------------------------------------------------------------------- rule passes
def test_pg_rule_passes_round_trip_and_are_append_only(pg, pg_url, monkeypatch):
    from services.database import DatabaseError
    row = {"fingerprint": "f" * 64, "road": "zernio", "item_id": "b-p1-x", "brand": "b",
           "week": H.WEEK, "platform": "x", "day": "2027-01-06", "image_sha256": "a" * 64,
           "rules_version": "v"}
    with pytest.raises(gdb.GateDBError):
        pg.insert_rule_pass(row, H.NOW)
    monkeypatch.setattr(gdb, "_only_from_release_by_rules", lambda: None)
    pg.insert_rule_pass(row, H.NOW)
    pg.insert_rule_pass(row, H.NOW)                          # the same item is one row
    assert len(pg.rule_passes_for("f" * 64)) == 1
    assert pg.rule_passes_for_image("a" * 64)[0]["item_id"] == "b-p1-x"
    assert len(pg.rule_passes_for_week("b", H.WEEK)) == 1
    assert pg.rule_passes_for_week("b", "other") == [] == pg.rule_passes_for_week("c", H.WEEK)
    pg.insert_rule_pass({**row, "fingerprint": "e" * 64}, H.NOW)      # same page, same day
    assert pg.rule_passes_for("e" * 64) == []
    for stmt in ("UPDATE social_gate_rule_passes SET brand = 'c'",
                 "DELETE FROM social_gate_rule_passes", "TRUNCATE social_gate_rule_passes"):
        with pytest.raises(DatabaseError, match="append-only"):
            _sql(pg_url, stmt)
    assert len(pg.rule_passes_for_week("b", H.WEEK)) == 1


def test_pg_engine_packets_round_trip_and_are_append_only(pg, pg_url, monkeypatch):
    from services.database import DatabaseError
    row = {"fingerprint": "f" * 64, "item_id": "b-p1-x", "path": "studio_packets/b/w/b-p1-x.json"}
    with pytest.raises(gdb.GateDBError):
        pg.record_engine_packet(row, H.NOW)
    assert pg.engine_packets_for("f" * 64) == []
    monkeypatch.setattr(gdb, "_only_from_engine_write", lambda: None)
    pg.record_engine_packet(row, H.NOW)
    pg.record_engine_packet(row, H.NOW)                      # the same packet is one row
    got = pg.engine_packets_for("f" * 64)
    assert [(r["item_id"], r["path"]) for r in got] == [(row["item_id"], row["path"])]
    with pytest.raises(gdb.GateDBError):
        pg.record_engine_packet({**row, "path": ""}, H.NOW)
    for stmt in ("UPDATE social_gate_engine_packets SET path = 'x'",
                 "DELETE FROM social_gate_engine_packets", "TRUNCATE social_gate_engine_packets"):
        with pytest.raises(DatabaseError, match="append-only"):
            _sql(pg_url, stmt)
    assert len(pg.engine_packets_for("f" * 64)) == 1


def test_pg_a_post_is_claimed_once(pg):
    assert pg.post_claim("f" * 64) is None
    assert pg.claim_post("f" * 64, "i1", H.NOW) is True
    assert pg.claim_post("f" * 64, "i2", H.NOW) is False
    pg.drop_claim("f" * 64, H.later(minutes=1))              # another run's claim: kept
    assert pg.post_claim("f" * 64) is not None
    pg.drop_claim("f" * 64, pg.post_claim("f" * 64)["claimed_at"])
    assert pg.claim_post("f" * 64, "i3", H.NOW) is True
    pg.set_claim_post("f" * 64, "post1")
    pg.set_claim_post("f" * 64, "post2")                     # the first id stays
    pg.drop_claim("f" * 64, H.NOW)                           # a sent post keeps its claim
    row = pg.post_claim("f" * 64)
    assert (row["item_id"], row["post_id"]) == ("i3", "post1")
    assert H.NOW - row["claimed_at"] == H.NOW - H.NOW
