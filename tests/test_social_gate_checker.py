"""Studio Social approval gate, step 2: the checker, R8 and R9 under Variant A
(spec section 6; section 9 tests 9, 10 and 11).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Zernio is a fake transport behind the lock. The checker lists profiles live, works
out each scheduled or live post's fingerprint from Zernio's copy, and pulls back
to draft anything without a verified approval. Its only write is the pull-back.
"""
from __future__ import annotations

import pytest

from services import social_gate_checker as C
from services import social_gate_passkey as passkey
from services import social_gate_release as R
from services import social_gate_store as st
from tests import social_gate_helpers as H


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


def _approved_post(gate_fakes, zernio, key):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path)
    R.run_gate_tick(H.NOW)
    li = st.load_item(path)
    H.approve(key, H.ref_of(path))
    return li.packet["zernio_post_id"]


def _pullbacks(zernio):
    return [(m, u, kw.get("json")) for m, u, kw in zernio.calls
            if m == "PUT" and "/api/v1/posts/" in u]


def _non_get(zernio):
    return [(m, u) for m, u, _ in zernio.calls if m != "GET"]


def test_a_post_approved_on_the_page_is_left_alone(gate_fakes, zernio, key, brief):
    pid = _approved_post(gate_fakes, zernio, key)
    before = _non_get(zernio)
    r = C.run_checker(H.NOW)
    assert r["ok"] is True and r["posts_checked"] == 1 and r["pulled_back"] == []
    assert zernio.posts[pid]["status"] == "scheduled" and _non_get(zernio) == before


def test_a_post_approved_in_the_dashboard_is_pulled_back_to_draft(gate_fakes, zernio, key, brief):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path)
    R.run_gate_tick(H.NOW)
    pid = st.load_item(path).packet["zernio_post_id"]
    zernio.posts[pid]["status"] = "scheduled"          # approved in Zernio's dashboard
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]
    assert r["pulled_back"][0]["confirmed"] is True
    assert zernio.posts[pid]["status"] == "draft"
    assert [(u.rsplit("/", 1)[-1], b) for _, u, b in _pullbacks(zernio)] == [(pid, {"isDraft": True})]
    assert any("pulled a scheduled post back" in t for _, t in brief)


def test_an_approved_post_edited_in_the_dashboard_is_pulled_back(gate_fakes, zernio, key, brief):
    pid = _approved_post(gate_fakes, zernio, key)
    zernio.posts[pid]["content"] = "Edited after approval."
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]
    assert zernio.posts[pid]["status"] == "draft"


def test_a_post_whose_media_the_lock_did_not_upload_is_pulled_back(gate_fakes, zernio, key, brief):
    pid = _approved_post(gate_fakes, zernio, key)
    zernio.posts[pid]["mediaItems"] = [{"url": "https://cdn.elsewhere.test/a.png", "type": "image"}]
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]


def test_a_live_unproven_post_is_reported_not_deleted(gate_fakes, zernio, key, brief):
    zernio.posts["live1"] = {"_id": "live1", "status": "published", "content": "Went out.",
                             "platforms": [{"platform": "linkedin", "accountId": {"_id": "acct1"}}],
                             "scheduledFor": "2027-01-04T14:00:00Z", "mediaItems": []}
    r = C.run_checker(H.NOW)
    assert r["live_unproven"] == ["live1"] and r["pulled_back"] == []
    assert _non_get(zernio) == []                       # no delete, no write at all
    assert any("LIVE post" in t for _, t in brief)


def test_a_profile_missing_from_config_is_still_checked(gate_fakes, zernio, key, brief):
    zernio.profiles.append({"_id": "prof-unknown", "name": "Not In Any Config"})
    zernio.accounts["acct-x"] = "prof-unknown"
    zernio.posts["px"] = {"_id": "px", "status": "scheduled", "content": "Sneaky.",
                          "platforms": [{"platform": "x", "accountId": {"_id": "acct-x"}}],
                          "scheduledFor": "2027-01-05T15:00:00Z", "mediaItems": []}
    r = C.run_checker(H.NOW)
    assert r["profiles_read"] == 2
    assert [p["post_id"] for p in r["pulled_back"]] == ["px"]


def test_an_unreadable_profile_is_a_failure(gate_fakes, zernio, key, brief, monkeypatch):
    from tools import zernio_lock as L
    real = L.list_profile_posts

    def flaky(pid, status, limit=500):
        if pid == "prof1":
            raise RuntimeError("503")
        return real(pid, status, limit)
    zernio.profiles.append({"_id": "prof2", "name": "Other"})
    monkeypatch.setattr(L, "list_profile_posts", flaky)
    r = C.run_checker(H.NOW)
    assert r["ok"] is False and any("prof1" in f for f in r["failures"])
    assert any("unreadable" in t for _, t in brief)


def test_an_unreadable_post_is_unproven_and_pulled_back(gate_fakes, zernio, key, brief):
    # Per-platform media the gate never sends: it can't be fingerprinted, so unproven.
    zernio.posts["bad"] = {"_id": "bad", "status": "scheduled", "content": "x",
                           "platforms": [{"platform": "x", "accountId": {"_id": "acct1"},
                                          "customMedia": [{"url": "u"}]}],
                           "scheduledFor": "2027-01-05T15:00:00Z"}
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == ["bad"]


def test_unreadable_profiles_mean_nothing_checked_and_a_failure(gate_fakes, zernio, key, brief,
                                                                monkeypatch):
    from tools import zernio_lock as L
    monkeypatch.setattr(L, "list_profiles", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    r = C.run_checker(H.NOW)
    assert r["ok"] is False and r["posts_checked"] == 0


def test_a_run_that_checks_nothing_is_a_failure(gate_fakes, zernio, key, brief):
    zernio.profiles.clear()
    r = C.run_checker(H.NOW)
    assert r["ok"] is False and r["profiles_read"] == 0
    assert any("checked nothing" in f for f in r["failures"])
    assert any("checked nothing" in t for _, t in brief)


def test_a_pull_back_that_does_not_stick_is_a_failure(gate_fakes, zernio, key, brief, monkeypatch):
    zernio.posts["p"] = {"_id": "p", "status": "scheduled", "content": "x",
                         "platforms": [{"platform": "x", "accountId": {"_id": "acct1"}}],
                         "scheduledFor": "2027-01-05T15:00:00Z", "mediaItems": []}
    real = zernio.__call__

    def no_demote(method, url, **kw):            # Zernio answers but keeps it scheduled
        if method == "PUT":
            zernio.calls.append((method, url, kw))
            return H.Resp({"post": dict(zernio.posts["p"])})
        return real(method, url, **kw)
    from tools import zernio_lock as L
    monkeypatch.setattr(L, "_send", no_demote)
    r = C.run_checker(H.NOW)
    assert r["ok"] is False and r["pulled_back"][0]["confirmed"] is False


def test_with_no_pinned_key_every_scheduled_post_is_pulled_back(gate_fakes, zernio, key, brief,
                                                                monkeypatch):
    """R9: an empty key is never 'no check'. Nothing is proven, so all go back."""
    pid = _approved_post(gate_fakes, zernio, key)
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]


def test_the_checker_never_writes_anything_but_the_pull_back(gate_fakes, zernio, key, brief):
    _approved_post(gate_fakes, zernio, key)
    for p in list(zernio.posts.values()):
        p["content"] = "Changed."
    before = len(_non_get(zernio))
    C.run_checker(H.NOW)
    new = _non_get(zernio)[before:]
    assert new and all(m == "PUT" for m, _ in new)
