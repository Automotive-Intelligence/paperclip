"""Studio Social approval gate, step 2: the approval page (spec sections 5.3, 5.7
and 7; section 9 tests 12, 14 (hosts), 16, 18, 22 and 23).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

A small app carries the gate router behind ApprovalHostIsolation, the same way
app.py wires it, plus one ordinary route standing in for the rest of paperclip.
The passkey is a software key; Zernio is a fake transport; the clock is fixed.
"""
from __future__ import annotations

import base64
import hashlib
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import social_gate_page as P
from services import social_gate_passkey as passkey
from services import social_gate_store as st
from services.social_gate_db import get_db
from tests import social_gate_helpers as H

GATE = "https://" + P.APPROVAL_HOST
RAILWAY = "https://paperclip-production.up.railway.app"
OK = {"origin": P.ORIGIN}


def _app():
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/")
    def root():
        return {"paperclip": True}

    app.include_router(P.router)
    app.add_middleware(P.ApprovalHostIsolation)
    return app


@pytest.fixture
def client(monkeypatch):
    # The shipped window is closed (test_social_gate_cutover.py asserts it). These
    # tests cover what a reopened window would do.
    monkeypatch.setattr(passkey, "REGISTRATION_WINDOW_OPEN", True)
    return TestClient(_app(), base_url=GATE)


@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


@pytest.fixture
def zernio(monkeypatch):
    return H.install_zernio(monkeypatch)


@pytest.fixture
def brief(monkeypatch):
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append((kind, title)) or True)
    return lines


def _challenge(options):
    return base64.urlsafe_b64decode(options["challenge"] + "==")


def _signin(client, key, **assert_kw):
    r = client.post("/gate/signin/options", headers=OK)
    assert r.status_code == 200, r.text
    body = r.json()
    return client.post("/gate/signin/verify", headers=OK, json={
        "nonce": body["nonce"], "credential": key.assertion(_challenge(body["options"]),
                                                            **assert_kw)})


def _session(client, key):
    r = _signin(client, key)
    assert r.status_code == 200, r.text
    sid = re.match(r"__Host-avo_gate=([^;]+);", r.headers["set-cookie"]).group(1)
    client.cookies.set("__Host-avo_gate", sid)
    return sid, r.headers["set-cookie"]


# --------------------------------------------------------------------------- test 12 (5.3)
def test_the_queue_without_a_session_shows_nothing(client, gate_fakes, key):
    H.write_reply(message="SECRET-WORDS-FOR-THE-THREAD")
    r = client.get("/")
    assert r.status_code == 200
    assert "Sign in" in r.text and "SECRET-WORDS" not in r.text
    assert client.get("/gate/img/" + "a" * 32 + "/0").status_code == 404


def test_the_queue_with_a_session_shows_each_item_escaped(client, gate_fakes, key, zernio):
    H.write_reply(message="<script>alert(1)</script> Book here.")
    _session(client, key)
    r = client.get("/")
    assert "&lt;script&gt;alert(1)&lt;/script&gt; Book here." in r.text
    assert "<script>alert" not in r.text
    assert "Send the DIAGNOSTIC" in r.text                      # the inbound it answers
    for k, v in P.SECURITY_HEADERS.items():
        assert r.headers[k] == v


def test_item_ids_in_urls_are_opaque(client, gate_fakes, key, zernio):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    _session(client, key)
    r = client.get("/")
    assert H.ref_of(path) in r.text and "e1.json" not in r.text and "studio_packets" not in r.text
    img = client.get(f"/gate/img/{H.ref_of(path)}/0")
    assert img.status_code == 200 and img.content == H.PNG


def test_the_session_cookie_is_host_only_and_strict(client, gate_fakes, key):
    _, cookie = _session(client, key)
    parts = [p.strip() for p in cookie.split(";")]
    assert parts[0].startswith("__Host-avo_gate=")
    low = [p.lower() for p in parts]
    assert "secure" in low and "httponly" in low and "samesite=strict" in low and "path=/" in low
    assert not any(p.startswith("domain") for p in low)


def test_the_stored_session_value_is_a_hash(client, gate_fakes, key):
    sid, _ = _session(client, key)
    db = get_db()
    assert len(sid) >= 43                                       # 256 random bits
    assert sid not in db.sessions
    assert hashlib.sha256(sid.encode()).hexdigest() in db.sessions


