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


# --------------------------------------------------------------------------- Z1b (Security ruling 2026-12-16)
# The TP's read-only dry run against real Zernio posts found every post raising
# on fields Zernio adds itself. Security classified them; these tests pin it.
Z1B_POST_SERVER = {"workspaceId": "ws_5f2c", "publishingClaimedAt": "2027-01-06T15:00:02Z",
                   "mediaCleanedAt": "2027-01-13T15:00:00Z",
                   "lastEnqueuedAt": "2027-01-06T14:59:00Z", "origin": "api",
                   "crosspostingEnabled": True,
                   "metadata": {"usageCounted": True, "usageRefunded": False},
                   "recycling": {"enabled": False, "gapFreq": "week"}}
Z1B_ENTRY_SERVER = {"profileId": "prof_77a1",
                    "contentHash": "9b1f3c0e7a52d4e8b6c1a0f9e2d3c4b5a6978877665544332211ffeeddccbbaa"}


def test_z1b_a_copy_carrying_only_server_fields_stays_proven():
    plain = F.zernio_body_from_post(_post())
    post = _post(**SERVER_FIELDS, **Z1B_POST_SERVER, title="", tags=[])
    post["platforms"][0].update(ENTRY_SERVER, **Z1B_ENTRY_SERVER,
                                isTrialReel=False, trialGraduationStrategy=None)
    post["mediaItems"][0].update({"fileId": "f1", "size": 123, "mimeType": "image/png",
                                  "thumbnail": None, "instagramThumbnail": "",
                                  "subtitles": [], "altText": ""})
    assert F.zernio_body_from_post(post) == plain


def test_z1b_a_server_fields_only_copy_stays_proven_end_to_end(gate_fakes, zernio, key):
    path, pid = _submitted(gate_fakes)
    zernio.posts[pid].update(Z1B_POST_SERVER)
    zernio.posts[pid]["platforms"][0].update(Z1B_ENTRY_SERVER)
    assert H.approve(key, H.ref_of(path))["released"] is True
    assert C.run_checker(H.NOW)["pulled_back"] == []


def test_z1b_metadata_slot_raises():
    with pytest.raises(F.FingerprintError, match=r"post\.metadata\.slot"):
        F.zernio_body_from_post(_post(metadata={"usageCounted": True,
                                                "slot": "2027-01-06T15:00:00Z"}))


def test_z1b_recycling_enabled_true_raises():
    with pytest.raises(F.FingerprintError, match=r"post\.recycling\.enabled"):
        F.zernio_body_from_post(_post(recycling={"enabled": True, "gapFreq": "week"}))


@pytest.mark.parametrize("where,field,value", [
    ("post", "title", "A title"), ("post", "tags", ["added"]),
    ("media", "thumbnail", "https://x.example/t.png"),
    ("media", "instagramThumbnail", "https://x.example/ig.png"),
    ("media", "subtitles", [{"url": "https://x.example/s.vtt"}]),
    ("media", "altText", "alt text"),
    ("platform", "isTrialReel", True), ("platform", "trialGraduationStrategy", "MANUAL")])
def test_z1b_each_must_be_empty_field_raises(where, field, value):
    post = _post()
    target = {"post": post, "media": post["mediaItems"][0],
              "platform": post["platforms"][0]}[where]
    target[field] = value
    with pytest.raises(F.FingerprintError, match=rf"{where}\.{field} \(Z1\)"):
        F.zernio_body_from_post(post)


def test_z1b_no_must_be_empty_field_is_allow_listed():
    assert not F._POST_MUST_BE_EMPTY & (F._POST_READ | F._POST_SERVER)
    assert not F._ENTRY_MUST_BE_EMPTY & (F._ENTRY_READ | F._ENTRY_SERVER)
    assert not F._MEDIA_MUST_BE_EMPTY & (F._MEDIA_READ | F._MEDIA_SERVER)


@pytest.mark.parametrize("field,value", [
    ("metadata", {"brand": "agentdriveway"}), ("metadata", {"usageCounted": "yes"}),
    ("recycling", {"enabled": False, "gapFreq": "week", "count": 3}),
    ("recycling", {"enabled": "true"})])
def test_z1b_metadata_and_recycling_allow_only_the_ruled_keys(field, value):
    with pytest.raises(F.FingerprintError, match="Z1"):
        F.zernio_body_from_post(_post(**{field: value}))


