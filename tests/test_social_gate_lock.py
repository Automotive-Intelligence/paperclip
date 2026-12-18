"""Studio Social approval gate, step 1: THE lock (tools/zernio_lock.py).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Spec: agent-gateway team/next/cto-spec-studio-social-gate-step-1-2026-12-14.md
Covers spec tests 2, 3, 10 and 12, and requirements R1 to R5.

No test here touches the network. Every send goes to a fake transport.
"""
from __future__ import annotations

import inspect
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

from services import social_gate_record as gr
from tools import zernio_lock as L

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FUTURE = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
PAST = "2026-01-05T09:00:00"
IMG = "a" * 64


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.text = "x"

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


@pytest.fixture
def sent(monkeypatch):
    """Fake HTTP: records every (method, url, kwargs) the lock would send."""
    calls = []

    def fake_send(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/media/presign"):
            return FakeResponse({"uploadUrl": "https://upload.example.test/put/x",
                                 "publicUrl": "https://cdn.example.test/x.png"})
        return FakeResponse({"post": {"_id": "p1", "status": "pending_approval"}})

    monkeypatch.setattr(L, "_send", fake_send)
    monkeypatch.setenv("ZERNIO_API_KEY", "test-key-not-real")
    L.use_api_key(None)
    return calls


def _body(**over):
    b = {"content": "Words for the post.",
         "platforms": [{"platform": "linkedin", "accountId": "acct1",
                        "platformSpecificData": {"firstComment": "The CTA."}}],
         "mediaItems": [{"url": "https://cdn.example.test/img.png", "type": "image"}],
         "scheduledFor": FUTURE, "timezone": "America/Chicago"}
    b.update(over)
    return b


MEDIA_URL = "https://cdn.example.test/img.png"


def _complete_record_for(body, media=None):
    """Step 2 (gate change, called out in the PR): the record's fingerprint is the
    one function in services/social_gate_fingerprint.py, over the body and the
    SHA-256 of the media bytes the lock uploaded in this run."""
    from services import social_gate_fingerprint as F
    media = media if media is not None else [{"type": "image", "sha256": IMG}]
    fp = F.fingerprint(F.zernio_item({k: v for k, v in body.items() if k != "mediaItems"},
                                     profile_id="prof1", media=media))
    return {"iris_verdict": "pass", "image_sha256": IMG, "packet_fingerprint": fp,
            "post_id": "post-1", "profile_id": "prof1"}


@pytest.fixture(autouse=True)
def _uploaded_in_this_run():
    """Test-only: the bodies below carry MEDIA_URL, so this run's upload record
    (S2-2) says the lock uploaded it, with bytes hashing to IMG. Production fills
    this only from zernio_lock.upload_media, inside a gate run."""
    prev = getattr(L._RUN, "uploads", None)
    L._RUN.uploads = {MEDIA_URL: IMG}
    yield
    L._RUN.uploads = prev


@pytest.fixture
def with_record(monkeypatch):
    """Test-only: pretend the record store holds a complete record for whatever
    body is sent. Production finds records only among packets paperclip read
    from avo-telemetry (services/social_gate_store.record_for_zernio_body)."""
    monkeypatch.setattr(gr, "find_record_for_post",
                        lambda body, media: _complete_record_for(body, media))


# --------------------------------------------------------------------------- test 2 (G2, SP1)
# Every host word below is written backwards so this file never holds the thing
# it hunts for, not even after its own string pieces are joined.
_ZHOST = "moc.oinrez"[::-1]              # Zernio's API host; API_BASE sits on it
_NON_API_HOSTS = ("docs", "media")       # named non-API hosts: docs. and media.
_OLD_HOST = "ved.etalteg"[::-1]          # Late, Zernio's former name
_DOTCOM = chr(46) + "com"                # dot-com, kept out of this file's own text
# A string literal that STARTS like a Zernio posts path ("/posts", "/v1/posts",
# "/posts/{id}/review", "/profiles/{id}/posts"). Other APIs' paths such as GHL's
# "/blogs/posts" do not start that way. tests/ is exempt from this one check only:
# gate tests must name the paths they refuse, and without the host (checked
# everywhere, tests included) a path alone cannot reach Zernio.
_PATH_PATTERNS = [re.compile("[\"']" + "(/v1)?" + "/po" + "sts" + "([\"'/?{]|$)"),
                  re.compile("[\"']" + "(/v1)?" + "/profiles/[^\"']*" + "/po" + "sts" + "[\"'/?]")]
_SDK_PATTERNS = [re.compile(r"^\s*(from|import)\s+(zer" + r"nio|la" + r"te)(\s|\.|$|,)", re.M),
                 re.compile(r"(import_module|__import__)\(\s*['\"](zer" + r"nio|la" + r"te)\b")]
# Code is anything that can run or be served: scripts, config, and the web files
# under static/ and the UI folders. Markdown (.md) is not scanned: it is prose for
# people and agents, is never imported, executed or served by this app, and the
# shared key path those readers hold is closed by step 3, not by this lock.
_CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".sh", ".yaml",
             ".yml", ".json", ".toml", ".cfg", ".ini", ".html", ".htm", ".css"}
