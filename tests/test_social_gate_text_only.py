"""Studio Social approval gate, step 2: text-only posts and replies (spec section
11, CTO ruling 3).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

An imageless item carries "media": [] explicitly in its fingerprint, its outgoing
body carries no mediaItems, and it needs no Iris record. Any media at all and the
Iris pass must name its exact bytes, as before.
"""
from __future__ import annotations

import pytest

from services import social_gate_checker as C
from services import social_gate_fingerprint as F
from services import social_gate_release as R
from services import social_gate_store as st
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


def _creates(fz):
    return [kw["json"] for m, u, kw in fz.calls if m == "POST" and u.endswith("/api/v1/posts")]


def _approves(fz):
    return [u for m, u, kw in fz.calls if u.endswith("/review")]


def _text_only_submitted(zernio):
    path = H.write_zernio("t1", png=None)
    tick = R.run_gate_tick(H.NOW)
    assert tick["submitted"] == 1, tick
    li = st.load_item(path)
    return path, li


# --------------------------------------------------------------------------- the fingerprint
def test_an_imageless_item_carries_media_empty_list_explicitly():
    z = F.zernio_item(H.zernio_body(), profile_id="prof1", media=[])
    e = F.export_item(brand="wd", platform="linkedin", text="Words.", first_comment=None,
                      image_sha256s=[], when="2027-01-06 09:00 CT")
    r = F.reply_item(brand="avi", kind="dm", platform="instagram", account_id="a",
                     thread_id="t", in_reply_to="m1", inbound_text="hi", message="Hello.")
    for item in (z, e, r):
        assert item["body"]["media"] == []
        assert b'"media":[]' in F.canonical_json(item)


# --------------------------------------------------------------------------- ruling 3, test 1
def test_a_text_only_post_goes_through_submit_and_approve(gate_fakes, zernio, key):
    path, li = _text_only_submitted(zernio)
    creates = _creates(zernio)
    assert len(creates) == 1 and "mediaItems" not in creates[0]
    assert creates[0]["requiresApproval"] is True
    r = H.approve(key, H.ref_of(path))
    assert r["released"] is True
    urls = _approves(zernio)
    assert len(urls) == 1 and urls[0].endswith(f"/posts/{li.packet['zernio_post_id']}/review")


# --------------------------------------------------------------------------- ruling 3, test 2
def test_a_text_only_approval_does_not_release_a_body_that_gained_media(gate_fakes, zernio, key):
    path, li = _text_only_submitted(zernio)
    pid = li.packet["zernio_post_id"]
    with L.gate_run():                                  # media the lock did upload
        url = L.upload_media(H.PNG, "added.png")
        with pytest.raises(L.ZernioLockRefused, match="R5"):
            L.create_post(dict(H.zernio_body(), mediaItems=[{"url": url, "type": "image"}]))
    zernio.posts[pid]["mediaItems"] = [{"url": url, "type": "image"}]   # added in Zernio
    with pytest.raises(R.GateRefused, match="doesn't match"):
        H.approve(key, H.ref_of(path))
    assert _approves(zernio) == []


def test_an_approved_text_only_post_that_gained_media_is_pulled_back(gate_fakes, zernio, key):
    path, li = _text_only_submitted(zernio)
    H.approve(key, H.ref_of(path))
    pid = li.packet["zernio_post_id"]
    with L.gate_run():
        url = L.upload_media(H.PNG, "added.png")
    zernio.posts[pid]["mediaItems"] = [{"url": url, "type": "image"}]
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]


def test_an_imageless_body_with_an_empty_media_list_is_refused(gate_fakes, zernio):
    H.write_zernio("t1", png=None)
    st.load_item(st.packet_path("avi", H.WEEK, "t1"))
    with L.gate_run():
        with pytest.raises(L.ZernioLockRefused, match="no mediaItems"):
            L.create_post(dict(H.zernio_body(), mediaItems=[]))
    assert _creates(zernio) == []


# --------------------------------------------------------------------------- ruling 3, test 3
def test_a_text_only_post_needs_no_iris_record(gate_fakes, zernio, key):
    path = H.write_zernio("t1", png=None)
    folder = path.rsplit("/", 1)[0]
    assert not any(p.startswith(folder) and p.endswith((".iris.json", ".iris-request.json"))
                   for p in gate_fakes.files)
    li = st.load_item(path)
    assert li.iris_ok and li.image_shas == []
    R.run_gate_tick(H.NOW)
    assert R.begin_approval(H.ref_of(path), H.NOW)["nonce"]


# --------------------------------------------------------------------------- ruling 3, test 4
def test_an_image_post_without_an_iris_record_is_still_refused(gate_fakes, zernio, key):
    path = H.write_zernio("i1")
    tick = R.run_gate_tick(H.NOW)
    assert tick["submitted"] == 0 and _creates(zernio) == []
    li = st.load_item(path)
    assert not li.iris_ok and li.iris_problem == "no Iris verdict"
    st.set_state(li, "submitted", extra={"zernio_post_id": "post-x"})
    with pytest.raises(R.GateRefused):
        R.begin_approval(H.ref_of(path), H.NOW)
    with L.gate_run():                                  # even straight at the lock
        url = L.upload_media(H.PNG, "i1.png")
        with pytest.raises(L.ZernioLockRefused, match="R5"):
            L.create_post(dict(H.zernio_body(), mediaItems=[{"url": url, "type": "image"}]))
    assert _creates(zernio) == []


def test_the_record_check_for_a_text_only_post():
    from services import social_gate_record as gr
    fp = "f" * 64
    ok = {"iris_verdict": "not_required", "image_sha256": "", "packet_fingerprint": fp,
          "post_id": "t1"}
    assert gr.record_problems(ok, expected_packet_fingerprint=fp, image_sha256s=[]) == []
    assert gr.record_problems({**ok, "image_sha256": "a" * 64},
                              expected_packet_fingerprint=fp, image_sha256s=[]) != []
    assert gr.record_problems({**ok, "iris_verdict": "pass"},
                              expected_packet_fingerprint=fp, image_sha256s=[]) != []
    # With any media, "not_required" never passes and the image must be named.
    assert gr.record_problems(ok, expected_packet_fingerprint=fp, image_sha256s=["a" * 64]) != []
    assert gr.record_problems(ok, expected_packet_fingerprint=fp) != []