# --------------------------------------------------------------------------- Z1b approvalRequestedBy (Dec 27, 2026)
# Zernio began setting post.metadata.approvalRequestedBy on every pending_approval post
# of the first auto-post batch, and the gate refused all of them as unproven. It is a
# server-set 24-hex user id; ignored in that shape only.
ARB = "69c8a44fb1f41d9da07b5b4a"


def test_z1b_approval_requested_by_id_stays_proven():
    plain = F.zernio_body_from_post(_post())
    post = _post(metadata={"usageCounted": True, "approvalRequestedBy": ARB})
    assert F.zernio_body_from_post(post) == plain


@pytest.mark.parametrize("value", ["Michael", "69C8A44FB1F41D9DA07B5B4A", ARB + "0",
                                   {"_id": ARB}, ["x"], 7, True])
def test_z1b_approval_requested_by_any_other_shape_raises(value):
    with pytest.raises(F.FingerprintError, match=r"post\.metadata\.approvalRequestedBy"):
        F.zernio_body_from_post(_post(metadata={"usageCounted": True,
                                                "approvalRequestedBy": value}))


def test_z1b_approval_requested_by_copy_stays_proven_end_to_end(gate_fakes, zernio, key):
    path, pid = _submitted(gate_fakes)
    zernio.posts[pid].update(Z1B_POST_SERVER)
    zernio.posts[pid]["metadata"] = {"usageCounted": True, "approvalRequestedBy": ARB}
    zernio.posts[pid]["platforms"][0].update(Z1B_ENTRY_SERVER)
    assert H.approve(key, H.ref_of(path))["released"] is True
    assert C.run_checker(H.NOW)["pulled_back"] == []


# --------------------------------------------------------------------------- S2-2 Zernio's temp -> media move (Dec 27, 2026)
# Zernio moves an upload from /temp/ to /media/ when the post is created, so the
# lock's record (the /temp/ URL) no longer matched Zernio's copy and every post of
# the first batch was unproven. Only that one move, same name, is followed.
_NAME = "1798413022104_8947fdbbad1f749b_ai_phone_guy-2026-12-28-p2-instagram.png"
_SHA = "a" * 64


def _lookup(records):
    return lambda url: records.get(url)


def test_s22_a_moved_upload_resolves_to_its_temp_record():
    got = F.media_from_urls([{"url": "https://media.zernio.com/media/" + _NAME, "type": "image"}],
                            _lookup({"https://media.zernio.com/temp/" + _NAME: _SHA}))
    assert got == F.media_from_urls([{"url": "https://media.zernio.com/temp/" + _NAME,
                                      "type": "image"}],
                                    _lookup({"https://media.zernio.com/temp/" + _NAME: _SHA}))


@pytest.mark.parametrize("url", [
    "https://media.zernio.com/media/" + _NAME,                       # no temp record of that name
    "https://evil.example/media/" + _NAME,                           # another host
    "http://media.zernio.com/media/" + _NAME,                        # not https
    "https://media.zernio.com/other/" + _NAME,                       # another folder
    "https://media.zernio.com/media/../temp/" + _NAME,               # path games
    "https://media.zernio.com/media/" + _NAME + "?x=1",              # extra query
    "https://media.zernio.com/media/notoken_" + _NAME.split("_", 2)[2],  # no time + token
])
def test_s22_anything_else_is_still_refused(url):
    records = {"https://media.zernio.com/temp/OTHER_" + _NAME: _SHA}
    with pytest.raises(F.FingerprintError, match="S2-2"):
        F.media_from_urls([{"url": url, "type": "image"}], _lookup(records))


def test_s22_moved_media_copy_stays_proven_end_to_end(gate_fakes, zernio, key):
    from services.social_gate_db import get_db
    path, pid = _submitted(gate_fakes)
    db = get_db()
    orig = zernio.posts[pid]["mediaItems"][0]["url"]
    sha = db.upload_sha(orig)
    assert sha
    db.record_upload("https://media.zernio.com/temp/" + _NAME, sha, H.NOW)
    zernio.posts[pid]["mediaItems"][0]["url"] = "https://media.zernio.com/media/" + _NAME
    zernio.posts[pid]["metadata"] = {"usageCounted": True, "approvalRequestedBy": ARB}
    assert H.approve(key, H.ref_of(path))["released"] is True
    assert C.run_checker(H.NOW)["pulled_back"] == []