def test_a_session_cannot_approve_without_its_own_signature(client, gate_fakes, key, zernio):
    path = H.write_reply()
    _session(client, key)
    start = client.post("/gate/approve/options", headers=OK, json={"ref": H.ref_of(path)}).json()
    for cred in (None, {}, "x"):
        r = client.post("/gate/approve/verify", headers=OK,
                        json={"nonce": start["nonce"], "credential": cred})
        assert r.status_code in (403, 409)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert st.load_item(path).state == "drafted"


def test_a_session_and_a_signature_approve_through_the_page(client, gate_fakes, key, zernio):
    path = H.write_reply()
    _session(client, key)
    start = client.post("/gate/approve/options", headers=OK, json={"ref": H.ref_of(path)}).json()
    r = client.post("/gate/approve/verify", headers=OK, json={
        "nonce": start["nonce"], "credential": key.assertion(_challenge(start["options"]))})
    assert r.status_code == 200 and r.json()["released"] is True
    assert len([c for c in zernio.calls if c[0] == "POST"]) == 1


def test_approving_is_never_a_get(client, gate_fakes, key):
    _session(client, key)
    for p in ("/gate/approve/verify", "/gate/approve/options", "/gate/signin/verify"):
        assert client.get(p).status_code in (404, 405)


def test_an_expired_session_shows_nothing(client, gate_fakes, key, monkeypatch):
    H.write_reply(message="SECRET-WORDS")
    _session(client, key)
    H.clock(monkeypatch, H.later(minutes=16))                  # idle limit 15
    assert "SECRET-WORDS" not in client.get("/").text


def test_a_session_ends_after_60_minutes_whatever_the_activity(client, gate_fakes, key, monkeypatch):
    H.write_reply(message="SECRET-WORDS")
    _session(client, key)
    for m in (10, 20, 30, 40, 50):
        H.clock(monkeypatch, H.later(minutes=m))
        assert "SECRET-WORDS" in client.get("/").text
    H.clock(monkeypatch, H.later(minutes=61))
    assert "SECRET-WORDS" not in client.get("/").text


# --------------------------------------------------------------------------- tests 14 + 22 (hosts)
@pytest.mark.parametrize("path", ["/gate/", "/gate/app.js", "/gate/register",
                                  "/gate/img/" + "a" * 32 + "/0"])
@pytest.mark.parametrize("base", [RAILWAY, "https://paperclip.automotiveintelligence.io",
                                  "http://localhost"])
def test_the_approval_routes_404_on_every_other_host(base, path):
    c = TestClient(_app(), base_url=base)
    assert c.get(path).status_code == 404
    assert c.get(path, headers={"x-forwarded-host": P.APPROVAL_HOST}).status_code == 404


@pytest.mark.parametrize("path", ["/gate/signin/options", "/gate/sendback", "/gate/signout",
                                  "/gate/approve/verify", "/gate/register/options"])
def test_the_approval_posts_404_on_railways_own_name(path):
    c = TestClient(_app(), base_url=RAILWAY)
    assert c.post(path, headers={**OK, "x-forwarded-host": P.APPROVAL_HOST},
                  json={}).status_code == 404


def test_other_routes_404_on_the_approval_host(client):
    assert client.get("/health").status_code == 404
    assert client.get("/docs").status_code == 404
    assert client.get("/health", headers={"x-forwarded-host": "paperclip.up.railway.app"}
                      ).status_code == 404


def test_the_rest_of_paperclip_still_answers_on_its_own_host():
    c = TestClient(_app(), base_url=RAILWAY)
    assert c.get("/health").json() == {"ok": True}
    assert c.get("/").json() == {"paperclip": True}


def test_root_on_the_approval_host_is_the_page(client):
    r = client.get("/")
    assert r.status_code == 200 and "Approvals" in r.text


def test_app_py_wires_the_isolation_as_the_outermost_middleware():
    import os
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "app.py"), encoding="utf-8").read()
    adds = [m.start() for m in re.finditer(r"app\.add_middleware\(", src)]
    iso = src.index("app.add_middleware(_GateHostIsolation)")
    assert iso == max(adds), "the host isolation must be added last, so it runs first"


# --------------------------------------------------------------------------- test 16 (S2-A)
def test_with_a_key_pinned_the_registration_routes_404(client, key):
    assert client.get("/gate/register").status_code == 404
    assert client.get("/gate/register.js").status_code == 404
    assert client.post("/gate/register/options", headers=OK).status_code == 404
    assert client.post("/gate/register/verify", headers=OK, json={}).status_code == 404


