"""Studio Social approval gate, step 2: the text to Michael's cell (spec section 7;
section 9 test 14, push part).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Nothing here texts anyone. The Twilio send is replaced by a recorder, and the
shipped code holds every send anyway (TWILIO_RAIL_CLEARED is False until the TP
has the rotation of TWILIO_AUTH_TOKEN confirmed: section 10 stop point).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

import pytest

from services import social_gate_push as push
from services import social_gate_release as R
from tests import social_gate_helpers as H

CT_9AM = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def texts(monkeypatch):
    sent = []
    monkeypatch.setattr(push, "_send_text", lambda body: sent.append(body) or True)
    monkeypatch.setattr(push, "TWILIO_RAIL_CLEARED", True)      # test only: see the stop point
    monkeypatch.delenv("SOCIAL_GATE_QUIET_HOURS", raising=False)
    return sent


def test_the_body_is_fixed_and_carries_no_item_content_or_id():
    assert push.PUSH_BODY == ("A reply is waiting for your approval. "
                              "https://approve.automotiveintelligence.io/")
    assert re.fullmatch(r"A reply is waiting for your approval\. https://[a-z.]+/", push.PUSH_BODY)


def test_the_text_sent_is_exactly_the_fixed_body_whatever_waits(texts, gate_fakes, monkeypatch):
    H.clock(monkeypatch)
    H.write_reply("dm-secret", message="Private words for Jane at 555-0100")
    R.run_gate_tick(CT_9AM)
    assert texts == [push.PUSH_BODY]
    assert "Jane" not in texts[0] and "dm-secret" not in texts[0]


def test_at_most_one_text_per_15_minutes(texts):
    assert push.maybe_push(CT_9AM, 1)["sent"] is True
    assert push.maybe_push(H.later(minutes=5), 2)["sent"] is False
    assert push.maybe_push(H.later(minutes=14), 1)["sent"] is False
    assert push.maybe_push(H.later(minutes=15), 1)["sent"] is True
    assert len(texts) == 2


def test_no_text_when_no_dm_draft_waits(texts):
    assert push.maybe_push(CT_9AM, 0)["sent"] is False and texts == []


def test_posts_and_pack_items_send_no_text(texts, gate_fakes, monkeypatch):
    H.clock(monkeypatch)
    p = H.write_export("e1")
    H.iris_pass(gate_fakes, p)
    H.write_reply("c1", kind="comment", in_reply_to="c1")
    R.run_gate_tick(CT_9AM)
    assert texts == []


@pytest.mark.parametrize("hour_ct,quiet", [(20, False), (21, True), (23, True), (0, True),
                                          (7, True), (8, False), (12, False)])
def test_quiet_hours_hold(texts, hour_ct, quiet):
    now = datetime(2027, 1, 4, (hour_ct + 6) % 24, 30, tzinfo=timezone.utc)
    assert push.maybe_push(now, 1)["sent"] is (not quiet)


def test_one_text_at_8_am_if_anything_still_waits(texts):
    night = [datetime(2027, 1, 5, h, 0, tzinfo=timezone.utc) for h in (4, 6, 9, 11, 13)]
    for t in night:                                             # 10 PM to 7 AM CT
        push.maybe_push(t, 1)
    assert texts == []
    assert push.maybe_push(datetime(2027, 1, 5, 14, 0, tzinfo=timezone.utc), 1)["sent"] is True
    assert push.maybe_push(datetime(2027, 1, 5, 14, 5, tzinfo=timezone.utc), 1)["sent"] is False


def test_michael_can_change_the_quiet_hours(texts, monkeypatch):
    monkeypatch.setenv("SOCIAL_GATE_QUIET_HOURS", "22-6")
    assert push.maybe_push(datetime(2027, 1, 5, 3, 30, tzinfo=timezone.utc), 1)["sent"] is True
    monkeypatch.setenv("SOCIAL_GATE_QUIET_HOURS", "nonsense")
    assert push.quiet_hours() == (21, 8)


def test_the_shipped_code_texts_nobody(monkeypatch):
    """Section 10 stop point: TWILIO_AUTH_TOKEN's rotation after Oct 21 isn't
    confirmed, so the send is held in code."""
    import importlib
    fresh = importlib.reload(push)
    try:
        sent = []
        monkeypatch.setattr(fresh, "_send_text", lambda body: sent.append(body) or True)
        assert fresh.TWILIO_RAIL_CLEARED is False
        r = fresh.maybe_push(CT_9AM, 1)
        assert r["sent"] is False and "not cleared" in r["reason"] and sent == []
    finally:
        importlib.reload(push)


def test_the_push_uses_the_existing_rail_and_no_new_secret_name():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "services", "social_gate_push.py"), encoding="utf-8").read()
    assert "core.notifier import _twilio_config" in src
    assert "os.environ.get(\"TWILIO" not in src and "getenv(\"TWILIO" not in src