# Only tool and cache folders are skipped. static/ IS scanned (Security P2).
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"}
LOCK_FILE = os.path.join("tools", "zernio_lock.py")

# Pieces of a string joined with +, a comma (as in "".join([...])), a backslash
# line break, or nothing (Python's implicit join) become one piece, so a host
# split as "zer" + "nio" plus its dot-com reads as the whole host.
_JOIN = re.compile(r"[\"'`]\s*(?:\\\s*)?[+,]?\s*(?:\\\s*)?[\"'`]")
# A host finished by code: a piece that starts with dot-com, or a placeholder in
# an f-string or template followed by dot-com. Neither appears anywhere in this repo today; one would mean a host
# is being put together out of sight of the checks below.
_HOST_TAIL = re.compile(r"[\"'`]\.com\b|\}\.com\b", re.I)
_ENV_NAME = re.compile(r"[A-Z0-9_]*" + "OINREZ"[::-1] + r"[A-Z0-9_]*")
_ENV_LOOKUP = re.compile(r"(?:getenv|environ)[^\n]{0,20}?[\"'`]([A-Za-z0-9_]+)[\"'`]")


def _code_files():
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), REPO)
            if os.path.splitext(f)[1] in _CODE_EXT or (f.startswith("requirements") and f.endswith(".txt")):
                yield rel


def _joined(src):
    return _JOIN.sub("", src)


def _zernio_host_hits(src):
    """Every Zernio host in src after joining pieces, except docs. and media.
    (named non-API hosts) standing on their own."""
    text = _joined(src).lower()
    hits = []
    for m in re.finditer(re.escape(_ZHOST), text):
        before = text[:m.start()]
        label = re.search(r"([a-z0-9-]+)\.$", before)
        ok = (label is not None and label.group(1) in _NON_API_HOSTS
              and not re.search(r"[a-z0-9.-]$", before[:label.start()]))
        if not ok:
            hits.append(text[max(0, m.start() - 20):m.end() + 10])
    if _OLD_HOST in text:
        hits.append(_OLD_HOST)
    return hits


def _zernio_env_url_names(src):
    text = _joined(src)
    names = set(_ENV_NAME.findall(text))
    names |= {n for n in _ENV_LOOKUP.findall(text) if "OINREZ"[::-1] in n.upper()}
    return sorted(n for n in names if "URL" in n.upper() or "BASE" in n.upper())