def test_with_the_window_closed_in_code_the_registration_routes_404(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    monkeypatch.setattr(passkey, "REGISTRATION_WINDOW_OPEN", False)
    assert client.get("/gate/register").status_code == 404
    assert client.post("/gate/register/options", headers=OK).status_code == 404


def test_the_window_cannot_be_opened_by_a_url_or_setting(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    monkeypatch.setattr(passkey, "REGISTRATION_WINDOW_OPEN", False)
    monkeypatch.setenv("SOCIAL_GATE_REGISTRATION_WINDOW_OPEN", "1")
    assert client.get("/gate/register?open=1").status_code == 404
    assert passkey.registration_open() is False


def _register(client, soft, ua="iPhone Safari"):
    o = client.post("/gate/register/options", headers=OK).json()
    return client.post("/gate/register/verify", headers={**OK, "user-agent": ua}, json={
        "nonce": o["nonce"], "credential": soft.registration(_challenge(o["options"]))})


def test_one_registration_in_the_open_window_is_logged_and_can_be_pinned(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    H.clock(monkeypatch)
    o = client.post("/gate/register/options", headers=OK).json()
    assert o["options"]["attestation"] == "none"
    assert o["options"]["authenticatorSelection"]["userVerification"] == "required"
    assert o["options"]["rp"]["id"] == P.APPROVAL_HOST
    soft = H.SoftKey()
    r = _register(client, soft)
    assert r.status_code == 200, r.text
    log = get_db().registrations_all()
    assert len(log) == 1 and log[0]["user_agent"] == "iPhone Safari"
    assert log[0]["credential_id"] == H.b64url(soft.cred_id) and log[0]["at"] == H.NOW
    with pytest.raises(passkey.PasskeyRefused, match="candidate"):
        passkey.pin_candidate(log, said_at=H.later(minutes=3))
    # Section 11 ruling 1: one candidate sign-in against it, then it can be pinned.
    c = client.post("/gate/register/candidate/options", headers=OK).json()
    assert client.post("/gate/register/candidate/verify", headers=OK, json={
        "nonce": c["nonce"], "credential": soft.assertion(_challenge(c["options"]))}
    ).status_code == 200
    pin = passkey.pin_candidate(get_db().registrations_all(), said_at=H.later(minutes=3))
    assert pin == {"credential_id": H.b64url(soft.cred_id), "public_key": log[0]["public_key"]}
    # The success screen carries the first 6 characters of the id and nothing else secret.
    assert r.json() == {"registered": True, "at": H.NOW.isoformat(timespec="seconds"),
                        "credential_id_starts": H.b64url(soft.cred_id)[:6]}


def test_a_second_registration_attempt_is_logged_and_the_pin_step_refuses(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    H.clock(monkeypatch)
    _register(client, H.SoftKey())
    r2 = client.post("/gate/register/verify", headers={**OK, "user-agent": "Other UA"},
                     json={"nonce": "bogus", "credential": {"id": "someone-else"}})
    assert r2.status_code == 403
    log = get_db().registrations_all()
    assert len(log) == 2 and log[1]["user_agent"] == "Other UA"
    assert log[1]["credential_id"] == "someone-else" and log[1]["outcome"] == "refused"
    with pytest.raises(passkey.PasskeyRefused, match="2 registration attempts"):
        passkey.pin_candidate(log, said_at=H.NOW)


def test_the_pin_step_refuses_a_registration_at_another_time(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    H.clock(monkeypatch)
    _register(client, H.SoftKey())
    with pytest.raises(passkey.PasskeyRefused, match="time"):
        passkey.pin_candidate(get_db().registrations_all(), said_at=H.later(hours=2))


def test_a_registration_with_attestation_other_than_none_is_refused(client, monkeypatch):
    import cbor2
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    H.clock(monkeypatch)
    soft = H.SoftKey()
    o = client.post("/gate/register/options", headers=OK).json()
    cred = soft.registration(_challenge(o["options"]))
    att = cbor2.loads(base64.urlsafe_b64decode(cred["response"]["attestationObject"] + "=="))
    att["fmt"] = "packed"
    att["attStmt"] = {"alg": -7, "sig": b"x"}
    cred["response"]["attestationObject"] = H.b64url(cbor2.dumps(att))
    r = client.post("/gate/register/verify", headers=OK, json={"nonce": o["nonce"],
                                                               "credential": cred})
    assert r.status_code == 403


# --------------------------------------------------------------------------- test 18 (S2-C)
def test_send_back_without_a_session_does_nothing(client, gate_fakes, key):
    path = H.write_reply()
    r = client.post("/gate/sendback", headers=OK, json={"ref": H.ref_of(path)})
    assert r.status_code == 404 and st.load_item(path).state == "drafted"


@pytest.mark.parametrize("origin", [None, "https://evil.test", "http://" + P.APPROVAL_HOST,
                                    RAILWAY, P.ORIGIN + ":443", "null"])
def test_send_back_with_the_wrong_origin_does_nothing(client, gate_fakes, key, origin):
    path = H.write_reply()
    _session(client, key)
    headers = {} if origin is None else {"origin": origin}
    r = client.post("/gate/sendback", headers=headers, json={"ref": H.ref_of(path)})
    assert r.status_code == 404 and st.load_item(path).state == "drafted"


def test_send_back_as_a_get_does_nothing(client, gate_fakes, key):
    path = H.write_reply()
    _session(client, key)
    r = client.get("/gate/sendback", params={"ref": H.ref_of(path)})
    assert r.status_code in (404, 405) and st.load_item(path).state == "drafted"


def test_send_back_with_session_and_origin_returns_the_item_without_a_signature(
        client, gate_fakes, key, zernio):
    path = H.write_reply()
    _session(client, key)
    r = client.post("/gate/sendback", headers=OK, json={"ref": H.ref_of(path), "note": "shorter"})
    assert r.status_code == 200 and st.load_item(path).state == "returned"
    assert zernio.calls == []                                   # moves nothing public


# --------------------------------------------------------------------------- test 23 (5.3)
def test_sign_out_deletes_the_session_row(client, gate_fakes, key):
    H.write_reply(message="SECRET-WORDS")
    sid, _ = _session(client, key)
    assert "SECRET-WORDS" in client.get("/").text
    r = client.post("/gate/signout", headers=OK)
    assert r.status_code == 200
    assert hashlib.sha256(sid.encode()).hexdigest() not in get_db().sessions
    client.cookies.set("__Host-avo_gate", sid)                  # replaying the old cookie
    assert "SECRET-WORDS" not in client.get("/").text


def test_the_sixth_failed_sign_in_in_15_minutes_is_refused(client, gate_fakes, key, brief):
    wrong = H.SoftKey()
    for _ in range(5):
        assert _signin(client, wrong).status_code == 403
    r = _signin_after_limit(client, key)
    assert r.status_code == 429 and "set-cookie" not in r.headers
    assert any("failed sign-ins" in t for _, t in brief)
    assert get_db().sessions == {}


def _signin_after_limit(client, key):
    r = client.post("/gate/signin/options", headers=OK)
    if r.status_code != 200:
        return r
    body = r.json()
    return client.post("/gate/signin/verify", headers=OK, json={
        "nonce": body["nonce"], "credential": key.assertion(_challenge(body["options"]))})


def test_sign_in_works_again_after_the_window_passes(client, gate_fakes, key, brief, monkeypatch):
    wrong = H.SoftKey()
    for _ in range(5):
        _signin(client, wrong)
    H.clock(monkeypatch, H.later(minutes=16))
    assert _signin(client, key).status_code == 200


def test_sign_in_with_no_key_pinned_is_refused(client, monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    assert client.post("/gate/signin/options", headers=OK).status_code == 403


def test_every_post_needs_the_exact_origin(client, gate_fakes, key):
    for p in ("/gate/signin/options", "/gate/signout", "/gate/approve/options"):
        assert client.post(p, json={}).status_code == 404
        assert client.post(p, headers={"origin": "https://evil.test"}, json={}).status_code == 404


def test_a_signin_nonce_is_single_use(client, gate_fakes, key):
    body = client.post("/gate/signin/options", headers=OK).json()
    cred = key.assertion(_challenge(body["options"]))
    assert client.post("/gate/signin/verify", headers=OK,
                       json={"nonce": body["nonce"], "credential": cred}).status_code == 200
    assert client.post("/gate/signin/verify", headers=OK,
                       json={"nonce": body["nonce"], "credential": cred}).status_code == 403


# --------------------------------------------------------------------------- the real app
def test_the_real_app_isolates_the_approval_host():
    import app as paperclip
    on_gate = TestClient(paperclip.app, base_url=GATE)
    r = on_gate.get("/")
    assert r.status_code == 200 and "Approvals" in r.text           # not the dashboard login
    assert on_gate.get("/health").status_code == 404
    assert on_gate.get("/dashboard").status_code == 404
    on_railway = TestClient(paperclip.app, base_url=RAILWAY)
    assert on_railway.get("/gate/").status_code == 404
    assert on_railway.get("/gate/", headers={"x-forwarded-host": P.APPROVAL_HOST}
                          ).status_code == 404
