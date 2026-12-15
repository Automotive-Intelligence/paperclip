"""Studio Social approval gate, step 1: the gate record format (spec R5, R6).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).
"""
from __future__ import annotations

import pytest

from services import social_gate_record as gr

IMG = "c" * 64
BASE = dict(words="Words.", first_comments=["CTA."], image_sha256s=[IMG],
            targets=[{"platform": "linkedin", "accountId": "a1"}])


def test_fingerprint_changes_with_words_comment_image_and_target():
    fp = gr.packet_fingerprint(**BASE)
    assert len(fp) == 64
    for change in ({"words": "Other words."}, {"first_comments": ["Other CTA."]},
                   {"image_sha256s": ["d" * 64]},
                   {"targets": [{"platform": "linkedin", "accountId": "a2"}]},
                   {"targets": [{"platform": "facebook", "accountId": "a1"}]},
                   {"first_comments": []}):
        assert gr.packet_fingerprint(**{**BASE, **change}) != fp, change


def test_fingerprint_reads_a_zernio_account_object_like_its_id():
    obj = {**BASE, "targets": [{"platform": "linkedin", "accountId": {"_id": "a1"}}]}
    assert gr.packet_fingerprint(**obj) == gr.packet_fingerprint(**BASE)


def test_image_fingerprint_is_sha256_of_the_exact_bytes():
    assert gr.sha256_hex(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def _record():
    return {"iris_verdict": "pass", "image_sha256": IMG,
            "packet_fingerprint": gr.packet_fingerprint(**BASE), "post_id": "post-1"}


def test_complete_record_has_no_problems():
    assert gr.record_problems(_record(), expected_packet_fingerprint=gr.packet_fingerprint(**BASE)) == []


@pytest.mark.parametrize("bad", [
    None, "pass", [], {},
    {"iris_verdict": "fail"}, {"iris_verdict": "Pass"}, {"iris_verdict": True},
    {"image_sha256": ""}, {"image_sha256": "xyz"}, {"image_sha256": IMG.upper()},
    {"packet_fingerprint": "e" * 64}, {"packet_fingerprint": ""}, {"post_id": ""},
])
def test_incomplete_or_malformed_record_is_never_complete(bad):
    expected = gr.packet_fingerprint(**BASE)
    rec = bad if not isinstance(bad, dict) or not bad else {**_record(), **bad}
    assert gr.record_problems(rec, expected_packet_fingerprint=expected) != []


def test_step1_lookups_find_nothing():
    assert gr.find_record_for_post({"content": "x"}) is None
    assert gr.find_approval("f" * 64) is None
    assert gr.find_record_for_export_item({"text": "x"}) is None


def test_step1_release_check_holds_every_pack():
    items = [{"platform": "facebook", "text": "x", "when": "2027-01-05 09:00"}]
    problems = gr.export_release_problems(items)
    assert problems and "no Iris record" in problems[0]
    assert gr.export_release_problems([]) == ["pack has no items"]


def test_release_needs_michaels_approval_of_the_same_fingerprint(monkeypatch):
    item = {"platform": "facebook", "text": "Words."}
    fp = gr.export_item_fingerprint(item, IMG)
    rec = {"iris_verdict": "pass", "image_sha256": IMG, "packet_fingerprint": fp, "post_id": "p"}
    monkeypatch.setattr(gr, "find_record_for_export_item", lambda it: rec)
    monkeypatch.setattr(gr, "find_approval", lambda f: None)
    assert any("no approval" in p for p in gr.export_release_problems([item]))
    monkeypatch.setattr(gr, "find_approval", lambda f: {"packet_fingerprint": "0" * 64})
    assert any("no approval" in p for p in gr.export_release_problems([item]))
    monkeypatch.setattr(gr, "find_approval", lambda f: {"packet_fingerprint": fp})
    assert gr.export_release_problems([item]) == []
