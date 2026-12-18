"""Studio Social approval gate, steps 1 and 2: the gate record format (spec R5, R6).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Step 2 changes (called out in the PR): the step 1 packet_fingerprint() is gone.
The fingerprint is now the one function in services/social_gate_fingerprint.py
(tested in tests/test_social_gate_step2_fingerprint.py), and the step 1
"lookups find nothing" tests became "lookups find only what paperclip read,
by the fingerprint it computed".
"""
from __future__ import annotations

import pytest

from services import social_gate_fingerprint as F
from services import social_gate_record as gr

IMG = "c" * 64
BODY = {"content": "Words.", "platforms": [{"platform": "linkedin", "accountId": "a1",
                                            "platformSpecificData": {"firstComment": "CTA."}}],
        "scheduledFor": "2027-01-05T09:00:00", "timezone": "America/Chicago"}
MEDIA = [{"type": "image", "sha256": IMG}]


def _fp(body=BODY, media=MEDIA, profile="prof1"):
    return F.fingerprint(F.zernio_item(body, profile_id=profile, media=media))


def test_image_fingerprint_is_sha256_of_the_exact_bytes():
    assert gr.sha256_hex(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_step1_packet_fingerprint_is_gone_one_function_everywhere():
    assert not hasattr(gr, "packet_fingerprint")
    assert not hasattr(gr, "export_item_fingerprint")


def _record():
    return {"iris_verdict": "pass", "image_sha256": IMG, "packet_fingerprint": _fp(),
            "post_id": "post-1", "profile_id": "prof1"}


def test_complete_record_has_no_problems():
    assert gr.record_problems(_record(), expected_packet_fingerprint=_fp()) == []


@pytest.mark.parametrize("bad", [
    None, "pass", [], {},
    {"iris_verdict": "fail"}, {"iris_verdict": "Pass"}, {"iris_verdict": True},
    {"image_sha256": ""}, {"image_sha256": "xyz"}, {"image_sha256": IMG.upper()},
    {"packet_fingerprint": "e" * 64}, {"packet_fingerprint": ""}, {"post_id": ""},
])
def test_incomplete_or_malformed_record_is_never_complete(bad):
    rec = bad if not isinstance(bad, dict) or not bad else {**_record(), **bad}
    assert gr.record_problems(rec, expected_packet_fingerprint=_fp()) != []


def test_lookups_find_nothing_when_paperclip_read_no_packet(gate_fakes):
    assert gr.find_record_for_post(dict(BODY), MEDIA) is None
    items = [{"platform": "facebook", "text": "x", "when": "2027-01-05 09:00 CT"}]
    problems = gr.export_release_problems("wd", items, {})
    assert problems and "no packet" in problems[0]
    assert gr.export_release_problems("wd", [], {}) == ["pack has no items"]


def test_record_lookup_is_by_the_fingerprint_of_this_body(gate_fakes):
    """S2-3: a packet paperclip read is found only for a body that fingerprints to
    it exactly. Other words, another account or other image bytes find nothing."""
    from services import social_gate_store as st
    path = st.write_packet({"item_id": "i1", "road": "zernio", "brand": "avi",
                            "week": "2027-01-04",
                            "zernio": {"profile_id": "prof1", "body": BODY}},
                           {"i1.png": b"png-bytes"})
    li = st.load_item(path)
    media = [{"type": "image", "sha256": F.sha256_hex(b"png-bytes")}]
    rec = gr.find_record_for_post(dict(BODY), media)
    assert rec and rec["packet_fingerprint"] == li.fingerprint and rec["profile_id"] == "prof1"
    assert rec["iris_verdict"] != "pass"                      # no Iris verdict written yet
    assert gr.find_record_for_post({**BODY, "content": "Other."}, media) is None
    assert gr.find_record_for_post(dict(BODY), MEDIA) is None
    other_acct = {**BODY, "platforms": [{**BODY["platforms"][0], "accountId": "a2"}]}
    assert gr.find_record_for_post(other_acct, media) is None
