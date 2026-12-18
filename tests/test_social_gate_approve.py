"""Studio Social approval gate, step 2: approving and releasing (spec section 9,
tests 1, 2, 4, 5, 6, 7, 8, 11, 17 and 20).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

The passkey is a software P-256 key (tests/social_gate_helpers.SoftKey) making
real WebAuthn assertions that py_webauthn verifies for real. Zernio is a fake
transport behind the lock; avo-telemetry and the gate's tables are in memory. The
clock is fixed. Nothing touches the network and nothing texts anyone.
"""
from __future__ import annotations

import base64
import json

import pytest

from services import social_gate_fingerprint as F
from services import social_gate_passkey as passkey
from services import social_gate_release as R
from services import social_gate_store as st
from services.social_gate_db import get_db
from tests import social_gate_helpers as H
from tools import zernio_lock as L


@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


@pytest.fixture
def zernio(monkeypatch):
    return H.install_zernio(monkeypatch)


def _approve_calls(fz):
    return [(m, u, kw.get("json")) for m, u, kw in fz.calls if u.endswith("/review")]


def _submitted(gate_fakes, zernio, **kw):
    """A Zernio item written, passed by Iris and submitted by the gate's own tick."""
    path = H.write_zernio(**kw)
    H.iris_pass(gate_fakes, path)
    tick = R.run_gate_tick(H.NOW)
    assert tick["submitted"] == 1, tick
    li = st.load_item(path)
    assert li.state == "submitted" and li.packet["zernio_post_id"]
    return path, li


def _start(path):
    start = R.begin_approval(H.ref_of(path), H.NOW)
    challenge = base64.urlsafe_b64decode(start["options"]["challenge"] + "==")
    return start["nonce"], challenge


# --------------------------------------------------------------------------- the happy paths
def test_zernio_post_is_approved_in_zernio_only_after_a_valid_signature(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    assert _approve_calls(zernio) == []
    r = H.approve(key, H.ref_of(path))
    assert r["released"] is True
    calls = _approve_calls(zernio)
    assert len(calls) == 1
    assert calls[0][1].endswith(f"/posts/{li.packet['zernio_post_id']}/review")
    assert calls[0][2] == {"decision": "approve"}
    assert st.load_item(path).state == "approved"
    rows = get_db().approvals_for(li.fingerprint)
    assert len(rows) == 1 and rows[0]["fingerprints"] == [li.fingerprint]


def test_dm_reply_is_sent_only_after_a_valid_signature(gate_fakes, zernio, key):
    path = H.write_reply()
    assert H.approve(key, H.ref_of(path))["released"] is True
    sends = [(u, kw["json"]) for m, u, kw in zernio.calls if m == "POST"]
    assert len(sends) == 1 and sends[0][0].endswith("/inbox/conversations/conv1/messages")
    assert sends[0][1] == {"accountId": "acct9", "message": "Here is the link."}
    assert st.load_item(path).state == "sent"


def test_comment_reply_is_sent_only_after_a_valid_signature(gate_fakes, zernio, key):
    path = H.write_reply("cm1", kind="comment", in_reply_to="c1")
    assert H.approve(key, H.ref_of(path))["released"] is True
    sends = [kw["json"] for m, u, kw in zernio.calls if m == "POST"]
    assert sends == [{"accountId": "acct9", "message": "Here is the link.", "commentId": "c1"}]


# --------------------------------------------------------------------------- test 1
@pytest.mark.parametrize("change", ["words", "first_comment", "image_byte", "target", "slot"])
def test_changing_any_fingerprint_field_voids_the_approval(gate_fakes, zernio, key, change):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path)
    li = st.load_item(path)
    st.set_state(li, "submitted", extra={"zernio_post_id": "post-x"})
    zernio.posts["post-x"] = {"_id": "post-x", "status": "pending_approval"}
    nonce, challenge = _start(path)
    folder = path.rsplit("/", 1)[0]
    packet = json.loads(gate_fakes.files[path])
    body = packet["zernio"]["body"]
    if change == "words":
        body["content"] += "!"
    elif change == "first_comment":
        body["platforms"][0]["platformSpecificData"]["firstComment"] = "Other CTA."
    elif change == "target":
        body["platforms"][0]["accountId"] = "acct-other"
    elif change == "slot":
        body["scheduledFor"] = "2027-01-06T10:00:00"
    if change == "image_byte":
        name = packet["images"][0]["file"]
        gate_fakes.files[f"{folder}/{name}"] = H.PNG + b"!"
    gate_fakes.files[path] = json.dumps(packet).encode()
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge), now=H.NOW)
    assert _approve_calls(zernio) == []
    assert get_db().approvals_for(li.fingerprint) == []
    assert get_db().approvals == []                  # no approval record written


