"""Studio Social approval gate, step 2: the cutover's candidate sign-in and the pin
(spec section 11, CTO ruling 1; S2-A amendment accepted by Security on four
conditions, tests for conditions 1 to 3).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

  1. The candidate sign-in grants nothing: no session, no queue, no approval. It
     is only logged.
  2. The window takes exactly one registration. Any later attempt is refused and
     logged, and it voids the pin.
  3. pin_candidate() writes the pin constants from the log; the pin commit changes
     only those constants, PIN_CONFIRMED_BY_TP and the window close.
  Q1 (Security, 2026-12-16). A registration that fails verification while no key
     is registered is verify_failed: not an attempt, filed, at most 3. The 4th
     closes the window at run time; reopening takes a new window id in code. Any
     attempt after a registration still voids, and so does a candidate sign-in on
     any other credential id.
"""
from __future__ import annotations

import base64
import difflib
import importlib.util
import json
import os
import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import social_gate_page as P
from services import social_gate_passkey as passkey
from services import social_gate_release as R
from services.social_gate_db import get_db
from tests import social_gate_helpers as H

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSKEY_FILE = os.path.join(_REPO, "services", "social_gate_passkey.py")
OK = {"origin": P.ORIGIN, "user-agent": "iPhone Safari"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    monkeypatch.setattr(passkey, "PIN_CONFIRMED_BY_TP", False)
    monkeypatch.setattr(passkey, "REGISTRATION_WINDOW_OPEN", True)
    H.clock(monkeypatch)
    app = FastAPI()
    app.include_router(P.router)
    app.add_middleware(P.ApprovalHostIsolation)
    return TestClient(app, base_url="https://" + P.APPROVAL_HOST)


@pytest.fixture
def brief(monkeypatch):
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append(title) or True)
    return lines


def _challenge(options):
    return base64.urlsafe_b64decode(options["challenge"] + "==")


def _register(client, soft, headers=OK):
    o = client.post("/gate/register/options", headers=headers)
    if o.status_code != 200:
        return o
    o = o.json()
    return client.post("/gate/register/verify", headers=headers, json={
        "nonce": o["nonce"], "credential": soft.registration(_challenge(o["options"]))})


def _candidate(client, soft, **kw):
    o = client.post("/gate/register/candidate/options", headers=OK)
    assert o.status_code == 200, o.text
    o = o.json()
    assert o["options"]["allowCredentials"][0]["id"] == H.b64url(soft.cred_id)
    return client.post("/gate/register/candidate/verify", headers=OK, json={
        "nonce": o["nonce"], "credential": soft.assertion(_challenge(o["options"]), **kw)})


def _log():
    return get_db().registrations_all()


# --------------------------------------------------------------------------- condition 1
def test_the_candidate_sign_in_is_logged_and_grants_nothing(client, gate_fakes):
    H.write_reply(message="SECRET-WORDS")
    soft = H.SoftKey()
    assert _register(client, soft).status_code == 200
    r = _candidate(client, soft)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["logged"] is True
    # No session: no cookie, no session row, no sign count recorded.
    assert "set-cookie" not in r.headers
    db = get_db()
    assert db.sessions == {} and db.sign_counts == []
    # No queue.
    page = client.get("/")
    assert "SECRET-WORDS" not in page.text and "Sign in" in page.text
    assert client.post("/gate/approve/options", headers=OK, json={}).status_code == 404
    # No approval: nothing is pinned, so nothing can approve.
    assert passkey.approvals_enabled() is False
    with pytest.raises(R.GateRefused):
        R.begin_approval(H.ref_of(H.write_reply("dm2")), H.NOW)
    # Only logged: time, result, credential and user agent.
    row = _log()[-1]
    assert row["outcome"] == passkey.CANDIDATE_OK and row["at"] == H.NOW
    assert row["credential_id"] == H.b64url(soft.cred_id) and row["user_agent"] == "iPhone Safari"


