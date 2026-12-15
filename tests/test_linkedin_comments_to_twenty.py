"""LinkedIn comments into Twenty: filtering, dedup, backfill, person matching, read-only Zernio."""
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

from services import linkedin_comments_to_twenty as lc

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)
SINGLE = {"tasks": "task", "people": "person", "notes": "note",
          "taskTargets": "taskTarget", "noteTargets": "noteTarget"}


class FakeTwenty:
    def __init__(self):
        self.t = {k: {} for k in SINGLE}
        self.calls = []

    def add(self, obj, **rec):
        rec.setdefault("id", str(uuid.uuid4()))
        self.t[obj][rec["id"]] = rec
        return rec

    def _match(self, rec, expr):
        m = re.match(r"([\w.]+)\[(\w+)\]:(.*)", expr)
        field, op, val = m.groups()
        cur = rec
        for part in field.split("."):
            cur = (cur or {}).get(part) if isinstance(cur, dict) else None
        if op == "eq":
            return cur is not None and str(cur) == val
        if op == "ilike":
            needle = val.strip('"').strip("%").lower()
            return cur is not None and needle in str(cur).lower()
        raise AssertionError(expr)

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        m = re.match(r"/rest/(\w+)(?:\?(.*))?", path)
        obj, qs = m.groups()
        if method == "GET":
            rows = list(self.t[obj].values())
            filt = re.search(r"filter=([^&]*)", qs or "")
            if filt:
                rows = [r for r in rows if self._match(r, unquote(filt.group(1)))]
            return {"data": {obj: [dict(r) for r in rows]},
                    "pageInfo": {"hasNextPage": False, "endCursor": None}}
        if method == "POST":
            single = SINGLE[obj]
            rec = self.add(obj, **body)
            return {"data": {"create" + single[0].upper() + single[1:]: dict(rec)}}
        raise AssertionError(method)


def comment(cid, name="Dana Lee", slug="dana-lee-123", when="2026-12-10T15:00:00Z",
            owner=False, org=False, replies=None, message="Interesting, how does approval work?"):
    return {"id": cid, "message": message, "createdTime": when, "replies": replies or [],
            "from": {"id": "urn:li:organization:1" if org else "urn:li:person:" + slug,
                     "name": name, "isOwner": owner, "headline": "GM at Lakeside Ford",
                     "profileUrl": f"https://www.linkedin.com/in/{slug}"}}


POST = {"id": "urn:li:share:1", "accountId": lc.AVI_LINKEDIN_PAGE, "commentCount": 3,
        "content": "AI agents are already talking to your customers.\n\nMore.",
        "permalink": "https://www.linkedin.com/feed/update/urn:li:share:1"}


class FakeZernio:
    def __init__(self, comments, posts=None):
        self.comments = comments
        self.posts = posts if posts is not None else [POST]
        self.calls = []

    def __call__(self, path, params):
        self.calls.append(path)
        if path == "/inbox/comments":
            return {"data": self.posts}
        return {"comments": self.comments}


@pytest.fixture
def tw():
    return FakeTwenty()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("LINKEDIN_COMMENTS_TO_TWENTY", raising=False)
    monkeypatch.delenv("LINKEDIN_COMMENTS_ACCOUNT_IDS", raising=False)


def test_new_comment_creates_person_task_and_note(tw):
    z = FakeZernio([comment("c1")])
    out = lc.run(api=tw, zget=z, now=NOW)
    assert out["new"] == 1 and out["recorded"][0]["queued"] is True
    (p,) = tw.t["people"].values()
    assert p["name"] == {"firstName": "Dana", "lastName": "Lee"}
    assert p["linkedinLink"]["primaryLinkUrl"].endswith("/in/dana-lee-123")
    assert p["jobTitle"] == "GM at Lakeside Ford"
    (t,) = tw.t["tasks"].values()
    assert t["status"] == "TODO" and t["signalSource"] == "LINKEDIN_COMMENT"
    assert t["externalRef"] == "c1" and t["assigneeId"] == lc.MICHAEL_MEMBER_ID
    assert "how does approval work" in t["bodyV2"]["markdown"]
    assert "urn:li:share:1" in t["bodyV2"]["markdown"]
    (tt,) = tw.t["taskTargets"].values()
    assert tt == {"id": tt["id"], "taskId": t["id"], "targetPersonId": p["id"]}
    (n,) = tw.t["notes"].values()
    (nt,) = tw.t["noteTargets"].values()
    assert nt["noteId"] == n["id"] and nt["targetPersonId"] == p["id"]