def test_an_approval_of_the_old_fingerprint_moves_nothing_after_a_change(gate_fakes, zernio, key):
    """An approved export item whose words change afterwards is not released."""
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    old = st.load_item(path).fingerprint
    H.approve(key, H.ref_of(path))
    assert R.verified_approval_for(old) is not None
    H.set_label(gate_fakes, path, export={**json.loads(gate_fakes.files[path])["export"],
                                          "text": "New words."}, state="drafted")
    li = st.load_item(path)
    assert li.fingerprint != old and R.verified_approval_for(li.fingerprint) is None


# --------------------------------------------------------------------------- test 2
def test_an_iris_pass_naming_another_image_is_not_iris_passed(gate_fakes, zernio, key):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path, sha="c" * 64)
    tick = R.run_gate_tick(H.NOW)
    li = st.load_item(path)
    assert li.state == "drafted" and not li.iris_ok and tick["submitted"] == 0
    assert "different image" in li.iris_problem
    assert zernio.writes() == []


def test_an_iris_send_back_returns_the_item(gate_fakes, zernio, key):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path, verdict="send_back")
    R.run_gate_tick(H.NOW)
    assert st.load_item(path).state == "returned" and zernio.writes() == []


def test_an_item_without_iris_pass_cannot_be_approved(gate_fakes, zernio, key):
    path = H.write_export("e1")
    with pytest.raises(R.GateRefused):
        R.begin_approval(H.ref_of(path), H.NOW)


# --------------------------------------------------------------------------- test 4
@pytest.mark.parametrize("kind", ["dm", "comment"])
def test_a_reply_approved_before_a_new_inbound_message_is_not_sent(gate_fakes, zernio, key, kind):
    path = H.write_reply("r1", kind=kind, in_reply_to="m1" if kind == "dm" else "c1")
    nonce, challenge = _start(path)
    if kind == "dm":
        zernio.messages.append({"id": "m2", "direction": "incoming",
                                "createdAt": "2027-01-04T14:30:00Z"})
    else:
        zernio.thread_comments.append({"id": "c2", "createdTime": "2027-01-04T14:30:00Z"})
    with pytest.raises(R.GateRefused, match="new message"):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert st.load_item(path).state == "returned"


def test_a_reply_whose_thread_cannot_be_read_is_not_sent(gate_fakes, zernio, key, monkeypatch):
    path = H.write_reply()
    nonce, challenge = _start(path)
    monkeypatch.setattr(L, "conversation_messages", lambda cid: (_ for _ in ()).throw(
        RuntimeError("down")))
    with pytest.raises(R.GateRefused, match="can't be read"):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []


# --------------------------------------------------------------------------- test 5
def test_a_dm_draft_unapproved_after_24_hours_is_not_sent_and_reported_once(
        gate_fakes, zernio, key, monkeypatch):
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append((kind, title, kw)) or True)
    path = H.write_reply(created=H.NOW)
    nonce, challenge = _start(path)
    late = H.later(hours=25)
    with pytest.raises(R.GateRefused, match="expired"):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge), now=late)
    R.run_gate_tick(late)
    R.run_gate_tick(H.later(hours=26))
    expired = [ln for ln in lines if "expired" in ln[1]]
    assert len(expired) == 1 and expired[0][0] == "gate"
    assert st.load_item(path).state == "returned"
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    with pytest.raises(R.GateRefused):
        R.begin_approval(H.ref_of(path), late)


# --------------------------------------------------------------------------- test 6
def test_a_missing_signature_moves_nothing(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    nonce, _ = _start(path)
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=None, now=H.NOW)
    assert _approve_calls(zernio) == []
    assert get_db().approvals == []                  # no approval record written