def test_only_the_lock_holds_the_zernio_host_paths_or_sdk():
    offenders = []
    for rel in _code_files():
        if rel == LOCK_FILE:
            continue
        try:
            src = open(os.path.join(REPO, rel), encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for hit in _zernio_host_hits(src):
            offenders.append((rel, "host", hit))
        for name in _zernio_env_url_names(src):
            offenders.append((rel, "env var naming a Zernio URL or base", name))
        if _HOST_TAIL.search(_joined(src)):
            offenders.append((rel, "host built in pieces", _HOST_TAIL.search(_joined(src)).group(0)))
        for pat in _SDK_PATTERNS:
            if pat.search(src):
                offenders.append((rel, "sdk", pat.pattern))
        if not rel.startswith("tests" + os.sep):
            for pat in _PATH_PATTERNS:
                if pat.search(src):
                    offenders.append((rel, "path", pat.pattern))
        if rel.startswith("requirements") and re.search(r"zernio|late-sdk", src, re.I):
            offenders.append((rel, "zernio sdk requirement"))
    assert offenders == [], (
        "Only tools/zernio_lock.py may hold Zernio's API host (or a Zernio URL/BASE env "
        "var), a posts/review path or the zernio SDK. Route the call through the lock "
        f"instead: {offenders}")


@pytest.mark.parametrize("src", [
    'u = "https://' + _ZHOST + '/api/v1/posts"',
    'u = "https://api.' + _ZHOST + '/v1"',
    'u = "https://zer" + "nio' + _DOTCOM + '/api/v1"',
    'u = ("https://zer"\n     "nio' + _DOTCOM + '/api")',
    'u = "".join(["https://zer", "nio", "' + _DOTCOM + '"])',
    "u = 'zer' + \\\n    'nio" + _DOTCOM + "'",
    'u = f"https://{h}' + _DOTCOM + '/api/v1"',
    'u = "https://" + h + "' + _DOTCOM + '/api"',
    'b = os.getenv("' + "OINREZ"[::-1] + '_BASE_URL")',
    'b = os.environ["' + "oinrez"[::-1] + '_api_url"]',
    'B = "' + "OINREZ"[::-1] + '_" + "BASE"',
    'u = "https://evil-media.' + _ZHOST + '/x"',
    'u = "https://x.docs.' + _ZHOST + '/x"',
    'u = "https://' + _OLD_HOST + '/api"',
])
def test_the_host_scan_catches_every_spelling(src):
    """The scan above must not be beaten by a host or base URL split into pieces."""
    found = (_zernio_host_hits(src) or _zernio_env_url_names(src)
             or _HOST_TAIL.search(_joined(src)))
    assert found, src


@pytest.mark.parametrize("src", [
    'u = "https://media.' + _ZHOST + '/i.png"',
    'u = "https://docs.' + _ZHOST + '/api"',
    'def get_' + "oinrez"[::-1] + '_connect_url(): pass',
])
def test_the_host_scan_lets_named_non_api_hosts_through(src):
    assert not _zernio_host_hits(src)
    assert not _zernio_env_url_names(src)
    assert not _HOST_TAIL.search(_joined(src))


def test_the_lock_file_is_the_one_that_holds_them():
    src = open(os.path.join(REPO, LOCK_FILE), encoding="utf-8").read()
    assert _zernio_host_hits(src)


def test_former_host_files_read_through_the_lock_with_get_only(sent, monkeypatch):
    """sonar_inbox, linkedin_comments_to_twenty and llm_ledger used to hold the
    host. They now read through the lock, and send nothing but GET."""
    from services import llm_ledger, linkedin_comments_to_twenty as lc, sonar_inbox
    sonar_inbox._pull("/inbox/comments", {"limit": 100})
    lc.zernio_get("/inbox/comments", {"limit": 100})
    llm_ledger.zernio_spend()
    assert len(sent) == 3
    assert {m for m, _, _ in sent} == {"GET"}
    for rel in ("services/sonar_inbox.py", "services/linkedin_comments_to_twenty.py",
                "services/llm_ledger.py"):
        src = open(os.path.join(REPO, rel), encoding="utf-8").read()
        for call in ("zernio_lock.call(", "zernio_lock.create_post(", "zernio_lock.reject_post(",
                     "zernio_lock.upload_media(", "zernio_lock.update_post(",
                     "zernio_lock.delete_post("):
            assert call not in src, (rel, call)


# --------------------------------------------------------------------------- R1: one builder
def test_both_clients_build_posts_through_the_one_function(sent, monkeypatch):
    seen = []
    real = L._build_create_body
    monkeypatch.setattr(L, "_build_create_body", lambda body: seen.append(body) or real(body))

    from tools.zernio import publish_to_zernio
    with pytest.raises(L.ZernioLockRefused):
        publish_to_zernio(content="hi", platforms=["linkedin"], account_ids=["a1"],
                          scheduled_for=FUTURE, media_urls=["https://cdn.example.test/i.png"])

    from services.distribution import zernio_client as zc
    monkeypatch.setattr(zc, "_claim_dedupe_key", lambda k: True)
    monkeypatch.setattr(zc, "_release_dedupe_key", lambda k: None)
    with pytest.raises(zc.ZernioError):
        zc.ZernioClient(api_key="x").create_post(zc.Post(
            content="hi", targets=[zc.PlatformTarget("linkedin", "a1")], dedupe_key="k",
            scheduled_for=FUTURE))
    assert len(seen) == 2
    assert sent == []


# --------------------------------------------------------------------------- R2
def test_lock_functions_take_no_outcome_changing_argument():
    allowed = {
        "call": ["method", "path", "body", "params", "timeout"],
        "check": ["method", "path", "body", "params"],
        "create_post": ["body"],
        "reject_post": ["post_id", "comment"],
        "update_post": ["post_id", "body"],
        "_build_create_body": ["body"],
    }
    for name, params in allowed.items():
        assert list(inspect.signature(getattr(L, name)).parameters) == params, name


def test_lock_reads_no_env_var_but_the_api_key_and_record_module_reads_none():
    env_re = re.compile(r"(getenv|environ(?:\.get)?)\s*[\(\[]\s*['\"]([A-Z0-9_]+)")
    lock_src = open(os.path.join(REPO, LOCK_FILE), encoding="utf-8").read()
    assert {m[1] for m in env_re.findall(lock_src)} == {"ZERNIO_API_KEY"}
    rec_src = open(os.path.join(REPO, "services", "social_gate_record.py"), encoding="utf-8").read()
    assert env_re.findall(rec_src) == []
    for word in ("import yaml", "safe_load", "fetch_all", "execute_query", "_load_cfg",
                 "brand_cfg", "studio_social_brands"):
        assert word not in lock_src, word
        assert word not in rec_src, word


def test_requires_approval_is_set_after_merging_caller_fields(sent, with_record):
    L.create_post(_body())
    L.create_post(_body(requiresApproval=True))
    posts = [kw["json"] for m, url, kw in sent if url.endswith("/posts")]
    assert len(posts) == 2
    for body in posts:
        assert body["requiresApproval"] is True
        assert not any(re.sub(r"[^a-z]", "", k.lower()) == "publishnow" for k in body)


def test_no_packet_read_means_no_record_so_every_create_is_refused(sent):
    """Step 2: a record exists only for a packet paperclip read itself. With none
    read, every create is refused (was: step 1 has no records at all)."""
    with pytest.raises(L.ZernioLockRefused, match="no Iris gate record"):
        L.create_post(_body())
    assert sent == []


# --------------------------------------------------------------------------- R3
@pytest.mark.parametrize("over", [
    {"publishNow": True}, {"publishNow": False}, {"publish_now": True}, {"PublishNow": True},
    {"queuedFromProfile": "prof1"}, {"queued_from_profile": "prof1"},
    {"isDraft": False}, {"is_draft": False}, {"isDraft": True},
    {"requiresApproval": False}, {"requires_approval": False}, {"requires_approval": True},
    {"requiresApproval": "true"}, {"status": "scheduled"},
    {"scheduledFor": PAST}, {"scheduledFor": "next tuesday"}, {"scheduledFor": ""},
])
def test_create_refuses_dangerous_fields_and_past_times(sent, with_record, over):
    with pytest.raises(L.ZernioLockRefused):
        L.create_post(_body(**over))
    assert sent == []


@pytest.mark.parametrize("nested", [
    {"publishNow": True}, {"is_draft": False}, {"requiresApproval": False},
    {"status": "published"}, {"approved": True},
])
def test_create_refuses_dangerous_fields_at_any_depth(sent, with_record, nested):
    b = _body()
    b["platforms"][0]["platformSpecificData"].update(nested)
    with pytest.raises(L.ZernioLockRefused):
        L.create_post(b)
    assert sent == []


def test_publish_to_zernio_publish_now_is_refused_not_rewritten(sent, with_record):
    from tools.zernio import publish_to_zernio
    with pytest.raises(L.ZernioLockRefused, match="publishNow"):
        publish_to_zernio(content="hi", platforms=["linkedin"], account_ids=["a1"],
                          publish_now=True, media_urls=["https://cdn.example.test/i.png"])
    assert sent == []


# --------------------------------------------------------------------------- R5
@pytest.mark.parametrize("damage", [
    lambda r: r.update(iris_verdict="fail"),
    lambda r: r.update(iris_verdict="PASS"),
    lambda r: r.pop("image_sha256"),
    lambda r: r.update(image_sha256="not-a-hash"),
    lambda r: r.update(packet_fingerprint="b" * 64),
    lambda r: r.pop("post_id"),
])
def test_incomplete_record_is_refused(sent, monkeypatch, damage):
    def lookup(body, media):
        r = _complete_record_for(body, media)
        damage(r)
        return r
    monkeypatch.setattr(gr, "find_record_for_post", lookup)
    with pytest.raises(L.ZernioLockRefused, match="R5"):
        L.create_post(_body())
    assert sent == []


def test_record_for_other_words_does_not_cover_this_post(sent, monkeypatch):
    other = _complete_record_for(_body(content="Different words."))
    monkeypatch.setattr(gr, "find_record_for_post", lambda body, media: other)
    with pytest.raises(L.ZernioLockRefused, match="does not match"):
        L.create_post(_body())
    assert sent == []


def test_complete_record_creates_pending_approval_only(sent, with_record):
    L.create_post(_body())
    assert len(sent) == 1
    method, url, kw = sent[0]
    assert method == "POST" and url == L.API_BASE + "/posts"
    assert kw["json"]["requiresApproval"] is True


# --------------------------------------------------------------------------- test 3 + 12 (R4, K3)
@pytest.mark.parametrize("body", [
    {"decision": "approve"}, {"decision": "approved"}, {"decision": "APPROVE"},
    {"decision": "Approved"}, {"decision": " approve "}, {"decision": "aPpRoVe"},
    {"decision": "reject", "comment": "approved after all"},
    {"decision": "reject", "comment": "APPROVE"},
    {"decision": ["approve"]}, {"decision": {"value": "approve"}},
    {"decision": "reject", "approve": True}, {"action": "approve"}, {"approved": True},
    {"decision": "publish"}, {"decision": ""}, {}, None,
])
def test_review_refuses_approve_in_every_form(sent, body):
    with pytest.raises(L.ZernioLockRefused):
        L.call("POST", "/posts/abc123/review", body)
    assert sent == []


@pytest.mark.parametrize("method,path", [
    ("POST", "/posts/abc/approve"), ("POST", "/posts/abc/APPROVE"),
    ("POST", "/posts/abc/%61pprove"), ("POST", "/posts/abc/%2561pprove"),
    ("POST", "/posts/abc/approval"), ("POST", "/approve"), ("PUT", "/posts/abc/approve"),
    ("PATCH", "/posts/abc/approve"), ("POST", "/posts/abc/review/approve"),
    ("POST", "/v1/posts/abc/approve"), ("POST", "/posts/abc/Approved"),
])
def test_approve_endpoints_are_refused_in_every_spelling(sent, method, path):
    with pytest.raises(L.ZernioLockRefused):
        L.call(method, path, {"decision": "reject"})
    assert sent == []


@pytest.mark.parametrize("body", [
    {"status": "scheduled"}, {"status": "approved"}, {"status": "pending_approval"},
    {"scheduledFor": FUTURE}, {"content": "edited words"}, {"requires_approval": True},
    {"requiresApproval": False}, {"is_draft": False}, {"isDraft": False},
    {"publish_now": True}, {"publishNow": True}, {},
])
@pytest.mark.parametrize("method", ["PUT", "PATCH"])
def test_any_update_of_a_post_is_refused(sent, method, body):
    with pytest.raises(L.ZernioLockRefused):
        L.call(method, "/posts/abc123", body)
    with pytest.raises(L.ZernioLockRefused):
        L.update_post("abc123", body)
    assert sent == []


def test_reject_is_the_only_review_that_goes(sent):
    L.reject_post("abc123", "Contents changed")
    assert len(sent) == 1
    method, url, kw = sent[0]
    assert (method, url) == ("POST", L.API_BASE + "/posts/abc123/review")
    assert kw["json"] == {"decision": "reject", "comment": "Contents changed"}


# --------------------------------------------------------------------------- test 10 (R1, R3)
# Every non-GET Zernio call found on paperclip main (f91b158 / 3f213b8), plus the
# real reply routes and a few that are not used. None is on the allow-list.
NOT_ON_LIST = [
    ("POST", "/profiles", {"name": "x", "description": ""}),          # create_zernio_profile
    ("POST", "/connect/url", {"platform": "linkedin", "profileId": "p"}),  # get_zernio_connect_url
    ("DELETE", "/accounts/a1", None),                                  # disconnect_zernio_account
    ("PUT", "/posts/p1", {"content": "x"}),                            # update_zernio_post
    ("DELETE", "/posts/p1", None),                                     # delete_zernio_post
    ("POST", "/inbox/comments/c1/reply", {"accountId": "a", "message": "hi"}),   # reply_to_comment
    ("POST", "/inbox/mentions/m1/reply", {"accountId": "a", "message": "hi"}),   # reply_to_mention
    ("POST", "/inbox/conversations/c1/messages", {"message": "hi", "accountId": "a"}),  # concierge DM
    ("POST", "/inbox/comments/p1", {"message": "hi", "accountId": "a"}),         # real reply route
    ("POST", "/webhooks/settings", {"url": "https://x", "events": []}),          # configure_webhook
    ("POST", "/posts/p1/retry", None), ("POST", "/posts/p1/unpublish", None),
    ("POST", "/posts/p1/publish", None), ("POST", "/api-keys", {"name": "k"}),
    ("PATCH", "/posts/p1", {"content": "x"}), ("POST", "/posts/", None),
    ("POST", "/media/upload", {"filename": "x"}), ("OPTIONS", "/posts", None),
    ("TRACE", "/posts", None), ("HEAD", "/posts", None),
]


@pytest.mark.parametrize("method,path,body", NOT_ON_LIST)
def test_every_write_not_on_the_allow_list_is_refused(sent, with_record, method, path, body):
    with pytest.raises(L.ZernioLockRefused):
        L.call(method, path, body)
    assert sent == []


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/posts", None),
    ("POST", "/media/presign", {"filename": "a.png", "contentType": "image/png", "acl": "public"}),
    ("POST", "/media/presign", {"filename": "a.png"}),
    ("POST", "/posts/p1/review", {"decision": "reject", "note": "x"}),
])
def test_unknown_or_missing_field_on_an_allowed_call_is_refused(sent, with_record, method, path, body):
    with pytest.raises(L.ZernioLockRefused):
        L.call(method, path, body)
    assert sent == []


