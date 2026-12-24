"""Studio Social approval gate: the release lock for export packs (step 1 spec R6,
test 4; step 2 spec section 4 and test 3).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Step 2 changed this file: the step 1 record lookups (find_record_for_export_item,
find_approval) are gone. A pack is written only when EVERY item in it has a packet
paperclip read itself, an Iris pass naming the exact image bytes about to be
written, and an approval of that exact fingerprint whose stored signature
verifies again against the pinned passkey. One gap and nothing is written. No
GitHub call is made; nothing touches the network.
"""
from __future__ import annotations

from unittest import mock

import pytest

from services import social_gate_release as R
from services import social_gate_store as st
from services import social_outbox as so
from tests import social_gate_helpers as H

PACK = "week-of-2027-01-04"
PLATS = ("facebook", "instagram", "linkedin")


@pytest.fixture
def writes(monkeypatch):
    """Every way the outbox could write: _put, and the raw GitHub calls under it."""
    calls = []
    monkeypatch.setattr(so, "_put", lambda path, raw, msg, tok: calls.append(path))
    monkeypatch.setattr(so.requests, "put", lambda *a, **k: calls.append(("put", a)))
    monkeypatch.setattr(so.requests, "get", lambda *a, **k: calls.append(("get", a)))
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok-not-real")
    return calls


@pytest.fixture
def key(monkeypatch):
    k = H.SoftKey()
    k.pin(monkeypatch)
    H.clock(monkeypatch)
    return k


def _write_pack(gate_fakes):
    paths = [H.write_export(f"e{i}", text=f"Post {i}.", platform=p, png=H.PNG + bytes([i]))
             for i, p in enumerate(PLATS)]
    for p in paths:
        H.iris_pass(gate_fakes, p)
    return paths


def _export_args(paths):
    """Items and bytes for export(), read fresh from the packets, as release_pack does."""
    items, images = [], {}
    for p in paths:
        li = st.load_item(p)
        e = li.packet["export"]
        name = li.packet["images"][0]["file"]
        items.append({"platform": e["platform"], "text": e["text"], "when": e["when"],
                      "first_comment": e.get("first_comment"), "image_file": name})
        images[name] = li.images[name]
    return items, images


def test_step1_export_writes_nothing(writes):
    items = [{"platform": "facebook", "when": "2027-01-05 09:00 CT", "text": "Post 0.",
              "image_file": "p0.png"}]
    r = so.export("worshipdigital", "Worship Digital", PACK, items,
                  "tok", images={"p0.png": b"\x89PNG"})
    assert r["released"] is False and r["held"] is True and r["ok"] is False
    assert r["files"] == [] and r["posts"] == 0
    assert writes == []


@pytest.mark.parametrize("bad", [0, 1, 2])
@pytest.mark.parametrize("what", ["no_approval", "no_packet", "iris_fail", "other_image",
                                  "other_bytes"])
def test_one_incomplete_item_holds_the_whole_pack(writes, gate_fakes, key, monkeypatch,
                                                  bad, what):
    paths = _write_pack(gate_fakes)
    monkeypatch.setattr(R, "release_pack", lambda *a, **k: {"released": False})
    for i, p in enumerate(paths):
        if not (what == "no_approval" and i == bad):
            H.approve(key, H.ref_of(p))
    if what == "iris_fail":
        H.iris_pass(gate_fakes, paths[bad], verdict="send_back")
    elif what == "other_image":
        H.iris_pass(gate_fakes, paths[bad], sha="b" * 64)
    items, images = _export_args(paths)
    if what == "no_packet":
        items[bad]["text"] += " edited after approval"
    elif what == "other_bytes":
        images[items[bad]["image_file"]] = H.PNG + b"swapped"
    r = so.export("wd", "Worship Digital", PACK, items, "tok", images=images)
    assert r["released"] is False and r["held"] is True
    assert writes == []


def test_all_items_complete_is_the_only_way_a_pack_is_written(writes, gate_fakes, key):
    paths = _write_pack(gate_fakes)
    results = [H.approve(key, H.ref_of(p)) for p in paths]
    assert [r["released"] for r in results] == [False, False, True]
    assert any(p.endswith("/POSTS.md") for p in writes)
    assert any(p.endswith("/MANIFEST.json") for p in writes)
    assert {st.load_item(p).state for p in paths} == {"released"}


def test_a_pack_with_no_pinned_key_is_never_written(writes, gate_fakes, monkeypatch):
    """R9: with no key pinned no approval verifies, so no pack is written."""
    from services import social_gate_passkey as passkey
    monkeypatch.setattr(passkey, "PINNED_CREDENTIAL", None)
    paths = _write_pack(gate_fakes)
    items, images = _export_args(paths)
    r = so.export("wd", "Worship Digital", PACK, items, "tok", images=images)
    assert r["released"] is False and writes == []


def test_export_takes_no_release_argument():
    import inspect
    assert list(inspect.signature(so.export).parameters) == [
        "brand_key", "brand_display", "label", "items", "token", "images"]


def test_weekly_engine_export_brand_writes_packets_only(writes, gate_fakes, monkeypatch):
    """Step 2: the engine writes packets for Iris and Michael and nothing else. No
    outbox file, no Zernio call, no upload."""
    from services import studio_social_engine as e
    # No shipped brand is by-hand since 2026-12-24 (Worship Digital posts through
    # Zernio), so the by-hand mode is set here to keep this road tested.
    cfg = {**e._load_cfg()["brands"]["worship_digital"], "brand_key": "worship_digital",
           "social_mode": "export"}
    produced = {"kept": [{"key": "p1", "platforms": {"facebook": "a", "instagram": "b"}}],
                "media_bytes": {"p1": b"\x89PNG"}, "dropped": [], "stamps": []}
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    with mock.patch.object(e, "run_social_load") as load, \
         mock.patch.object(e, "_upload_media") as up:
        r = e.schedule_brand(cfg, produced, "2027-01-04", [], [], "cid", commit=True)
    assert r["drafted"] == 2 and not r.get("exported")
    assert writes == []
    assert all(p.startswith("studio_packets/worship_digital/2027-01-04/") for p in r["packets"])
    assert {st.load_item(p).state for p in r["packets"]} == {"drafted"}
    assert not any(w.startswith("social_outbox/") for w in gate_fakes.writes)
    load.assert_not_called()
    up.assert_not_called()


def test_blog_engine_export_brand_writes_nothing(writes, monkeypatch):
    from services import slipstream_engine as s
    cfg = {"business_key": "worshipdigital", "display_name": "Worship Digital",
           "social_mode": "export", "zernio_accounts": {"facebook": "fb1", "instagram": "ig1"}}
    post = {"social": {"facebook": "fb copy", "instagram": "ig copy"}}
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    with mock.patch("services.social_load_service.run_social_load") as load:
        r = s._distribute_social(cfg, post, "my-slug", "https://worshipdigital.co/blog/my-slug")
    assert r["ok"] is False and r["held"] is True
    assert writes == []
    load.assert_not_called()