def test_a_wrong_key_moves_nothing(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    nonce, challenge = _start(path)
    other = H.SoftKey()
    other.cred_id = key.cred_id                        # same id, different private key
    with pytest.raises(R.GateRefused, match="signature"):
        R.verify_and_release(nonce=nonce, credential=other.assertion(challenge), now=H.NOW)
    assert _approve_calls(zernio) == [] and get_db().approvals_for(li.fingerprint) == []


def test_a_replayed_signature_moves_nothing(gate_fakes, zernio, key):
    path = H.write_reply()
    nonce, challenge = _start(path)
    cred = key.assertion(challenge)
    assert R.verify_and_release(nonce=nonce, credential=cred, now=H.NOW)["released"]
    with pytest.raises(R.GateRefused, match="unknown, used or expired"):
        R.verify_and_release(nonce=nonce, credential=cred, now=H.NOW)
    assert len([c for c in zernio.calls if c[0] == "POST"]) == 1


def test_a_signature_over_another_fingerprint_moves_nothing(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    nonce, _ = _start(path)
    from services.social_gate_db import NONCE_TTL
    expiry = (H.NOW + NONCE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    wrong = F.approval_challenge(item_ids=[li.item_id], fingerprints=["d" * 64],
                                 nonce=nonce, expiry=expiry)
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=key.assertion(wrong), now=H.NOW)
    assert _approve_calls(zernio) == []
    assert get_db().approvals == []                  # no approval record written


def test_zernio_approve_is_for_the_post_id_in_the_verified_record(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    pid = li.packet["zernio_post_id"]
    H.approve(key, H.ref_of(path))
    row = get_db().approvals_for(li.fingerprint)[0]
    assert row["post_id"] == pid
    urls = [u for _, u, _ in _approve_calls(zernio)]
    assert len(urls) == 1 and urls[0].endswith(f"/posts/{pid}/review")


def test_zernio_copy_changed_in_the_dashboard_is_not_approved(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    zernio.posts[li.packet["zernio_post_id"]]["content"] = "Edited in Zernio."
    with pytest.raises(R.GateRefused, match="doesn't match"):
        H.approve(key, H.ref_of(path))
    assert _approve_calls(zernio) == []


def test_zernio_copy_with_foreign_media_is_not_approved(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    zernio.posts[li.packet["zernio_post_id"]]["mediaItems"] = [
        {"url": "https://elsewhere.example.test/x.png", "type": "image"}]
    with pytest.raises(R.GateRefused):
        H.approve(key, H.ref_of(path))
    assert _approve_calls(zernio) == []


# --------------------------------------------------------------------------- test 7
def test_a_hand_edited_state_label_moves_nothing(gate_fakes, zernio, key):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    H.set_label(gate_fakes, path, state="approved")
    r = R.release_pack("wd", H.WEEK, "week-of-2027-01-04", now=H.NOW)
    assert r["released"] is False
    path2 = H.write_zernio()
    H.iris_pass(gate_fakes, path2)
    H.set_label(gate_fakes, path2, state="approved", zernio_post_id="post-z")
    R.run_gate_tick(H.NOW)
    assert _approve_calls(zernio) == []


def test_a_hand_edited_image_moves_nothing(gate_fakes, zernio, key):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    H.approve(key, H.ref_of(path))
    folder = path.rsplit("/", 1)[0]
    gate_fakes.files[f"{folder}/e1.png"] = H.PNG + b"swapped after approval"
    H.set_label(gate_fakes, path, state="approved")
    assert R.release_pack("wd", H.WEEK, "week-of-2027-01-04", now=H.NOW)["released"] is False


def test_a_hand_written_iris_pass_for_other_bytes_moves_nothing(gate_fakes, zernio, key):
    path = H.write_zernio()
    folder = path.rsplit("/", 1)[0]
    gate_fakes.files[f"{folder}/z1.png"] = H.PNG + b"other"
    H.iris_pass(gate_fakes, path, sha=F.sha256_hex(H.PNG))   # names the old bytes
    R.run_gate_tick(H.NOW)
    assert st.load_item(path).state == "drafted" and zernio.writes() == []


def test_a_hand_edited_packet_fingerprint_label_is_ignored(gate_fakes, zernio, key):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    real = st.load_item(path).fingerprint
    H.set_label(gate_fakes, path, fingerprint="e" * 64)
    assert st.load_item(path).fingerprint == real


# --------------------------------------------------------------------------- test 8 (runtime)
def test_an_expired_challenge_moves_nothing(gate_fakes, zernio, key):
    path = H.write_reply()
    nonce, challenge = _start(path)
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge),
                             now=H.later(minutes=6))
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


def test_missing_user_verification_moves_nothing(gate_fakes, zernio, key):
    path = H.write_reply()
    nonce, challenge = _start(path)
    with pytest.raises(R.GateRefused, match="user verification"):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge, uv=False), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


@pytest.mark.parametrize("kw", [{"origin": "https://approve.automotiveintelligence.io.evil.test"},
                                {"origin": "https://paperclip.up.railway.app"},
                                {"rp_id": "evil.test"},
                                {"rp_id": "automotiveintelligence.io"},
                                {"type_": "webauthn.create"}])
def test_the_wrong_origin_or_rpid_moves_nothing(gate_fakes, zernio, key, kw):
    path = H.write_reply()
    nonce, challenge = _start(path)
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge, **kw), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


def test_a_sign_count_going_backwards_moves_nothing(gate_fakes, zernio, key):
    get_db().add_sign_count(10, H.NOW)
    path = H.write_reply()
    nonce, challenge = _start(path)
    with pytest.raises(R.GateRefused, match="sign count"):
        R.verify_and_release(nonce=nonce, credential=key.assertion(challenge, sign_count=9),
                             now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


def test_a_second_credential_moves_nothing(gate_fakes, zernio, key):
    path = H.write_reply()
    nonce, challenge = _start(path)
    second = H.SoftKey()
    with pytest.raises(R.GateRefused, match="pinned credential"):
        R.verify_and_release(nonce=nonce, credential=second.assertion(challenge), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


def test_a_signature_for_one_item_used_on_another_moves_nothing(gate_fakes, zernio, key):
    a = H.write_reply("dmA", in_reply_to="m1")
    b = H.write_reply("dmB", in_reply_to="m1", message="Different words.")
    nonce_a, challenge_a = _start(a)
    nonce_b, _ = _start(b)
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce_b, credential=key.assertion(challenge_a), now=H.NOW)
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert st.load_item(b).state == "drafted"
    assert get_db().approvals == []                  # no approval record written


def test_a_signin_assertion_is_never_an_approval(gate_fakes, zernio, key):
    path = H.write_reply()
    nonce, _ = _start(path)
    signin = F.signin_challenge(nonce=nonce, expiry="2027-01-04T15:05:00Z")
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=key.assertion(signin), now=H.NOW)
    assert get_db().approvals == []                  # no approval record written


def test_the_approve_call_is_refused_from_anywhere_but_verify_and_release(gate_fakes, zernio):
    with pytest.raises(L.ZernioLockRefused, match="reachable only"):
        L.approve_post("post1")

    def verify_and_release():                    # right name, wrong module
        return L.approve_post("post1")
    with pytest.raises(L.ZernioLockRefused, match="reachable only"):
        verify_and_release()
    for fn, args in ((L.send_dm_reply, ("c1", "a1", "hi")),
                     (L.send_comment_reply, ("p1", "a1", "c1", "hi")),
                     (L.pull_back_post, ("post1",))):
        with pytest.raises(L.ZernioLockRefused, match="reachable only"):
            fn(*args)
    assert zernio.calls == []


def test_an_approval_record_is_written_only_by_verify_and_release(gate_fakes):
    from services.social_gate_db import GateDBError
    with pytest.raises(GateDBError):
        get_db().insert_approval({}, H.NOW)


# --------------------------------------------------------------------------- test 11 (R9)
@pytest.mark.parametrize("pin", [None, {}, {"credential_id": "", "public_key": ""},
                                 {"credential_id": "x"}, "not a dict"])
def test_an_empty_or_missing_pinned_key_approves_nothing(gate_fakes, zernio, key, monkeypatch, pin):
    path = H.write_reply()
    nonce, challenge = _start(path)
    cred = key.assertion(challenge)
    fp = st.load_item(path).fingerprint
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", pin)
    assert passkey.approvals_enabled() is False
    with pytest.raises(R.GateRefused):
        R.verify_and_release(nonce=nonce, credential=cred, now=H.NOW)
    with pytest.raises(R.GateRefused):
        R.begin_approval(H.ref_of(path), H.NOW)
    assert R.verified_approval_for(fp) is None
    assert [c for c in zernio.calls if c[0] == "POST"] == []
    assert get_db().approvals == []                  # no approval record written


def test_an_existing_approval_counts_for_nothing_once_the_key_is_unpinned(gate_fakes, zernio,
                                                                         key, monkeypatch):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    H.approve(key, H.ref_of(path))
    fp = st.load_item(path).fingerprint
    assert R.verified_approval_for(fp) is not None
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    assert R.verified_approval_for(fp) is None


def test_a_pinned_key_not_yet_confirmed_by_the_tp_approves_nothing(gate_fakes, zernio, key,
                                                                  monkeypatch):
    monkeypatch.setattr(passkey, "PIN_CONFIRMED_BY_TP", False)
    path = H.write_reply()
    with pytest.raises(R.GateRefused, match="pinned and confirmed"):
        R.begin_approval(H.ref_of(path), H.NOW)


def test_an_added_approver_condition_can_only_tighten(gate_fakes, zernio, key, monkeypatch):
    path = H.write_export("e1")
    H.iris_pass(gate_fakes, path)
    H.approve(key, H.ref_of(path))
    fp = st.load_item(path).fingerprint
    monkeypatch.setattr(passkey, "APPROVER_CONDITIONS", (lambda: False,))
    assert passkey.approvals_enabled() is False and R.verified_approval_for(fp) is None


def test_the_shipped_code_has_no_key_pinned_and_approves_nothing():
    """As merged, the gate is shut until Michael registers and the key is pinned."""
    import importlib
    fresh = importlib.reload(passkey)
    try:
        assert fresh.PINNED_CREDENTIAL is None and fresh.PIN_CONFIRMED_BY_TP is False
        assert fresh.approvals_enabled() is False
    finally:
        importlib.reload(passkey)


# --------------------------------------------------------------------------- test 17 (S2-B)
def test_a_key_that_always_reports_zero_is_accepted(gate_fakes, zernio, key):
    for i in range(3):
        path = H.write_export(f"e{i}", text=f"Post {i}.")
        H.iris_pass(gate_fakes, path)
        assert H.approve(key, H.ref_of(path))["approved"] is True
    assert get_db().max_sign_count() == 0


@pytest.mark.parametrize("stored,new,ok", [
    (0, 0, True), (0, 5, True), (5, 6, True),
    (5, 5, False), (5, 4, False), (5, 0, False)])
def test_sign_count_rule(stored, new, ok):
    assert passkey.sign_count_ok(stored, new) is ok


def test_a_count_that_does_not_increase_is_refused_end_to_end(gate_fakes, zernio, monkeypatch):
    key = H.SoftKey(always_zero=False)
    key.pin(monkeypatch)
    H.clock(monkeypatch)
    p1 = H.write_reply("dm1")
    assert H.approve(key, H.ref_of(p1))["approved"]          # count 1
    p2 = H.write_reply("dm2", message="Other words.")
    with pytest.raises(R.GateRefused, match="sign count"):
        H.approve(key, H.ref_of(p2), sign_count=1)
    with pytest.raises(R.GateRefused, match="sign count"):
        H.approve(key, H.ref_of(p2), sign_count=0)
    assert H.approve(key, H.ref_of(p2), sign_count=2)["approved"]


# --------------------------------------------------------------------------- test 20 (S2-E)
def test_a_post_whose_slot_is_under_20_minutes_away_is_not_approved_in_zernio(
        gate_fakes, zernio, key, monkeypatch):
    path, li = _submitted(gate_fakes, zernio)
    slot = H.later(hours=48)                                  # Wed 9:00 AM CT
    near = slot - R.SLOT_MIN_LEAD + __import__("datetime").timedelta(minutes=1)
    H.clock(monkeypatch, near)
    st.forget_loaded()
    r = H.approve(key, H.ref_of(path), now=near)
    assert r["released"] is False and "slot too close" in r["message"].lower()
    assert _approve_calls(zernio) == []
    assert st.load_item(path).state == "returned"
    assert get_db().approvals_for(li.fingerprint)          # the approval stays recorded


def test_a_post_exactly_20_minutes_away_is_approved(gate_fakes, zernio, key, monkeypatch):
    path, li = _submitted(gate_fakes, zernio)
    at = H.later(hours=48) - R.SLOT_MIN_LEAD
    H.clock(monkeypatch, at)
    assert H.approve(key, H.ref_of(path), now=at)["released"] is True
    assert len(_approve_calls(zernio)) == 1


# --------------------------------------------------------------------------- S2-2 at submit
def test_the_gate_submits_only_media_it_uploaded_in_this_run(gate_fakes, zernio, key):
    path, li = _submitted(gate_fakes, zernio)
    post = zernio.posts[li.packet["zernio_post_id"]]
    url = post["mediaItems"][0]["url"]
    assert get_db().upload_sha(url) == F.sha256_hex(H.PNG)
    creates = [kw["json"] for m, u, kw in zernio.calls if m == "POST" and u.endswith("/posts")]
    assert len(creates) == 1 and creates[0]["requiresApproval"] is True


def test_a_create_outside_a_gate_run_is_refused(gate_fakes, zernio, key):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path)
    st.load_item(path)
    with L.gate_run():
        url = L.upload_media(H.PNG, "z1.png")
    body = dict(H.zernio_body(), mediaItems=[{"url": url, "type": "image"}])
    with pytest.raises(L.ZernioLockRefused, match="S2-2"):
        L.create_post(body)
    assert not any(u.endswith("/posts") and m == "POST" for m, u, _ in zernio.calls)
