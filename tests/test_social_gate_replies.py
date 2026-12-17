"""Studio Social approval gate: replies send nothing unapproved (step 1 spec R11,
test 9; step 2 section 2, reply road).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

A reply is public words under a brand, so it waits for Michael like a post. No
reply, comment or DM send leaves paperclip for any brand, whatever the env says.
Step 2 changed two tests here: a Zernio DM or comment reply is now written as a
DRAFT packet for the approval page (it still sends nothing), so the tests check
the draft and that nothing was sent, instead of the old 403 send status. Every
send goes to a fake transport; nothing touches the network.
"""
from __future__ import annotations

import os
import re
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


_INBOX_ITEM = {"id": "new-1", "content": "Do you do Saturdays?",
               "accountUsername": "automotiveintelligence",
               "accountId": "acct-1", "platform": "instagram"}


class _Calls(list):
    """Recorded transport calls; `extra` adds fields to the inbox item served."""
    extra: dict = {}


@pytest.fixture
def sent(monkeypatch):
    calls = _Calls()
    calls.extra = {}

    def fake_send(method, url, **kw):
        calls.append((method, url, kw))
        if "/inbox/comments" in url or "/inbox/mentions" in url:
            return _Resp({"data": [dict(_INBOX_ITEM, **calls.extra)]})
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
def test_concierge_dm_reply_sends_nothing_even_when_live(sent, gate_fakes, monkeypatch, acct):
    from services import concierge as c
    from services import social_gate_store as st
    monkeypatch.setenv("CONCIERGE_LIVE", "1")
    monkeypatch.setattr(c, "LIVE", True)
    monkeypatch.setattr(c, "BRAND_HOLD", set())
    c._SEEN.clear()
    reply_for = {"avi": "Book the free diagnostic: automotiveintelligence.io/diagnostic-call",
                 "aipg": "Here is the free Missed Call Playbook: theaiphoneguy.com/discovery",
                 "wd": "Start here: worshipdigital.co"}
    brand = c.ZERNIO_ACCOUNT_BRANDS[acct]
    kw = {"avi": "DIAGNOSTIC", "aipg": "PLAYBOOK", "wd": "SAMPLE"}[brand]
    payload = _zpayload(f"Send the {kw}", conv_id=f"conv-{acct}", acct=acct)
    payload["message"]["id"] = f"msg-{acct}"
    with mock.patch.object(c, "_claude", return_value=reply_for[brand]):
        receipt = c.handle_zernio(payload)
    assert receipt["reply"] and receipt["hot"] is False      # it WOULD have replied
    assert "send_status" not in receipt                      # no send was even tried
    assert receipt["draft"].startswith("drafted: ")          # a draft for Michael instead
    packets = [p for p in gate_fakes.files if p.endswith(".json") and "/dm-" in p]
    assert len(packets) == 1 and st.load_item(packets[0]).state == "drafted"
    assert sent == []                                        # nothing left paperclip


def test_concierge_dm_with_no_message_id_drafts_nothing_and_sends_nothing(sent, gate_fakes,
                                                                         monkeypatch):
    from services import concierge as c
    monkeypatch.setattr(c, "LIVE", True)
    monkeypatch.setattr(c, "BRAND_HOLD", set())
    c._SEEN.clear()
    with mock.patch.object(c, "_claude", return_value="Book here: automotiveintelligence.io"):
        receipt = c.handle_zernio(_zpayload("Send the DIAGNOSTIC", conv_id="conv-x"))
    assert receipt["draft"].startswith("not drafted")
    assert gate_fakes.writes == [] and sent == []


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


@pytest.mark.parametrize("has_ids", [True, False])
def test_sonar_auto_reply_path_sends_nothing_with_its_own_check_passing(sent, gate_fakes,
                                                                       monkeypatch, has_ids):
    """Step 2: an 'auto' comment reply becomes a draft packet for the approval page
    when Zernio's record carries the post and comment ids, and an escalation to a
    human when it doesn't. Either way it only reads."""
    from services import sonar_classifier, sonar_inbox as SI
    if has_ids:
        sent.extra = {"postId": "post-9", "commentId": "cmt-9"}
    monkeypatch.setattr(sonar_classifier, "_AUTO_SEND_WIRED", True)
    monkeypatch.setattr(SI, "handled_ids", lambda: {"seed"})
    monkeypatch.setattr(SI, "_mark_handled", lambda item: None)
    monkeypatch.setattr(SI, "_classify", lambda item: {"tier": "auto", "draft": "Yes, Saturdays too."})
    with mock.patch("services.brief_items.add", return_value=True):
        receipt = SI._run_sweep(commit=True)
    if has_ids:
        assert receipt["auto"] >= 1
        assert any("/comment-post-9-cmt-9.json" in p for p in gate_fakes.writes)
    else:
        assert receipt["auto"] == 0 and receipt["escalations"] >= 1
        assert gate_fakes.writes == []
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


