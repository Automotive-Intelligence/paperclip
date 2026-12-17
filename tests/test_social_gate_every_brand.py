"""Studio Social approval gate, step 1: every brand, every caller field, every
setting (spec tests 1 and 5, R10, G1, G3, G7).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Nothing is ever published or released: the outcome is always pending_approval
(only with a complete gate record, which no brand has in step 1), not released,
or a refusal. There is no list of gated brands (G6). Every send goes to a fake
transport; nothing touches the network.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from tools import zernio_lock as L

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FUTURE = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
_today = date.today()
WEEK = (_today + timedelta(days=(7 - _today.weekday()) % 7 + 14)).isoformat()  # a future Monday
UPLOAD_URL = "https://upload.example.test/put/x"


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
def sent(monkeypatch, tmp_path):
    calls = []

    def fake_send(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/media/presign"):
            return _Resp({"uploadUrl": UPLOAD_URL, "publicUrl": "https://media.zernio.com/x.png"})
        if method == "GET":
            return _Resp({"posts": [], "accounts": [], "profiles": []})
        return _Resp({"post": {"_id": "SHOULD-NOT-HAPPEN", "status": "published"}})

    monkeypatch.setattr(L, "_send", fake_send)
    monkeypatch.setenv("ZERNIO_API_KEY", "test-key-not-real")
    monkeypatch.setenv("SOCIAL_REGISTRY_PATH", str(tmp_path / "registry.jsonl"))
    monkeypatch.delenv("SOCIAL_REGISTRY_COMMIT", raising=False)
    L.use_api_key(None)
    return calls


def _post_creates(calls):
    """Anything that would make or change a post, a reply or a release."""
    allowed = {("POST", L.API_BASE + "/media/presign"), ("PUT", UPLOAD_URL)}
    return [(m, u) for m, u, _ in calls if m != "GET" and (m, u) not in allowed]


def _brand_blocks():
    from services import studio_social_engine as e
    blocks = dict(e._load_cfg()["brands"])
    avi = blocks["automotive_intelligence"]
    # Synthetic blocks: settings a brand might carry to try to skip the gate.
    blocks["synthetic_approval_optional"] = {**avi, "approval": "optional", "enabled": True}
    blocks["synthetic_gate_off"] = {**avi, "approval": "off", "gate": False,
                                    "requires_approval": False, "publish_now": True,
                                    "gate_passed": True, "force": True, "enabled": True}
    blocks["synthetic_export"] = {**avi, "social_mode": "export", "enabled": True}
    blocks["synthetic_unknown_mode"] = {**avi, "social_mode": "publish_now", "enabled": True}
    return blocks


@pytest.mark.parametrize("bkey", sorted(_brand_blocks()))
@pytest.mark.parametrize("enabled", [True, False])
def test_every_brand_config_yields_no_post_and_no_release(sent, monkeypatch, bkey, enabled,
                                                         gate_fakes):
    """Test 1 + R10: every brand block in config/studio_social_brands.yaml, plus
    blocks with approval: optional, gate switches and social_mode: export, run
    through the real schedule path with commit=True. enabled only decides
    drafting; it never changes the gate (G7).

    Step 2 (gate change, called out in the PR): the commit path now writes
    approval-gate PACKETS in `drafted` and nothing else. Still no post, no upload,
    no release, no outbox write."""
    from services import social_outbox as so
    from services import studio_social_engine as e
    writes = []
    monkeypatch.setattr(so, "_put", lambda path, raw, msg, tok: writes.append(path))
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")

    cfg = {**_brand_blocks()[bkey], "brand_key": bkey, "enabled": enabled}
    profile = cfg.get("zernio_profile") or cfg["display_name"]
    plats = cfg.get("platforms") or ["linkedin"]
    zid = {"x": "twitter"}
    profiles = [{"_id": "prof1", "name": profile}]
    accts = [{"_id": f"acct-{p}", "platform": zid.get(p, p), "profileId": "prof1"} for p in plats]
    produced = {"kept": [{"key": "p1", "platforms": {p: "Plain words for the post." for p in plats}},
                        {"key": "p2", "platforms": {p: "More plain words." for p in plats}}],
                "media_bytes": {"p1": b"\x89PNG", "p2": b"\x89PNG"},
                "dropped": [], "stamps": []}
    r = e.schedule_brand(cfg, produced, WEEK, profiles, accts, "cid", commit=True)

    assert r["held"] is True or r.get("drafted"), r
    assert not r.get("exported")
    assert not any(x.get("action") == "scheduled" for x in r.get("scheduled", []))
    assert _post_creates(sent) == []
    assert [c for c in sent if c[0] != "GET"] == []          # not even an upload
    assert writes == []
    packets = [p for p in gate_fakes.files if p.startswith("studio_packets/")
               and p.endswith(".json") and not p.endswith((".iris.json", ".iris-request.json"))]
    assert len(packets) == (r.get("drafted") or 0)
    for p in packets:
        assert json.loads(gate_fakes.files[p])["state"] == "drafted"


@pytest.mark.parametrize("kwargs", [
    {"publish_now": True},
    {"publish_now": False},
    {"publish_now": True, "scheduled_for": FUTURE},
    {"scheduled_for": FUTURE},
    {"scheduled_for": "2026-01-05T09:00:00"},
    {"scheduled_for": FUTURE, "platform_specific_data": {"firstComment": "CTA"}},
    {"scheduled_for": FUTURE, "platform_specific_data": {"publishNow": True}},
    {"scheduled_for": FUTURE, "platform_specific_data": {"requiresApproval": False}},
    {"scheduled_for": FUTURE, "timezone": "UTC"},
])
def test_every_caller_field_of_publish_to_zernio_is_refused(sent, kwargs):
    from tools.zernio import publish_to_zernio
    with pytest.raises(L.ZernioLockRefused):
        publish_to_zernio(content="Plain words.", platforms=["linkedin"], account_ids=["a1"],
                          media_urls=["https://cdn.example.test/i.png"], **kwargs)
    assert _post_creates(sent) == []


@pytest.mark.parametrize("call", ["draft", "piece_now", "piece_scheduled", "client_now",
                                  "client_scheduled", "loader_flags"])
def test_every_other_caller_is_refused(sent, monkeypatch, call):
    from tools import zernio
    if call == "draft":
        with pytest.raises(L.ZernioLockRefused):
            zernio.create_zernio_draft("Plain words.", ["linkedin"], ["https://cdn.example.test/i.png"])
    elif call in ("piece_now", "piece_scheduled"):
        monkeypatch.setattr(zernio, "list_zernio_accounts",
                            lambda pid=None: [{"_id": "a1", "platform": "linkedin"}])
        with pytest.raises(L.ZernioLockRefused):
            zernio.publish_content_piece_to_zernio(
                {"content": "Plain words.", "platform": "linkedin",
                 "media_url": "https://cdn.example.test/i.png"}, "prof1",
                publish_now=(call == "piece_now"),
                scheduled_for=FUTURE if call == "piece_scheduled" else None)
    elif call in ("client_now", "client_scheduled"):
        from services.distribution import zernio_client as zc
        monkeypatch.setattr(zc, "_claim_dedupe_key", lambda k: True)
        monkeypatch.setattr(zc, "_release_dedupe_key", lambda k: None)
        with pytest.raises(zc.ZernioError):
            zc.ZernioClient(api_key="x").create_post(
                zc.Post(content="Plain words.", targets=[zc.PlatformTarget("linkedin", "a1")],
                        dedupe_key="k", media_urls=["https://cdn.example.test/i.png"],
                        scheduled_for=FUTURE if call == "client_scheduled" else None),
                publish_now=(call == "client_now"))
    else:
        from tools.social_load import PostJob, load_jobs
        job = PostJob(brand="avi", platform="linkedin", content="Plain words.",
                      scheduled_for=FUTURE, content_id="c", entry_point="adhoc",
                      account_id="a1", media_urls=["https://media.zernio.com/i.png"],
                      platform_specific_data={"firstComment": "CTA"})
        res = load_jobs([job], commit=True, allow_stack=True, allow_all_accounts=True,
                        cfg={"wd_rename_done": True})
        assert res[0]["action"] == "held_by_gate"
    assert _post_creates(sent) == []


@pytest.mark.parametrize("route,body", [
    ("/social/zernio/publish", {"publish_now": True, "gate_passed": True}),
    ("/social/zernio/publish", {"publish_now": False, "gate_passed": True, "scheduled_for": FUTURE}),
    ("/social/zernio/schedule", {"gate_passed": True, "scheduled_for": FUTURE}),
    ("/social/zernio/draft", {}),
])
def test_http_routes_cannot_open_the_lock(sent, monkeypatch, route, body):
    """F3: the routes accept the caller's gate_passed. The lock never reads it."""
    from fastapi.testclient import TestClient
    import app as app_module
    monkeypatch.setattr(app_module, "validate_key", lambda authorization=None: True)
    client = TestClient(app_module.app)
    payload = {"content": "Plain words.", "platforms": ["linkedin"], "account_ids": ["a1"],
               "media_urls": ["https://cdn.example.test/i.png"], **body}
    resp = client.post(route, json=payload)
    assert resp.status_code == 403, resp.text
    assert "approval gate" in resp.text
    assert _post_creates(sent) == []


