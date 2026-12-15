"""Studio Social approval gate, step 1: replies send nothing (spec R11, test 9).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

A reply is public words under a brand, so it waits for Michael like a post. In
step 1 no reply, comment or DM send leaves paperclip for any brand, whatever the
env says. Every send goes to a fake transport; nothing touches the network.
"""
from __future__ import annotations

from unittest import mock

import pytest

from tools import zernio_lock as L


class _Resp:
    status_code = 200
    text = "x"

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p

    def raise_for_status(self):
        return None


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_send(method, url, **kw):
        calls.append((method, url, kw))
        if "/inbox/comments" in url or "/inbox/mentions" in url:
            return _Resp({"data": [{"id": "new-1", "content": "Do you do Saturdays?",
                                    "accountUsername": "automotiveintelligence",
                                    "accountId": "acct-1", "platform": "instagram"}]})
        return _Resp({})

    monkeypatch.setattr(L, "_send", fake_send)
    monkeypatch.setenv("ZERNIO_API_KEY", "test-key-not-real")
    L.use_api_key(None)
    return calls


def _writes(calls):
    return [(m, u) for m, u, _ in calls if m != "GET"]


def _zpayload(text, conv_id, acct="69c8af386cb7b8cf4cabb001"):  # AvI instagram (mapped)
    return {"event": "message.received",
            "message": {"direction": "incoming", "text": text, "conversationId": conv_id,
                        "accountId": acct, "platform": "instagram"}}


@pytest.mark.parametrize("acct", [
    "69c8aef66cb7b8cf4cabaf67", "69c8af386cb7b8cf4cabb001",   # AvI
    "6a43fd0a9d9472faae32a6e6", "6a43fca79d9472faae32a2a0",   # AIPG
    "69c8ac0a6cb7b8cf4caba586", "69c8ac356cb7b8cf4caba743",   # WD
])
def test_concierge_dm_reply_sends_nothing_even_when_live(sent, monkeypatch, acct):
    from services import concierge as c
    monkeypatch.setenv("CONCIERGE_LIVE", "1")
    monkeypatch.setattr(c, "LIVE", True)
    monkeypatch.setattr(c, "BRAND_HOLD", set())
    c._SEEN.clear()
    reply_for = {"avi": "Book the free diagnostic: automotiveintelligence.io/diagnostic-call",
                 "aipg": "Here is the free Missed Call Playbook: theaiphoneguy.com/discovery",
                 "wd": "Start here: worshipdigital.co"}
    brand = c.ZERNIO_ACCOUNT_BRANDS[acct]
    kw = {"avi": "DIAGNOSTIC", "aipg": "PLAYBOOK", "wd": "SAMPLE"}[brand]
    with mock.patch.object(c, "_claude", return_value=reply_for[brand]):
        receipt = c.handle_zernio(_zpayload(f"Send the {kw}", conv_id=f"conv-{acct}", acct=acct))
    assert receipt["reply"] and receipt["hot"] is False      # it WOULD have replied
    assert receipt["send_status"] == 403                     # the gate held it
    assert sent == []                                        # nothing left paperclip


def test_concierge_send_helper_itself_is_refused(sent):
    from services import concierge as c
    assert c._zernio_send("conv-1", "hello", "acct-1") == 403
    assert sent == []


@pytest.mark.parametrize("fn_name", ["reply_to_comment", "reply_to_mention"])
def test_comment_and_mention_replies_send_nothing_even_when_verified(sent, monkeypatch, fn_name):
    from tools import zernio
    monkeypatch.setenv("ZERNIO_REPLY_VERIFIED", "1")
    monkeypatch.setattr(zernio, "_REPLY_VERIFIED", True)
    with pytest.raises(L.ZernioLockRefused):
        getattr(zernio, fn_name)("acct-1", "item-1", "Thanks for asking!")
    assert sent == []