@pytest.mark.parametrize("over", [
    {"foo": 1}, {"title": "x"}, {"tags": ["a"]}, {"metadata": {}}, {"crosspostingEnabled": False},
    {"platforms": [{"platform": "linkedin", "accountId": "a", "scheduledFor": PAST}]},
    {"platforms": [{"platform": "linkedin", "accountId": "a", "customContent": "x"}]},
    {"platforms": [{"platform": "linkedin", "accountId": "a",
                    "platformSpecificData": {"firstComment": "c", "extra": 1}}]},
    {"mediaItems": [{"url": "https://cdn.example.test/i.png", "type": "image", "alt": "x"}]},
    {"mediaItems": [{"url": "http://cdn.example.test/i.png", "type": "image"}]},
])
def test_unknown_create_fields_are_refused(sent, with_record, over):
    with pytest.raises(L.ZernioLockRefused):
        L.create_post(_body(**over))
    assert sent == []


@pytest.mark.parametrize("path", ["https://evil.example/posts", "//evil.example/x",
                                  "/inbox/../posts", "/posts\\x", "/x@evil", "/x y",
                                  "posts", 42, None])
def test_paths_that_could_leave_the_api_are_refused(sent, path):
    with pytest.raises(L.ZernioLockRefused):
        L.call("GET", path)
    assert sent == []