def test_second_run_records_nothing(tw):
    z = FakeZernio([comment("c1")])
    lc.run(api=tw, zget=z, now=NOW)
    out = lc.run(api=tw, zget=z, now=NOW)
    assert out["new"] == 0 and len(tw.t["tasks"]) == 1 and len(tw.t["notes"]) == 1


def test_skips_page_owner_org_and_michael(tw):
    z = FakeZernio([comment("c1", owner=True), comment("c2", org=True),
                    comment("c3", name="Michael Rodriguez", slug="michaelrodriguez1")])
    out = lc.run(api=tw, zget=z, now=NOW)
    assert out["comments"] == 0 and not tw.t["tasks"] and not tw.t["people"]


def test_replies_are_read_too(tw):
    z = FakeZernio([comment("c1", owner=True, replies=[comment("c1r", name="Sam Ortiz", slug="sam-o")])])
    out = lc.run(api=tw, zget=z, now=NOW)
    assert [r["comment"] for r in out["recorded"]] == ["c1r"]


def test_old_comment_is_backfilled_as_done_history(tw):
    z = FakeZernio([comment("old", when="2026-07-23T12:00:00Z")])
    lc.run(api=tw, zget=z, now=NOW)
    (t,) = tw.t["tasks"].values()
    assert t["status"] == "DONE" and t["dueAt"].startswith("2026-07-23")


def test_existing_person_matched_by_linkedin_url(tw):
    p = tw.add("people", name={"firstName": "Dana", "lastName": "Lee"},
               linkedinLink={"primaryLinkUrl": "https://www.linkedin.com/in/dana-lee-123/"})
    lc.run(api=tw, zget=FakeZernio([comment("c1")]), now=NOW)
    assert len(tw.t["people"]) == 1
    (tt,) = tw.t["taskTargets"].values()
    assert tt["targetPersonId"] == p["id"]


def test_posts_without_comments_are_not_fetched(tw):
    z = FakeZernio([], posts=[{**POST, "commentCount": 0}])
    out = lc.run(api=tw, zget=z, now=NOW)
    assert z.calls == ["/inbox/comments"] and out["comments"] == 0
    assert tw.calls == []  # nothing new: Twenty not even read


def test_zernio_is_only_read():
    # Approval gate step 1: the module reads Zernio only through the lock's GET.
    # It holds no HTTP client of its own and no other lock call.
    src = open(lc.__file__).read()
    assert "zernio_lock.get(" in src
    assert "requests" not in src
    for call in ("zernio_lock.call(", "zernio_lock.create_post(", "zernio_lock.upload_media(",
                 "zernio_lock.reject_post(", "zernio_lock.update_post(", "zernio_lock.delete_post("):
        assert call not in src


def test_kill_switch(tw, monkeypatch):
    monkeypatch.setenv("LINKEDIN_COMMENTS_TO_TWENTY", "off")
    assert lc.run(api=tw, zget=FakeZernio([comment("c1")]), now=NOW) == {"status": "disabled"}
    assert not tw.calls


def test_one_bad_comment_does_not_stop_the_rest(tw):
    calls = {"n": 0}
    real = tw.__call__

    def flaky(method, path, body=None):
        if method == "POST" and path == "/rest/tasks" and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("boom")
        return real(method, path, body)

    out = lc.run(api=flaky, zget=FakeZernio([comment("a", when="2026-12-10T10:00:00Z"),
                                              comment("b", slug="x", when="2026-12-10T11:00:00Z")]), now=NOW)
    assert "error" in out["recorded"][0] and out["recorded"][1]["comment"] == "b"