def test_sonar_auto_reply_path_sends_nothing_with_its_own_check_passing(sent, monkeypatch):
    from services import sonar_classifier, sonar_inbox as SI
    monkeypatch.setattr(sonar_classifier, "_AUTO_SEND_WIRED", True)
    monkeypatch.setattr(SI, "handled_ids", lambda: {"seed"})
    monkeypatch.setattr(SI, "_mark_handled", lambda item: None)
    monkeypatch.setattr(SI, "_classify", lambda item: {"tier": "auto", "draft": "Yes, Saturdays too."})
    with mock.patch("services.brief_items.add", return_value=True):
        receipt = SI._run_sweep(commit=True)
    assert receipt["auto"] >= 1
    assert sent and _writes(sent) == []                       # it read, and only read


def test_no_reply_route_is_on_the_allow_list(sent):
    for path in ("/inbox/conversations/c1/messages", "/inbox/comments/p1",
                 "/inbox/comments/c1/reply", "/inbox/mentions/m1/reply",
                 "/inbox/comments/p1/reply", "/inbox/reviews/r1/reply"):
        with pytest.raises(L.ZernioLockRefused):
            L.call("POST", path, {"message": "hi", "accountId": "a"})
    assert sent == []


# --------------------------------------------------------------------------- Chatwoot road
# TP ruling Dec 15: the Chatwoot DM road is inside the gate too (R11).

def _cw_payload(text, inbox_id="1", conv_id=77):
    return {"event": "message_created", "message_type": "incoming", "content": text,
            "account": {"id": 1},
            "conversation": {"id": conv_id, "display_id": conv_id, "inbox_id": inbox_id,
                             "meta": {"channel": "Channel::Api"}}}


@pytest.fixture
def chatwoot_http(monkeypatch):
    """Records every HTTP call the concierge module makes (Chatwoot or anything)."""
    from services import concierge as c
    calls = []
    monkeypatch.setattr(c.requests, "post", lambda url, **kw: calls.append(url) or _Resp({}))
    monkeypatch.setattr(c.requests, "get", lambda url, **kw: calls.append(url) or _Resp({}))
    return calls


def test_chatwoot_send_helper_makes_no_http_call(chatwoot_http):
    from services import concierge as c
    assert c._send(1, 77, "Here is the link.") == 403
    assert chatwoot_http == []


@pytest.mark.parametrize("kw,inbox_brands", [
    ("DIAGNOSTIC", {"1": "*"}), ("PLAYBOOK", {"1": "*"}), ("SAMPLE", {"1": "*"}),
    ("BUILD", {"1": "*"}), ("DEMO2", {"1": "*"}), ("DIAGNOSTIC", {"1": "avi"}),
])
def test_chatwoot_reply_sends_nothing_even_when_live(chatwoot_http, monkeypatch, kw, inbox_brands):
    from services import concierge as c
    monkeypatch.setenv("CONCIERGE_LIVE", "1")
    monkeypatch.setattr(c, "LIVE", True)
    monkeypatch.setattr(c, "BRAND_HOLD", set())
    monkeypatch.setattr(c, "INBOX_BRANDS", inbox_brands)
    with mock.patch.object(c, "_claude", return_value="Here is the link you asked for."):
        receipt = c.handle_webhook(_cw_payload(f"Please send the {kw}"))
    assert receipt["reply"] and receipt["hot"] is False       # it WOULD have replied
    assert receipt["send_status"] == 403                      # the gate held it
    assert not any("/messages" in u for u in chatwoot_http)   # no reply left paperclip
    assert chatwoot_http == []                                # not hot: no handoff either


def test_chatwoot_hot_message_still_hands_off_to_a_human_but_sends_no_reply(chatwoot_http, monkeypatch):
    """The handoff only opens the conversation to a person (no public words), so
    LIVE still allows it. The reply itself never goes."""
    from services import concierge as c
    monkeypatch.setattr(c, "LIVE", True)
    monkeypatch.setattr(c, "BRAND_HOLD", set())
    monkeypatch.setattr(c, "INBOX_BRANDS", {"1": "*"})
    with mock.patch.object(c, "_claude", return_value="Sure."):
        c.handle_webhook(_cw_payload("What is the price of the DIAGNOSTIC?"))
    assert chatwoot_http and all(u.endswith("/toggle_status") for u in chatwoot_http)