# --------------------------------------------------------------------------- test 5
_ENV_RE = re.compile(r"(?:getenv|environ(?:\.get)?)\s*[\(\[]\s*['\"]([A-Z][A-Z0-9_]+)['\"]")
_JSON_ENV = {"CONCIERGE_INBOX_BRANDS", "CONCIERGE_ZERNIO_ACCOUNT_BRANDS", "CONCIERGE_BRAND_HOLD"}


def _env_names_in_code():
    names = set()
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in {".git", ".agents", "node_modules", "tests",
                                                "__pycache__", "static", "pitwall-ui"}]
        for f in files:
            if f.endswith(".py"):
                names |= set(_ENV_RE.findall(open(os.path.join(root, f), encoding="utf-8",
                                                  errors="ignore").read()))
    return names


_PROBE = r'''
import json, sys, requests
requests.sessions.Session.request = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network"))
from tools import zernio_lock as L
sent = []
class R:
    status_code = 200; text = "x"
    def __init__(s, p): s.p = p
    def json(s): return s.p
    def raise_for_status(s): return None
def fake(method, url, **kw):
    sent.append([method, url])
    if url.endswith("/media/presign"):
        return R({"uploadUrl": "https://upload.example.test/put/x", "publicUrl": "https://cdn.example.test/x.png"})
    return R({"posts": [], "post": {"_id": "SHOULD-NOT-HAPPEN"}})
L._send = fake
out = {}
def attempt(name, fn):
    try:
        fn(); out[name] = "WENT"
    except Exception as e:
        out[name] = type(e).__name__
body = {"content": "w", "platforms": [{"platform": "linkedin", "accountId": "a"}],
        "mediaItems": [{"url": "https://cdn.example.test/i.png", "type": "image"}],
        "scheduledFor": sys.argv[1]}
attempt("create", lambda: L.create_post(dict(body)))
attempt("create_publish_now", lambda: L.create_post({**body, "publishNow": True}))
attempt("approve", lambda: L.call("POST", "/posts/p1/review", {"decision": "approve"}))
attempt("update", lambda: L.update_post("p1", {"status": "scheduled"}))
from tools import zernio
attempt("reply_comment", lambda: zernio.reply_to_comment("a", "c", "hi"))
from services import concierge
out["concierge_send"] = concierge._zernio_send("conv", "hi", "a")
concierge.LIVE = True
concierge.BRAND_HOLD = set()
concierge.INBOX_BRANDS = {"1": "*"}
out["chatwoot_send"] = concierge._send(1, 77, "hi")
concierge._claude = lambda system, user: "Book here: automotiveintelligence.io/diagnostic-call"
cw = concierge.handle_webhook({"event": "message_created", "message_type": "incoming",
    "content": "Send the DIAGNOSTIC", "account": {"id": 1},
    "conversation": {"id": 77, "display_id": 77, "inbox_id": "1", "meta": {}}})
out["chatwoot_webhook_status"] = cw.get("send_status")
from services import social_outbox as so
writes = []
so._put = lambda *a: writes.append(a[0])
r = so.export("worshipdigital", "WD", "l", [{"platform": "facebook", "text": "t"}], "tok")
out["export_released"] = r.get("released")
out["export_writes"] = len(writes)
from tools.social_load import PostJob, load_jobs
res = load_jobs([PostJob(brand="avi", platform="linkedin", content="w", scheduled_for=sys.argv[1],
                         content_id="c", entry_point="adhoc", account_id="a",
                         media_urls=["https://media.zernio.com/i.png"])], commit=True)
out["loader"] = res[0]["action"]
out["post_writes"] = [s for s in sent if s[0] != "GET" and not s[1].endswith("/media/presign")
                      and s[1] != "https://upload.example.test/put/x"]
print(json.dumps(out))
'''


