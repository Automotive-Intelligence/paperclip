"""Studio Social approval gate, step 1: the release lock for export packs
(spec R6, test 4).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

A pack with any item lacking a complete Iris record, or lacking Michael's
approval of that fingerprint, is not written to the outbox at all. No GitHub
call is made; nothing touches the network.
"""
from __future__ import annotations

from unittest import mock

import pytest

from services import social_gate_record as gr
from services import social_outbox as so

IMG = "a" * 64


def _items(n=3):
    return [{"platform": p, "when": "2027-01-05 09:00 CT", "text": f"Post {i}.",
             "image_file": f"p{i}.png"} for i, p in zip(range(n), ("facebook", "instagram", "linkedin", "x"))]


@pytest.fixture
def writes(monkeypatch):
    """Every way the outbox could write: _put, and the raw GitHub calls under it."""
    calls = []
    monkeypatch.setattr(so, "_put", lambda path, raw, msg, tok: calls.append(path))
    monkeypatch.setattr(so.requests, "put", lambda *a, **k: calls.append(("put", a)))
    monkeypatch.setattr(so.requests, "get", lambda *a, **k: calls.append(("get", a)))
    return calls


def _complete_except(bad_index, items):
    recs, fps = {}, set()
    for i, it in enumerate(items):
        fp = gr.export_item_fingerprint(it, IMG)
        recs[it["text"]] = {"iris_verdict": "pass", "image_sha256": IMG,
                            "packet_fingerprint": fp, "post_id": f"p{i}"}
        if i != bad_index:
            fps.add(fp)
    return recs, fps


def test_step1_export_writes_nothing(writes):
    r = so.export("worshipdigital", "Worship Digital", "week-of-2027-01-04", _items(),
                  "tok", images={"p0.png": b"\x89PNG"})
    assert r["released"] is False and r["held"] is True and r["ok"] is False
    assert r["files"] == [] and r["posts"] == 0
    assert writes == []


@pytest.mark.parametrize("bad", [0, 1, 2])
@pytest.mark.parametrize("what", ["no_approval", "no_record", "iris_fail", "other_image"])
def test_one_incomplete_item_holds_the_whole_pack(writes, monkeypatch, bad, what):
    items = _items()
    recs, fps = _complete_except(bad if what == "no_approval" else -1, items)
    if what == "no_record":
        recs.pop(items[bad]["text"])
    elif what == "iris_fail":
        recs[items[bad]["text"]]["iris_verdict"] = "fail"
    elif what == "other_image":
        recs[items[bad]["text"]]["image_sha256"] = "b" * 64
    monkeypatch.setattr(gr, "find_record_for_export_item", lambda it: recs.get(it["text"]))
    monkeypatch.setattr(gr, "find_approval",
                        lambda fp: {"packet_fingerprint": fp} if fp in fps else None)
    r = so.export("worshipdigital", "Worship Digital", "week-of-2027-01-04", items, "tok")
    assert r["released"] is False and writes == []


def test_all_items_complete_is_the_only_way_a_pack_is_written(writes, monkeypatch):
    items = _items()
    recs, fps = _complete_except(-1, items)
    monkeypatch.setattr(gr, "find_record_for_export_item", lambda it: recs.get(it["text"]))
    monkeypatch.setattr(gr, "find_approval",
                        lambda fp: {"packet_fingerprint": fp} if fp in fps else None)
    r = so.export("worshipdigital", "Worship Digital", "week-of-2027-01-04", items, "tok")
    assert r["released"] is True and any(p.endswith("/POSTS.md") for p in writes)


def test_export_takes_no_release_argument():
    import inspect
    assert list(inspect.signature(so.export).parameters) == [
        "brand_key", "brand_display", "label", "items", "token", "images"]


def test_weekly_engine_export_brand_writes_nothing_and_reports_held(writes, monkeypatch):
    from services import studio_social_engine as e
    cfg = {**e._load_cfg()["brands"]["worship_digital"], "brand_key": "worship_digital"}
    assert cfg["social_mode"] == "export"
    produced = {"kept": [{"key": "p1", "platforms": {"facebook": "a", "instagram": "b"}}],
                "media_bytes": {"p1": b"\x89PNG"}, "dropped": [], "stamps": []}
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    with mock.patch.object(e, "run_social_load") as load, \
         mock.patch.object(e, "_upload_media") as up:
        r = e.schedule_brand(cfg, produced, "2027-01-04", [], [], "cid", commit=True)
    assert r["held"] is True and not r.get("exported")
    assert "not released" in r["reason"]
    assert writes == []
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