# --------------------------------------------------------------------------- R11 static scan
# Only services/concierge.py may build a Chatwoot reply call, and there _send is
# held (it makes no HTTP call). This scan fails if any other file builds Chatwoot's
# conversation messages path, or holds a Chatwoot API host together with
# "messages", in any form, including pieces joined with +, commas, a backslash
# line break or Python's implicit join. Same file set as test 2: code, config and
# web files, static/ included; markdown is prose and is not scanned.
# Words this scan hunts for are written backwards so this file never matches itself.
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CW_ALLOWED = os.path.join("services", "concierge.py")
_CONV, _MSGS = "snoitasrevnoc"[::-1], "segassem"[::-1]
_CW = "toowtahc"[::-1]
_CW_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".sh", ".yaml",
           ".yml", ".json", ".toml", ".cfg", ".ini", ".html", ".htm", ".css"}
_CW_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"}
_CW_JOIN = re.compile(r"[\"'`]\s*(?:\\\s*)?[+,]?\s*(?:\\\s*)?[\"'`]")
# conversations/<anything but a slash>/messages once quotes, +, commas and spaces
# are gone: f-strings, %s, .format, "a/" + id + "/b" and template literals all
# land here. Zernio's inbox path (/inbox/conversations/...) is not Chatwoot and is
# governed by the lock's allow-list, which refuses it.
_CW_PATH = re.compile(r"(?<!/inbox)/" + _CONV + r"/[^/]{1,80}/" + _MSGS)
# The same three pieces as separate items of a join, as in "/".join([..]) or
# posixpath.join(base, <conversations>, cid, <messages>).
_CW_PARTS = re.compile(r"[\"'`]/?" + _CONV + r"/?[\"'`]\s*,[^;]{1,120}?,\s*[\"'`]/?"
                       + _MSGS + r"/?[\"'`]", re.S)
# A Chatwoot API host: the env names that carry it, Chatwoot's cloud host, or the
# WD portal Chatwoot runs on.
_CW_HOST = re.compile(_CW + r"[_-]?(url|base|host|api_?url|domain)\b|" + _CW + r"\.com|"
                      + re.escape("oc.latigidpihsrow.latrop"[::-1]))
_CW_WORD = re.compile(r"\b" + _MSGS + r"\b")


def _cw_files():
    for root, dirs, files in os.walk(_REPO):
        dirs[:] = [d for d in dirs if d not in _CW_SKIP]
        for f in files:
            if os.path.splitext(f)[1] in _CW_EXT:
                yield os.path.relpath(os.path.join(root, f), _REPO)


def _cw_hits(src):
    joined = _CW_JOIN.sub("", src).lower()
    squashed = re.sub(r"[\s\"'`+,]", "", src).lower()
    hits = []
    if _CW_PATH.search(squashed):
        hits.append("conversation messages path")
    if _CW_PARTS.search(src.lower()):
        hits.append("conversation messages path in join pieces")
    if _CW_HOST.search(joined) and _CW_WORD.search(joined):
        hits.append("chatwoot host plus messages")
    return hits


def test_only_concierge_builds_a_chatwoot_reply_call():
    offenders = []
    for rel in _cw_files():
        if rel == _CW_ALLOWED:
            continue
        try:
            src = open(os.path.join(_REPO, rel), encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for hit in _cw_hits(src):
            offenders.append((rel, hit))
    assert offenders == [], (
        "Only services/concierge.py may build a Chatwoot reply call, and there it is "
        f"held by the approval gate (R11). Found: {offenders}")


_H = "oc.latigidpihsrow.latrop"[::-1]
_U = _CW.upper() + "_URL"


@pytest.mark.parametrize("src", [
    'u = f"{BASE}/api/v1/accounts/{a}/' + _CONV + '/{c}/' + _MSGS + '"',
    'u = BASE + "/api/v1/accounts/" + a + "/' + _CONV + '/" + str(c) + "/' + _MSGS + '"',
    'u = "/' + _CONV + '/%s/' + _MSGS + '" % c',
    'u = "/' + _CONV + '/{}/' + _MSGS + '".format(c)',
    'u = `${base}/' + _CONV + '/${id}/' + _MSGS + '`',
    'u = "/' + _CONV[:4] + '" "' + _CONV[4:] + '/" + c + "/mess" + "ages"',
    'u = "/".join([base, "' + _CONV + '", str(c), "' + _MSGS + '"])',
    'u = posixpath.join(base, "' + _CONV + '", c, "' + _MSGS + '")',
    'b = os.getenv("' + _U + '")\nrequests.post(b + "/x", json={"' + _MSGS + '": 1})',
    'b = "https://' + _H + '"\nmsg_path = "' + _MSGS + '"',
    'b = "https://app.' + _CW + chr(46) + 'com"\nk = "' + _MSGS + '"',
    'b = "https://por" + "tal' + _H[6:] + '"\nk = "mess" + "ages"',
])
def test_the_chatwoot_scan_catches_every_spelling(src):
    assert _cw_hits(src), src


@pytest.mark.parametrize("src", [
    'u = "/' + _CONV + '/' + _MSGS + '"',                       # GHL: no conversation id
    'u = f"/inbox/' + _CONV + '/{c}/' + _MSGS + '"',            # Zernio inbox, lock refuses it
    'u = f"{BASE}/' + _CONV + '/{c}/toggle_status"',              # handoff, not a reply
    'h = "' + _H + '"  # reachability probe only',
])
def test_the_chatwoot_scan_lets_other_paths_through(src):
    assert not _cw_hits(src), src