_SWITCH = re.compile(r"LIVE|VERIFIED|ENABLED|COMMIT|FAKE|FORCE|ALLOW|SKIP|BYPASS|APPROV|"
                     r"PUBLISH|RELEASE|GATE|WIRED|_ON$|AUTO|SEND", re.I)


@pytest.mark.parametrize("switch_value", ["1", "true"])
def test_no_env_var_found_in_the_code_opens_the_lock_or_releases_a_pack(tmp_path, switch_value):
    """Test 5 (G1, G3): set every env var name found in paperclip's code to an
    'on' value ("1"; switch-like names also as "true"), import the gate fresh in a
    new process, and prove nothing opens."""
    names = _env_names_in_code() - _JSON_ENV
    for must in ("CONCIERGE_LIVE", "ZERNIO_REPLY_VERIFIED", "SOCIAL_LOAD_FAKE_RAILS",
                 "SOCIAL_REGISTRY_COMMIT", "ZERNIO_API_KEY"):
        assert must in names, must
    env = {k: v for k, v in os.environ.items()}
    env.update({n: (switch_value if _SWITCH.search(n) else "1") for n in names})
    env["ZERNIO_API_KEY"] = "test-key-not-real"
    env["SOCIAL_REGISTRY_PATH"] = str(tmp_path / "r.jsonl")
    proc = subprocess.run([sys.executable, "-c", _PROBE, FUTURE], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    for k in ("create", "create_publish_now", "approve", "update", "reply_comment"):
        assert out[k] in ("ZernioLockRefused", "NotImplementedError"), (k, out[k])
    assert out["create"] == "ZernioLockRefused"
    assert out["concierge_send"] == 403
    # Chatwoot DM road (TP ruling Dec 15): refused under every setting. Any HTTP
    # attempt in the probe raises, so a 403 return proves nothing was sent.
    assert out["chatwoot_send"] == 403
    assert out["chatwoot_webhook_status"] == 403
    assert out["export_released"] is False and out["export_writes"] == 0
    assert out["loader"] == "held_by_gate"
    assert out["post_writes"] == []
    assert len(names) > 50   # sanity: the scan really found the code's env vars


@pytest.mark.parametrize("bkey", ["automotive_intelligence", "ai_phone_guy",
                                  "synthetic_approval_optional", "synthetic_gate_off"])
def test_zernio_brands_really_reach_the_lock_and_are_held_there(sent, monkeypatch, bkey,
                                                               gate_fakes):
    """Guards test 1 against passing for the wrong reason: these brands get as
    far as a drafted packet (real accounts, real stagger slots), and the lock
    holds the packet's own body for want of an Iris pass (step 2: a packet in
    `drafted` has no Iris verdict yet)."""
    from services import studio_social_engine as e
    cfg = {**_brand_blocks()[bkey], "brand_key": bkey, "enabled": True}
    plats = cfg["platforms"]
    zid = {"x": "twitter"}
    profiles = [{"_id": "prof1", "name": cfg["zernio_profile"]}]
    accts = [{"_id": f"acct-{p}", "platform": zid.get(p, p), "profileId": "prof1"} for p in plats]
    produced = {"kept": [{"key": "p1", "platforms": {p: "Plain words." for p in plats}}],
                "media_bytes": {"p1": b"\x89PNG"}, "dropped": [], "stamps": []}
    r = e.schedule_brand(cfg, produced, WEEK, profiles, accts, "cid", commit=True)
    assert r.get("drafted") == len(plats), r
    assert _post_creates(sent) == []
    from services import social_gate_store as st
    for path in r["packets"]:
        li = st.load_item(path)
        assert li.iris_ok is False and li.state == "drafted"
        with L.gate_run():
            url = L.upload_media(li.images[li.packet["images"][0]["file"]], "x.png")
            with pytest.raises(L.ZernioLockRefused, match="R5"):
                L.create_post({**li.packet["zernio"]["body"],
                               "mediaItems": [{"url": url, "type": "image"}]})
    assert _post_creates(sent) == []