def test_get_is_allowed_and_carries_no_body(sent):
    L.get("/accounts")
    L.list_posts(profile_id="p1", limit=5)
    assert [(m, u) for m, u, _ in sent] == [("GET", L.API_BASE + "/accounts"),
                                            ("GET", L.API_BASE + "/profiles/p1/posts")]
    assert all("json" not in kw for _, _, kw in sent)
    with pytest.raises(L.ZernioLockRefused):
        L.call("GET", "/accounts", {"publishNow": True})


def test_media_upload_is_presign_then_put_to_that_url_only(sent):
    url = L.upload_media(b"\x89PNG", "a.png", "image/png")
    assert url == "https://cdn.example.test/x.png"
    assert [(m, u) for m, u, _ in sent] == [
        ("POST", L.API_BASE + "/media/presign"),
        ("PUT", "https://upload.example.test/put/x")]
    assert sent[0][2]["json"] == {"filename": "a.png", "contentType": "image/png"}


# --------------------------------------------------------------------------- Security P1, P3, P4
@pytest.mark.parametrize("params", [{"publishNow": "true"}, {"status": "draft"}, {"x": "1"}])
def test_query_params_never_ride_on_a_write(sent, with_record, params):
    """P1: a write is decided on method, path and body alone, so no write may
    carry query params, not even on an allow-listed route with a good body."""
    with pytest.raises(L.ZernioLockRefused):
        L.call("POST", "/posts", _body(), params=params)
    with pytest.raises(L.ZernioLockRefused):
        L.call("POST", "/posts/abc123/review", {"decision": "reject"}, params=params)
    with pytest.raises(L.ZernioLockRefused):
        L.call("POST", "/media/presign", {"filename": "a.png", "contentType": "image/png"},
               params=params)
    for method in ("PUT", "PATCH", "DELETE"):
        with pytest.raises(L.ZernioLockRefused):
            L.call(method, "/posts/abc123", None, params=params)
    with pytest.raises(L.ZernioLockRefused):
        L.check("POST", "/posts", _body(), params)
    assert sent == []