def test_a_failed_candidate_sign_in_is_logged_and_grants_nothing(client, gate_fakes):
    soft = H.SoftKey()
    _register(client, soft)
    other = H.SoftKey()
    other.cred_id = soft.cred_id                      # right id, wrong private key
    r = _candidate(client, other)
    assert r.status_code == 403 and "set-cookie" not in r.headers
    assert _log()[-1]["outcome"] == passkey.CANDIDATE_REFUSED
    r = _candidate(client, soft, uv=False)
    assert r.status_code == 403
    assert get_db().sessions == {}
    with pytest.raises(passkey.PasskeyRefused, match="0 successful candidate"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


def test_there_is_no_candidate_sign_in_before_a_registration(client, gate_fakes):
    assert client.post("/gate/register/candidate/options", headers=OK).status_code == 409


def test_the_candidate_routes_404_once_a_key_is_pinned(client, gate_fakes, monkeypatch):
    H.SoftKey().pin(monkeypatch)
    for p in ("/gate/register/candidate/options", "/gate/register/candidate/verify"):
        assert client.post(p, headers=OK, json={}).status_code == 404


def test_the_candidate_sign_in_needs_the_exact_origin(client, gate_fakes):
    soft = H.SoftKey()
    _register(client, soft)
    assert client.post("/gate/register/candidate/options",
                       headers={"origin": "https://evil.test"}).status_code == 404


# --------------------------------------------------------------------------- condition 2
def test_the_window_takes_exactly_one_registration(client, gate_fakes, brief):
    first = H.SoftKey()
    assert _register(client, first).status_code == 200
    second = H.SoftKey()
    r = _register(client, second, headers={**OK, "user-agent": "Someone else"})
    assert r.status_code == 403
    log = _log()
    assert [x["outcome"] for x in log] == ["registered", "refused"]
    assert log[1]["user_agent"] == "Someone else" and log[1]["at"] == H.NOW
    assert any("second passkey registration" in t for t in brief)


def test_a_later_registration_with_a_valid_credential_is_refused_and_logged(client, gate_fakes):
    """Even a correctly signed second registration (a nonce taken before the first
    one landed) is refused, logged with its credential, and never registered."""
    first, second = H.SoftKey(), H.SoftKey()
    o2 = client.post("/gate/register/options", headers=OK).json()   # second's ceremony starts
    assert _register(client, first).status_code == 200
    r = client.post("/gate/register/verify", headers=OK, json={
        "nonce": o2["nonce"], "credential": second.registration(_challenge(o2["options"]))})
    assert r.status_code == 403
    log = _log()
    assert [x["outcome"] for x in log] == ["registered", "refused"]
    assert log[1]["credential_id"] == H.b64url(second.cred_id)


def test_a_later_attempt_voids_the_pin_even_after_the_candidate_sign_in(client, gate_fakes):
    soft = H.SoftKey()
    _register(client, soft)
    assert _candidate(client, soft).status_code == 200
    passkey.pin_candidate(_log(), said_at=H.NOW)                    # would pin here
    _register(client, H.SoftKey())                                   # a later attempt
    with pytest.raises(passkey.PasskeyRefused, match="2 registration attempts"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


# --------------------------------------------------------------------------- condition 3
def _good_log(client):
    soft = H.SoftKey()
    assert _register(client, soft).status_code == 200
    assert _candidate(client, soft).status_code == 200
    reg = next(r for r in _log() if r["outcome"] == "registered")
    return soft, reg, _log()


def _open_source():
    """The passkey module as shipped (window closed Dec 25, 2026, nothing pinned),
    reopened in its one window line, as a pin would first need. The pin tests run
    on exactly this file."""
    src = open(PASSKEY_FILE, encoding="utf-8").read()
    assert src.count("\nREGISTRATION_WINDOW_OPEN = False\n") == 1
    assert src.count("\nREGISTRATION_WINDOW_OPEN = True\n") == 0
    return src.replace("\nREGISTRATION_WINDOW_OPEN = False\n",
                       "\nREGISTRATION_WINDOW_OPEN = True\n")


def _open_copy(target):
    target.write_text(_open_source())


def _load(path):
    spec = importlib.util.spec_from_file_location("pinned_passkey_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pin_candidate_writes_only_the_three_pin_lines_from_the_log(client, gate_fakes, tmp_path):
    soft, reg, log = _good_log(client)
    target = tmp_path / "social_gate_passkey.py"
    _open_copy(target)
    before = target.read_text().splitlines()
    pin = passkey.pin_candidate(log, said_at=H.later(minutes=2), write_to=str(target))
    after = target.read_text().splitlines()
    changed = [ln for ln in difflib.unified_diff(before, after, lineterm="", n=0)
               if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]
    assert sorted(changed) == sorted([
        "-PINNED_CREDENTIAL: Optional[Dict[str, str]] = None",
        "+PINNED_CREDENTIAL: Optional[Dict[str, str]] = {"
        f"\"credential_id\": \"{reg['credential_id']}\", \"public_key\": \"{reg['public_key']}\"}}",
        "-PIN_CONFIRMED_BY_TP = False", "+PIN_CONFIRMED_BY_TP = True",
        "-REGISTRATION_WINDOW_OPEN = True", "+REGISTRATION_WINDOW_OPEN = False"])
    assert pin == {"credential_id": reg["credential_id"], "public_key": reg["public_key"]}
    pinned = _load(str(target))
    assert pinned.PINNED_CREDENTIAL == pin and pinned.PIN_CONFIRMED_BY_TP is True
    assert pinned.registration_open() is False and pinned.approvals_enabled() is True


def test_the_pinned_key_from_the_log_approves_and_nothing_else_does(client, gate_fakes,
                                                                    monkeypatch, tmp_path):
    soft, reg, log = _good_log(client)
    target = tmp_path / "p.py"
    _open_copy(target)
    passkey.pin_candidate(log, said_at=H.NOW, write_to=str(target))
    pinned = _load(str(target))
    for name in ("PINNED_CREDENTIAL", "PIN_CONFIRMED_BY_TP", "REGISTRATION_WINDOW_OPEN"):
        monkeypatch.setattr(passkey, name, getattr(pinned, name))
    H.install_zernio(monkeypatch)
    path = H.write_reply()
    assert H.approve(soft, H.ref_of(path))["released"] is True
    with pytest.raises(R.GateRefused):
        H.approve(H.SoftKey(), H.ref_of(H.write_reply("dm9", message="Other.")))
    assert client.get("/gate/register").status_code == 404


@pytest.mark.parametrize("mutate,match", [
    (lambda log: [r for r in log if r["outcome"] != passkey.CANDIDATE_OK], "0 successful"),
    (lambda log: log + [dict(log[-1])], "2 successful"),
    (lambda log: [dict(r, credential_id="other") if r["outcome"] == passkey.CANDIDATE_OK
                  else r for r in log], "0 successful"),
    (lambda log: [dict(r, at=H.later(minutes=-5)) if r["outcome"] == passkey.CANDIDATE_OK
                  else r for r in log], "right after"),
    (lambda log: [dict(r, public_key="bad key!") if r["outcome"] == "registered" else r
                  for r in log], "base64url"),
])
def test_pin_candidate_refuses_and_writes_nothing(client, gate_fakes, tmp_path, mutate, match):
    _, _, log = _good_log(client)
    target = tmp_path / "p.py"
    _open_copy(target)
    before = target.read_bytes()
    with pytest.raises(passkey.PasskeyRefused, match=match):
        passkey.pin_candidate(mutate(log), said_at=H.NOW, write_to=str(target))
    assert target.read_bytes() == before


def test_the_pin_tool_runs_pin_candidate_from_an_exported_log(client, gate_fakes, tmp_path,
                                                              monkeypatch):
    from tools import gate_pin
    _, reg, log = _good_log(client)
    rows = [{**r, "at": r["at"].isoformat()} for r in log]
    (tmp_path / "log.json").write_text(json.dumps(rows))
    target = tmp_path / "p.py"
    _open_copy(target)
    monkeypatch.setattr(gate_pin, "PASSKEY_FILE", str(target))
    assert gate_pin.main(["gate_pin", str(tmp_path / "log.json"), "2027-01-04T09:01:00-06:00"]) == 0
    assert _load(str(target)).PINNED_CREDENTIAL["credential_id"] == reg["credential_id"]
    _open_copy(target)
    assert gate_pin.main(["gate_pin", str(tmp_path / "log.json"), "2027-01-04T12:00:00-06:00"]) == 3
    assert target.read_text() == _open_source()


def test_the_shipped_window_is_closed_and_nothing_is_pinned():
    """Dec 25, 2026: Michael, "I don't want an approval gate, I want them to auto
    post." Release by rules is back on, so the per-piece approval page is not the
    release step and the w2 window is closed again. Nothing pinned, nothing
    confirmed, so nothing approves and nothing registers."""
    src = open(PASSKEY_FILE, encoding="utf-8").read()
    assert "\nREGISTRATION_WINDOW_OPEN = False\n" in src
    assert '\nREGISTRATION_WINDOW_ID = "2026-12-24-w2"\n' in src
    assert "\nPINNED_CREDENTIAL: Optional[Dict[str, str]] = None\n" in src
    assert "\nPIN_CONFIRMED_BY_TP = False\n" in src
    assert passkey.REGISTRATION_WINDOW_OPEN is False
    assert passkey.REGISTRATION_WINDOW_ID == "2026-12-24-w2"
    assert passkey.PINNED_CREDENTIAL is None and passkey.PIN_CONFIRMED_BY_TP is False
    assert passkey.registration_open() is False
    assert passkey.approvals_enabled() is False


def test_a_closed_window_cannot_be_pinned():
    """The pin commit needs the window open: once closed (as the pin commit leaves
    it), pin_source refuses to pin again."""
    closed = _open_source().replace("\nREGISTRATION_WINDOW_OPEN = True\n",
                                    "\nREGISTRATION_WINDOW_OPEN = False\n")
    with pytest.raises(passkey.PasskeyRefused):
        passkey.pin_source(closed, {"credential_id": "A" * 22, "public_key": "B" * 100})


def test_w1_rows_count_for_nothing_in_the_shipped_w2_window():
    """Rows logged under the Dec 17 window (w1) count for nothing in the shipped
    window: not as a registration, not as an attempt that voids, not as a candidate
    sign-in, not as failures that close the window."""
    assert passkey.REGISTRATION_WINDOW_ID == "2026-12-24-w2"
    w1 = "2026-12-17-w1"
    w1_rows = ([{"outcome": "registered", "credential_id": "CCCC", "public_key": "DDDD",
                 "window_id": w1, "at": H.NOW},
                {"outcome": "refused", "window_id": w1, "at": H.NOW},
                {"outcome": passkey.CANDIDATE_OTHER, "window_id": w1, "at": H.NOW},
                {"outcome": passkey.CANDIDATE_OK, "credential_id": "AAAA", "window_id": w1,
                 "at": H.NOW}]
               + [{"outcome": passkey.VERIFY_FAILED, "window_id": w1}
                  for _ in range(passkey.MAX_VERIFY_FAILURES + 1)])
    assert passkey.this_window(w1_rows) == []
    assert passkey.window_spent(w1_rows) is False
    with pytest.raises(passkey.PasskeyRefused, match="0 registration attempts"):
        passkey.the_one_registration(w1_rows)
    reg = {"outcome": "registered", "credential_id": "AAAA", "public_key": "BBBB",
           "window_id": passkey.REGISTRATION_WINDOW_ID, "at": H.NOW}
    assert passkey.the_one_registration(w1_rows + [reg]) == reg
    # w1's successful candidate sign-in on the same credential id does not stand in
    # for one in w2.
    with pytest.raises(passkey.PasskeyRefused, match="0 successful"):
        passkey.pin_candidate(w1_rows + [reg], said_at=H.NOW)


def test_a_reopened_file_is_pinnable_in_exactly_three_lines():
    src = _open_source()
    out = passkey.pin_source(src, {"credential_id": "A" * 22, "public_key": "B" * 100})
    diff = [i for i, (a, b) in enumerate(zip(src.split("\n"), out.split("\n"))) if a != b]
    assert len(diff) == 3 and len(src.split("\n")) == len(out.split("\n"))


# --------------------------------------------------------------------------- Q1
def _bad_register(client, soft):
    """A registration ceremony whose response doesn't verify (wrong challenge)."""
    o = client.post("/gate/register/options", headers=OK)
    assert o.status_code == 200, o.text
    o = o.json()
    return client.post("/gate/register/verify", headers=OK, json={
        "nonce": o["nonce"], "credential": soft.registration(b"not-the-challenge" * 2)})


def test_one_failed_verification_then_a_good_registration_pins(client, gate_fakes, brief,
                                                               tmp_path):
    soft = H.SoftKey()
    r = _bad_register(client, soft)
    assert r.status_code == 403 and r.json()["window_closed"] is False
    assert _log()[-1]["outcome"] == passkey.VERIFY_FAILED
    assert any("failed verification (1 of 3" in t for t in brief)
    assert _register(client, soft).status_code == 200
    assert _candidate(client, soft).status_code == 200
    target = tmp_path / "p.py"
    _open_copy(target)
    pin = passkey.pin_candidate(_log(), said_at=H.NOW, write_to=str(target))
    assert pin["credential_id"] == H.b64url(soft.cred_id)
    assert [x["outcome"] for x in _log()] == [passkey.VERIFY_FAILED, "registered",
                                              passkey.CANDIDATE_OK]


def test_three_failures_keep_the_window_open_and_the_fourth_closes_it(client, gate_fakes,
                                                                      brief):
    soft = H.SoftKey()
    for n in (1, 2, 3):
        r = _bad_register(client, soft)
        assert r.status_code == 403 and r.json()["window_closed"] is False, n
        assert client.get("/gate/register").status_code == 200
    r = _bad_register(client, soft)
    assert r.status_code == 403 and r.json()["window_closed"] is True
    assert any("4 of 3" in t and "window is now closed" in t for t in brief)
    # Closed at run time: every registration route is a 404, register.js included.
    assert client.get("/gate/register").status_code == 404
    assert client.get("/gate/register.js").status_code == 404
    for p in ("/gate/register/options", "/gate/register/verify",
              "/gate/register/candidate/options", "/gate/register/candidate/verify"):
        assert client.post(p, headers=OK, json={}).status_code == 404, p
    with pytest.raises(passkey.PasskeyRefused, match="window closed"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


def test_reopening_takes_a_new_window_id_in_code(client, gate_fakes, monkeypatch, tmp_path):
    soft = H.SoftKey()
    for _ in range(4):
        _bad_register(client, soft)
    assert client.get("/gate/register").status_code == 404
    first_window = passkey.REGISTRATION_WINDOW_ID
    monkeypatch.setattr(passkey, "REGISTRATION_WINDOW_ID", "2027-01-05-w2")
    assert client.get("/gate/register").status_code == 200
    assert _register(client, soft).status_code == 200
    assert _candidate(client, soft).status_code == 200
    target = tmp_path / "p.py"
    _open_copy(target)
    assert passkey.pin_candidate(_log(), said_at=H.NOW,
                                 write_to=str(target))["credential_id"] == H.b64url(soft.cred_id)
    assert [r["window_id"] for r in _log()] == [first_window] * 4 + ["2027-01-05-w2"] * 2


def test_a_failure_after_a_registration_is_not_verify_failed_it_voids(client, gate_fakes):
    """Once a key is registered, any registration attempt, even one that would
    fail verification, is refused and voids the pin."""
    soft = H.SoftKey()
    assert _register(client, soft).status_code == 200
    assert _candidate(client, soft).status_code == 200
    r = client.post("/gate/register/verify", headers=OK, json={"nonce": "x", "credential": {}})
    assert r.status_code == 403
    assert _log()[-1]["outcome"] == "refused"
    with pytest.raises(passkey.PasskeyRefused, match="2 registration attempts"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


@pytest.mark.parametrize("route", ["/gate/register/options", "/gate/register/verify"])
def test_any_registration_route_after_a_registration_voids(client, gate_fakes, route):
    soft = H.SoftKey()
    assert _register(client, soft).status_code == 200
    assert _candidate(client, soft).status_code == 200
    assert client.post(route, headers=OK, json={}).status_code == 403
    with pytest.raises(passkey.PasskeyRefused, match="2 registration attempts"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


def test_a_candidate_sign_in_on_another_credential_voids(client, gate_fakes, brief):
    soft = H.SoftKey()
    assert _register(client, soft).status_code == 200
    o = client.post("/gate/register/candidate/options", headers=OK).json()
    other = H.SoftKey()                                     # a different credential id
    r = client.post("/gate/register/candidate/verify", headers=OK, json={
        "nonce": o["nonce"], "credential": other.assertion(_challenge(o["options"]))})
    assert r.status_code == 403 and r.json()["pin_void"] is True
    assert _log()[-1]["outcome"] == passkey.CANDIDATE_OTHER
    assert any("credential other than the registered one" in t for t in brief)
    # A good candidate sign-in afterwards doesn't rescue it: the pin is void.
    o = client.post("/gate/register/candidate/options", headers=OK)
    assert o.status_code == 409
    with pytest.raises(passkey.PasskeyRefused, match="2 registration attempts"):
        passkey.pin_candidate(_log(), said_at=H.NOW)


def test_verify_failed_rows_are_not_attempts_and_old_windows_count_for_nothing():
    reg = {"outcome": "registered", "credential_id": "AAAA", "public_key": "BBBB",
           "window_id": passkey.REGISTRATION_WINDOW_ID, "at": H.NOW}
    fails = [{"outcome": passkey.VERIFY_FAILED, "window_id": passkey.REGISTRATION_WINDOW_ID}
             for _ in range(3)]
    assert passkey.the_one_registration(fails + [reg]) == reg
    old = [dict(reg, window_id="old-window", credential_id="CCCC"),
           {"outcome": "refused", "window_id": "old-window"}]
    assert passkey.the_one_registration(old + [reg]) == reg
    with pytest.raises(passkey.PasskeyRefused, match="window closed"):
        passkey.the_one_registration(fails + fails[:1] + [reg])


# --------------------------------------------------------------------------- the sitting's id check
def test_the_success_screen_shows_the_first_6_characters_of_the_id_and_nothing_else(client,
                                                                                   gate_fakes):
    """At the sitting Michael reads aloud the first 6 characters of the credential
    id on his screen; Security checks them against the pin and the export."""
    soft = H.SoftKey()
    r = _register(client, soft)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"registered", "at", "credential_id_starts"}
    full = H.b64url(soft.cred_id)
    assert body["credential_id_starts"] == full[:6] and len(full) > 6
    logged = next(x for x in _log() if x["outcome"] == "registered")
    assert logged["credential_id"].startswith(body["credential_id_starts"])
    assert full not in r.text and logged["public_key"] not in r.text
    js = open(os.path.join(_REPO, "static", "social_gate", "register.js"),
              encoding="utf-8").read()
    assert '"Credential ID starts with: " + res.credential_id_starts' in js
    assert "res.public_key" not in js and "res.credential_id +" not in js
