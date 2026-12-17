"""Studio Social approval gate, step 2: Security finding Z1. Zernio's copy of a
post is read field by field; any public field the gate never sends makes the
post unproven.

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).
"""
from __future__ import annotations

import pytest

from services import social_gate_checker as C
from services import social_gate_fingerprint as F
from services import social_gate_release as R
from services import social_gate_store as st
from tests import social_gate_helpers as H

SERVER_FIELDS = {"_id": "p1", "userId": "u1", "status": "scheduled", "__v": 0,
                 "createdAt": "2027-01-04T15:00:00Z", "updatedAt": "2027-01-04T15:01:00Z",
                 "analytics": {"impressions": 12, "likes": 3}, "contentNotRetained": False}
ENTRY_SERVER = {"status": "pending", "platformPostId": "", "platformPostUrl": None,
                "publishAttempts": 0, "_id": "t1", "errorMessage": ""}


def _post(**over):
    post = {"content": "Words.", "scheduledFor": "2027-01-06T15:00:00Z",
            "platforms": [{"platform": "linkedin", "accountId": {"_id": "acct1"},
                           "platformSpecificData": {"firstComment": "CTA."}}],
            "mediaItems": [{"url": "https://media.zernio.example/u1.png", "type": "image"}]}
    post.update(over)
    return post


@pytest.mark.parametrize("field,value", [
    ("title", "A title added in the dashboard"), ("tags", ["added"]),
    ("hashtags", ["#added"]), ("mentions", ["@someone"]), ("visibility", "private"),
    ("visibility", "unlisted"), ("metadata", {"x": "y"}), ("externalId", "ext-1"),
    ("recycling", {"enabled": True, "gap": 2}), ("queuedFromProfile", "prof9"),
    ("somethingNew", "unknown field"), ("isDraft", True)])
def test_an_added_top_level_field_raises(field, value):
    with pytest.raises(F.FingerprintError, match="Z1"):
        F.zernio_body_from_post(_post(**{field: value}))


@pytest.mark.parametrize("field,value", [
    ("unknownPlatformField", "x"), ("title", "per-platform title"),
    ("altText", "alt"), ("scheduledFor", "2027-01-06T16:00:00Z")])
def test_an_unknown_platform_entry_field_raises(field, value):
    post = _post()
    post["platforms"][0][field] = value
    with pytest.raises(F.FingerprintError, match="Z1"):
        F.zernio_body_from_post(post)


@pytest.mark.parametrize("field,value", [("altText", "alt text added"), ("title", "t"),
                                         ("thumbnail", "https://x/t.png"),
                                         ("subtitles", [{"url": "s"}])])
def test_an_added_media_field_raises(field, value):
    post = _post()
    post["mediaItems"][0][field] = value
    with pytest.raises(F.FingerprintError, match="Z1"):
        F.zernio_body_from_post(post)


def test_a_copy_with_only_server_fields_reads_the_same_as_without():
    plain = F.zernio_body_from_post(_post())
    post = _post(**SERVER_FIELDS, visibility="public", requiresApproval=True,
                 tags=[], title=None, recycling={"enabled": False, "recycleCount": 0})
    post["platforms"][0].update(ENTRY_SERVER, scheduledFor="2027-01-06T15:00:00Z")
    post["mediaItems"][0].update({"fileId": "f1", "size": 123, "mimeType": "image/png",
                                  "filename": "u1.png", "altText": ""})
    assert F.zernio_body_from_post(post) == plain


# --------------------------------------------------------------------------- end to end
@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


@pytest.fixture
def zernio(monkeypatch):
    return H.install_zernio(monkeypatch)


def _submitted(gate_fakes):
    path = H.write_zernio()
    H.iris_pass(gate_fakes, path)
    R.run_gate_tick(H.NOW)
    li = st.load_item(path)
    return path, li.packet["zernio_post_id"]


def test_a_server_fields_only_copy_stays_proven(gate_fakes, zernio, key):
    path, pid = _submitted(gate_fakes)
    zernio.posts[pid].update({k: v for k, v in SERVER_FIELDS.items() if k not in ("_id", "status")})
    zernio.posts[pid]["platforms"][0].update(ENTRY_SERVER)
    assert H.approve(key, H.ref_of(path))["released"] is True
    zernio.posts[pid]["platforms"][0].update(status="published", platformPostId="9",
                                             platformPostUrl="https://linkedin.example/p/9")
    r = C.run_checker(H.NOW)
    assert r["pulled_back"] == [] and r["ok"] is True


def test_a_title_added_after_approval_is_pulled_back(gate_fakes, zernio, key, monkeypatch):
    monkeypatch.setattr("services.brief_items.add", lambda *a, **k: True)
    path, pid = _submitted(gate_fakes)
    H.approve(key, H.ref_of(path))
    zernio.posts[pid]["title"] = "Added in the dashboard"
    r = C.run_checker(H.NOW)
    assert [p["post_id"] for p in r["pulled_back"]] == [pid]


@pytest.mark.parametrize("where", ["tags", "platform"])
def test_an_added_field_means_the_approve_call_is_refused(gate_fakes, zernio, key, where):
    path, pid = _submitted(gate_fakes)
    if where == "tags":
        zernio.posts[pid]["tags"] = ["added"]
    else:
        zernio.posts[pid]["platforms"][0]["unknownPlatformField"] = "x"
    with pytest.raises(R.GateRefused, match="can't be checked"):
        H.approve(key, H.ref_of(path))
    assert not [u for _, u, _ in zernio.calls if u.endswith("/review")]