def test_get_params_are_flat_text_or_numbers(sent):
    L.call("GET", "/posts", params={"limit": 5, "status": "scheduled"})
    assert sent[0][2]["params"] == {"limit": 5, "status": "scheduled"}
    for bad in ({"a": {"b": 1}}, {"a": [1]}, {"a": True}, {1: "x"}, ["limit", 5], "limit=5"):
        with pytest.raises(L.ZernioLockRefused):
            L.call("GET", "/posts", params=bad)
    assert len(sent) == 1


def test_call_to_action_with_text_leaves_goes(sent, with_record):
    body = _body()
    body["platforms"][0]["platformSpecificData"] = {
        "callToAction": {"type": "LEARN_MORE", "url": "https://example.test/x"}}
    L.create_post(body)
    assert len(sent) == 1 and sent[0][2]["json"]["requiresApproval"] is True


@pytest.mark.parametrize("leaf", ["type", "url"])
@pytest.mark.parametrize("value", [{"x": "y"}, ["LEARN_MORE"], 7, None, True])
def test_call_to_action_leaves_must_be_text(sent, with_record, leaf, value):
    """P3: every allowed leaf is text. A nested object under callToAction.type or
    .url is refused, not passed along."""
    cta = {"type": "LEARN_MORE", "url": "https://example.test/x"}
    cta[leaf] = value
    body = _body()
    body["platforms"][0]["platformSpecificData"] = {"callToAction": cta}
    with pytest.raises(L.ZernioLockRefused):
        L.create_post(body)
    assert sent == []


@pytest.mark.parametrize("path", [
    "/posts/abc/approve", "/posts/abc/APPROVE", "/posts/abc/Approval",
    "/posts/abc/%61pprove", "/posts/abc/%2561pprove", "/posts/abc/%41PPROVE",
    "/approvals", "/posts/pending-approval", "/posts?status=approved",
    "/posts?status=%61pproved", "/v1/posts/abc/approve",
])
def test_approve_is_refused_on_get_too(sent, path):
    """P4: "approv" in a GET path is refused in any case or encoding, the same as
    on a write. A step 2 reader filters for pending posts some other way."""
    with pytest.raises(L.ZernioLockRefused):
        L.call("GET", path)
    with pytest.raises(L.ZernioLockRefused):
        L.check("GET", path)
    assert sent == []


def test_refusals_never_need_or_use_the_key(monkeypatch):
    calls = []
    monkeypatch.setattr(L, "_send", lambda *a, **k: calls.append(a))
    monkeypatch.delenv("ZERNIO_API_KEY", raising=False)
    with pytest.raises(L.ZernioLockRefused):
        L.call("POST", "/posts/p1/review", {"decision": "approve"})
    assert calls == []
