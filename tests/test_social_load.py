"""tests/test_social_load.py — unit tests for the one social loader (file 121 Phase 1)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock


class TestUtm(unittest.TestCase):
    def test_add_utm_basic(self):
        from tools.social_load import add_utm
        out = add_utm("https://theaiphoneguy.com/blog/missed-call",
                      platform="facebook", brand="aipg",
                      content_id="missed-call", entry_point="blog_engine", slot="1")
        self.assertIn("utm_source=facebook", out)
        self.assertIn("utm_medium=social", out)
        self.assertIn("utm_campaign=aipg_missed-call", out)
        self.assertIn("utm_content=blog_engine-1", out)
        self.assertTrue(out.startswith("https://theaiphoneguy.com/blog/missed-call?"))

    def test_add_utm_preserves_existing_query(self):
        from tools.social_load import add_utm
        out = add_utm("https://x.co/p?ref=abc", "twitter", "avi", "c1", "adhoc", "0")
        self.assertIn("ref=abc", out)
        self.assertIn("utm_source=twitter", out)

    def test_tag_links_rewrites_all_urls_in_text(self):
        from tools.social_load import tag_links
        text = "Read https://a.com/x and https://b.com/y today"
        out = tag_links(text, "linkedin", "wd", "post9", "studio", "2")
        self.assertEqual(out.count("utm_source=linkedin"), 2)

    def test_tag_links_leaves_plain_text_alone(self):
        from tools.social_load import tag_links
        text = "Call (817) 670-9689 today. worshipdigital.co"
        self.assertEqual(tag_links(text, "facebook", "wd", "c", "studio", "0"), text)


class TestRegistry(unittest.TestCase):
    def test_append_registry_writes_jsonl(self):
        from tools.social_load import append_registry
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "reg.jsonl")
            os.environ["SOCIAL_REGISTRY_PATH"] = path
            try:
                append_registry({"brand": "avi", "platform": "twitter", "post_id": "p1"})
                append_registry({"brand": "avi", "platform": "linkedin", "post_id": "p2"})
                rows = [json.loads(l) for l in open(path)]
            finally:
                del os.environ["SOCIAL_REGISTRY_PATH"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["post_id"], "p1")
        self.assertIn("ts", rows[0])

    def test_durable_commit_off_by_default_makes_no_network_call(self):
        """SOCIAL_REGISTRY_COMMIT unset/0 => the row is written locally only, and
        the repo commit path is never touched (local runs + tests stay offline)."""
        from tools import social_load

        def boom(*a, **k):
            raise AssertionError("update_state must not be called when commit is off")

        with tempfile.TemporaryDirectory() as d:
            env = {"SOCIAL_REGISTRY_PATH": os.path.join(d, "r.jsonl"),
                   "SOCIAL_REGISTRY_COMMIT": "0"}
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch("services.avo_state_commit.update_state", boom):
                social_load.append_registry(
                    {"brand": "avi", "platform": "x", "post_id": "p1"})
            rows = [json.loads(l) for l in open(env["SOCIAL_REGISTRY_PATH"])]
        self.assertEqual(len(rows), 1)  # still durable locally

    def test_durable_commit_on_appends_to_repo_and_is_idempotent(self):
        """SOCIAL_REGISTRY_COMMIT=1 => the row is also appended to the COMMITTED
        avo-telemetry social_registry.jsonl the CMO brief reads. A second append of
        the same post_id is an idempotent no-op in the repo (409-retry safe)."""
        from tools import social_load
        repo = {"content": ""}
        captured = {}

        def fake_update_state(path, transform, message, token, **kw):
            captured["path"], captured["message"], captured["token"] = path, message, token
            new = transform(repo["content"])
            if new is None:
                captured["skipped"] = True
                return {"committed": False, "skipped": True}
            repo["content"] = new
            return {"committed": True}

        with tempfile.TemporaryDirectory() as d:
            env = {"SOCIAL_REGISTRY_PATH": os.path.join(d, "r.jsonl"),
                   "SOCIAL_REGISTRY_COMMIT": "1", "GITHUB_TOKEN_TELEMETRY": "tok-test"}
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch("services.avo_state_commit.update_state", fake_update_state):
                social_load.append_registry(
                    {"brand": "aipg", "platform": "linkedin", "post_id": "z9"})
                social_load.append_registry(
                    {"brand": "aipg", "platform": "linkedin", "post_id": "z9"})

        self.assertEqual(captured["path"], "social_registry.jsonl")
        self.assertIn("aipg", captured["message"])
        self.assertIn("z9", captured["message"])
        self.assertEqual(captured["token"], "tok-test")
        self.assertTrue(captured.get("skipped"))  # 2nd identical post_id de-duped
        repo_rows = [json.loads(l) for l in repo["content"].splitlines() if l.strip()]
        self.assertEqual(sum(1 for r in repo_rows if r.get("post_id") == "z9"), 1)


class TestRouting(unittest.TestCase):
    def test_own_brand_routes_zernio(self):
        from tools.social_load import route_for_brand
        self.assertEqual(route_for_brand("avi"), "zernio")
        self.assertEqual(route_for_brand("Automotive Intelligence"), "zernio")

    def test_pp_has_no_rail_after_buffer_removal(self):
        # Approval gate step 1, R7: the Buffer rail is gone; P&P is held, never posted.
        from tools.social_load import route_for_brand, NoRailError
        for name in ("paperandpurpose", "Paper & Purpose"):
            with self.assertRaises(NoRailError):
                route_for_brand(name)

    def test_wd_blocked_until_rename(self):
        from tools.social_load import route_for_brand, WdBlockedError
        with self.assertRaises(WdBlockedError):
            route_for_brand("wd", cfg={"wd_rename_done": False})
        self.assertEqual(route_for_brand("wd", cfg={"wd_rename_done": True}), "zernio")

    def test_bookd_routes_zernio(self):
        # Book'd is now directly connected under our Zernio key (profile "Bookd",
        # id 6a668d6c6551027c8175f883): it rides the zernio rail like every other
        # brand and must NOT raise NoRailError. Both spellings canonicalize to bookd.
        from tools.social_load import route_for_brand
        self.assertEqual(route_for_brand("book'd"), "zernio")
        self.assertEqual(route_for_brand("bookd"), "zernio")
        self.assertEqual(route_for_brand("Book'd"), "zernio")


class TestQueueGuard(unittest.TestCase):
    def test_conflict_same_platform_same_local_day(self):
        from tools.social_load import find_conflicts
        existing = [{
            "_id": "z1", "status": "scheduled",
            "scheduledFor": "2026-07-14T11:30:00.000Z",   # 06:30 CDT
            "platforms": [{"platform": "facebook", "accountId": {"_id": "acct9"}}],
        }]
        hits = find_conflicts(existing, "facebook", "2026-07-14", account_id="acct9")
        self.assertEqual([h["_id"] for h in hits], ["z1"])

    def test_no_conflict_different_day_after_tz_conversion(self):
        from tools.social_load import find_conflicts
        existing = [{
            "_id": "z2", "status": "scheduled",
            "scheduledFor": "2026-07-15T00:00:00.000Z",   # 19:00 CDT on the 14th
            "platforms": [{"platform": "instagram", "accountId": "acct9"}],
        }]
        self.assertEqual(find_conflicts(existing, "instagram", "2026-07-15", "acct9"), [])
        self.assertEqual(len(find_conflicts(existing, "instagram", "2026-07-14", "acct9")), 1)

    def test_non_scheduled_rows_ignored(self):
        from tools.social_load import find_conflicts
        existing = [{"_id": "z3", "status": "failed",
                     "scheduledFor": "2026-07-14T12:00:00.000Z",
                     "platforms": [{"platform": "facebook", "accountId": "a"}]}]
        self.assertEqual(find_conflicts(existing, "facebook", "2026-07-14", "a"), [])


def _fake_rails(existing_zernio=None, existing_buffer=None, fetch=None, upload=None):
    calls = {"publish": [], "draft": [], "fetch": [], "upload": []}

    def zernio_list():
        return existing_zernio or []

    def zernio_publish(content, platforms, account_ids, scheduled_for, media_urls, timezone,
                       platform_specific_data=None):
        calls["publish"].append(dict(content=content, platforms=platforms,
                                     account_ids=account_ids, scheduled_for=scheduled_for,
                                     media_urls=media_urls, timezone=timezone,
                                     platform_specific_data=platform_specific_data))
        return {"_id": f"zp{len(calls['publish'])}", "status": "scheduled"}

    def buffer_list(channel_id):
        return existing_buffer or []

    def buffer_draft(business_key, text, media_urls_csv):
        calls["draft"].append(dict(business_key=business_key, text=text, media=media_urls_csv))
        return json.dumps([{"channel_id": "c1", "post": {"id": "bp1", "status": "draft"}}])

    def media_fetch(url):
        calls["fetch"].append(url)
        if fetch is not None:
            return fetch(url)                     # test-supplied (e.g. raise on 404)
        return (b"\x89PNG\r\n\x1a\n", "image/png")

    def media_upload(file_bytes, filename, mime_type):
        calls["upload"].append(dict(filename=filename, mime_type=mime_type,
                                    nbytes=len(file_bytes)))
        if upload is not None:
            return upload(file_bytes, filename, mime_type)
        return f"https://media.zernio.com/{filename}"

    return {"zernio_list": zernio_list, "zernio_publish": zernio_publish,
            "buffer_list": buffer_list, "buffer_draft": buffer_draft,
            "media_fetch": media_fetch, "media_upload": media_upload}, calls


class TestLoadJobs(unittest.TestCase):
    def setUp(self):
        # EVERY test in this class writes registry rows through load_jobs; without
        # this blanket override a commit-path test leaks fake rows into the REAL
        # registry (it happened: 3x zp1 rows, purged 2026-07-13).
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("SOCIAL_REGISTRY_PATH")
        os.environ["SOCIAL_REGISTRY_PATH"] = os.path.join(self._tmp.name, "r.jsonl")

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("SOCIAL_REGISTRY_PATH", None)
        else:
            os.environ["SOCIAL_REGISTRY_PATH"] = self._prev
        self._tmp.cleanup()

    def _job(self, **kw):
        from tools.social_load import PostJob
        base = dict(brand="avi", platform="twitter", content="Read https://a.io/p now",
                    scheduled_for="2026-07-16T07:00:00", content_id="c9",
                    entry_point="adhoc", account_id="acct1")
        base.update(kw)
        return PostJob(**base)

    def test_dry_run_calls_no_rail(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        res = load_jobs([self._job()], commit=False, rails=rails)
        self.assertEqual(res[0]["action"], "dry-run")
        self.assertEqual(calls["publish"], [])

    def test_commit_schedules_tags_utm_and_registers(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        with tempfile.TemporaryDirectory() as d:
            os.environ["SOCIAL_REGISTRY_PATH"] = os.path.join(d, "r.jsonl")
            try:
                res = load_jobs([self._job()], commit=True, rails=rails)
                rows = [json.loads(l) for l in open(os.environ["SOCIAL_REGISTRY_PATH"])]
            finally:
                del os.environ["SOCIAL_REGISTRY_PATH"]
        self.assertEqual(res[0]["action"], "scheduled")
        self.assertIn("utm_source=twitter", calls["publish"][0]["content"])
        self.assertEqual(rows[0]["post_id"], "zp1")
        self.assertEqual(rows[0]["utm_campaign"], "avi_c9")

    def test_conflict_blocks_without_allow_stack(self):
        from tools.social_load import load_jobs
        existing = [{"_id": "old", "status": "scheduled",
                     "scheduledFor": "2026-07-16T12:00:00.000Z",
                     "platforms": [{"platform": "twitter", "accountId": "acct1"}]}]
        rails, calls = _fake_rails(existing_zernio=existing)
        res = load_jobs([self._job()], commit=True, rails=rails)
        self.assertEqual(res[0]["action"], "conflict")
        self.assertEqual(calls["publish"], [])
        res2 = load_jobs([self._job()], commit=True, allow_stack=True, rails=rails)
        self.assertEqual(res2[0]["action"], "scheduled")

    def test_wd_blocked(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        res = load_jobs([self._job(brand="wd")], commit=True, rails=rails,
                        cfg={"wd_rename_done": False})
        self.assertEqual(res[0]["action"], "blocked")
        self.assertEqual(calls["publish"], [])

    def test_wd_flows_after_rename(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        res = load_jobs([self._job(brand="wd", platform="facebook", account_id="cd1")],
                        commit=False, rails=rails, cfg={"wd_rename_done": True})
        self.assertEqual(res[0]["action"], "dry-run")

    def test_pp_is_blocked_not_drafted(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        with tempfile.TemporaryDirectory() as d:
            os.environ["SOCIAL_REGISTRY_PATH"] = os.path.join(d, "r.jsonl")
            try:
                res = load_jobs([self._job(brand="paperandpurpose", platform="instagram",
                                           business_key="paperandpurpose", account_id=None)],
                                commit=True, rails=rails)
            finally:
                del os.environ["SOCIAL_REGISTRY_PATH"]
        # Approval gate step 1, R7: no Buffer rail, so nothing is drafted or posted.
        self.assertEqual(res[0]["action"], "blocked")
        self.assertEqual(calls["draft"], [])
        self.assertEqual(calls["publish"], [])

    def test_bookd_reaches_schedule_path_not_blocked(self):
        # With the rail open, a Book'd job now flows to the zernio schedule path.
        # In dry-run it reports "dry-run" (NOT "blocked") and publishes nothing —
        # the rail is open but posting still requires commit=True + a gated batch.
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        res = load_jobs([self._job(brand="book'd", platform="facebook", account_id="bk1")],
                        commit=False, rails=rails)
        self.assertEqual(res[0]["action"], "dry-run")
        self.assertEqual(calls["publish"], [])
        # and both spellings behave identically
        res2 = load_jobs([self._job(brand="bookd", platform="facebook", account_id="bk1")],
                         commit=False, rails=rails)
        self.assertEqual(res2[0]["action"], "dry-run")

    def test_gbp_call_to_action_passes_through_with_utm(self):
        # GBP body text is not tappable; the callToAction button is the post's
        # only link surface, so it must reach Zernio AND carry the same UTM
        # params a content link would (the registry utm_campaign join needs it).
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        psd = {"callToAction": {"type": "LEARN_MORE",
                                "url": "https://theaiphoneguy.com/blog/x"}}
        job = self._job(brand="aipg", platform="googlebusiness", account_id="gb1",
                        content="No links in body.", platform_specific_data=psd)
        res = load_jobs([job], commit=True, rails=rails)
        self.assertEqual(res[0]["action"], "scheduled")
        sent = calls["publish"][0]["platform_specific_data"]
        self.assertEqual(sent["callToAction"]["type"], "LEARN_MORE")
        self.assertIn("utm_source=googlebusiness", sent["callToAction"]["url"])
        self.assertIn("utm_campaign=aipg_c9", sent["callToAction"]["url"])
        # the job's own dict must not be mutated by the tagging
        self.assertEqual(psd["callToAction"]["url"], "https://theaiphoneguy.com/blog/x")


class TestMediaRehost(unittest.TestCase):
    """Blog-engine bug (3 WD posts failed): external media URLs were handed to
    Zernio un-rehosted, so a source URL that 404s by publish time (days later)
    failed the post SILENTLY. The loader must re-host external media onto
    media.zernio.com AT SCHEDULE TIME, and fail LOUD when a source is unreachable
    instead of scheduling a job with dead media."""

    def setUp(self):
        # Same registry isolation as TestLoadJobs: the commit path writes a row.
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("SOCIAL_REGISTRY_PATH")
        os.environ["SOCIAL_REGISTRY_PATH"] = os.path.join(self._tmp.name, "r.jsonl")

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("SOCIAL_REGISTRY_PATH", None)
        else:
            os.environ["SOCIAL_REGISTRY_PATH"] = self._prev
        self._tmp.cleanup()

    def _job(self, **kw):
        from tools.social_load import PostJob
        base = dict(brand="avi", platform="twitter", content="New post https://a.io/p",
                    scheduled_for="2026-07-16T07:00:00", content_id="hero9",
                    entry_point="blog_engine", account_id="acct1")
        base.update(kw)
        return PostJob(**base)

    def test_external_media_is_rehosted_before_scheduling(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        src = "https://worshipdigital.co/blog/agency-pricing-hero.png"
        res = load_jobs([self._job(media_urls=[src])], commit=True, rails=rails)
        self.assertEqual(res[0]["action"], "scheduled")
        # source was downloaded exactly once and re-uploaded to the CDN
        self.assertEqual(calls["fetch"], [src])
        self.assertEqual(len(calls["upload"]), 1)
        # Zernio received the persistent CDN url, NOT the fragile external one
        scheduled_media = calls["publish"][0]["media_urls"]
        self.assertEqual(len(scheduled_media), 1)
        self.assertTrue(scheduled_media[0].startswith("https://media.zernio.com/"))
        self.assertNotIn("worshipdigital.co", scheduled_media[0])
        # registry logs what was ACTUALLY scheduled (the persistent url)
        rows = [json.loads(l) for l in open(os.environ["SOCIAL_REGISTRY_PATH"])]
        self.assertEqual(rows[0]["media_url"], scheduled_media[0])

    def test_media_already_on_zernio_cdn_passes_through_untouched(self):
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        cdn = "https://media.zernio.com/abc123.png"
        res = load_jobs([self._job(media_urls=[cdn])], commit=True, rails=rails)
        self.assertEqual(res[0]["action"], "scheduled")
        self.assertEqual(calls["fetch"], [])     # not re-downloaded
        self.assertEqual(calls["upload"], [])    # not re-uploaded
        self.assertEqual(calls["publish"][0]["media_urls"], [cdn])

    def test_unreachable_media_is_skipped_and_flagged_others_still_schedule(self):
        # SKIP-AND-FLAG (not fail-whole-batch): a job whose media 404s is skipped
        # and reported, but every OTHER reachable job in the batch still schedules.
        # No MediaUnreachableError propagates out of load_jobs.
        from tools.social_load import load_jobs
        bad = "https://worshipdigital.co/blog/agency-pricing-hero.png"
        good = "https://worshipdigital.co/blog/reachable-hero.png"

        def selective(url):
            if url == bad:
                raise RuntimeError("HTTP 404")
            return (b"\x89PNG\r\n\x1a\n", "image/png")

        rails, calls = _fake_rails(fetch=selective)
        jobs = [self._job(content_id="hero9", media_urls=[bad]),
                self._job(content_id="ok10", platform="linkedin", media_urls=[good])]
        # does NOT raise — the batch is not aborted
        res = load_jobs(jobs, commit=True, rails=rails)

        # the bad job is skipped (not scheduled) and reported with url + content_id + reason
        self.assertEqual(res[0]["action"], "skipped")
        detail = res[0]["detail"]
        self.assertEqual(detail["content_id"], "hero9")
        self.assertEqual(detail["url"], bad)
        self.assertIn("reason", detail)
        self.assertIn(bad, detail.get("message", ""))    # loud message names the URL
        self.assertIn("hero9", detail.get("message", ""))  # ...and the content_id

        # the OTHER reachable job still schedules normally, onto the CDN
        self.assertEqual(res[1]["action"], "scheduled")
        self.assertEqual(len(calls["publish"]), 1)       # only the reachable job scheduled
        self.assertTrue(calls["publish"][0]["media_urls"][0].startswith(
            "https://media.zernio.com/"))

        # the skip is recorded in the registry too, consistent with logged jobs
        rows = [json.loads(l) for l in open(os.environ["SOCIAL_REGISTRY_PATH"])]
        skip_rows = [r for r in rows if r.get("action") == "skipped"]
        self.assertEqual(len(skip_rows), 1)
        self.assertEqual(skip_rows[0]["content_id"], "hero9")
        self.assertEqual(skip_rows[0]["media_url"], bad)

    def test_dry_run_does_not_touch_media(self):
        # Preview must not upload bytes or hit the network; re-host is commit-only.
        from tools.social_load import load_jobs
        rails, calls = _fake_rails()
        res = load_jobs([self._job(media_urls=["https://ex.com/x.png"])],
                        commit=False, rails=rails)
        self.assertEqual(res[0]["action"], "dry-run")
        self.assertEqual(calls["fetch"], [])
        self.assertEqual(calls["upload"], [])


class TestCli(unittest.TestCase):
    def test_cli_dry_run(self):
        import subprocess, sys
        import tempfile as tf
        jobs = [{"brand": "avi", "platform": "twitter", "content": "hi https://a.io",
                 "scheduled_for": "2026-07-16T07:00:00", "content_id": "c",
                 "entry_point": "adhoc", "account_id": "a1"}]
        with tf.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(jobs, f); path = f.name
        env = {**os.environ, "SOCIAL_LOAD_FAKE_RAILS": "1"}
        out = subprocess.run([sys.executable, "tools/social_load.py", path],
                             capture_output=True, text=True, env=env,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        os.unlink(path)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("dry-run", out.stdout)


class TestScoreboard(unittest.TestCase):
    def test_registry_window_and_dedupe(self):
        from tools.social_scoreboard import load_registry
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.jsonl")
            os.environ["SOCIAL_REGISTRY_PATH"] = path
            try:
                with open(path, "w") as f:
                    f.write(json.dumps({"post_id": "a", "scheduled_for": "2026-07-14T07:00:00"}) + "\n")
                    f.write(json.dumps({"post_id": "a", "scheduled_for": "2026-07-17T07:00:00"}) + "\n")  # re-time
                    f.write(json.dumps({"post_id": "b", "scheduled_for": "2026-07-01T07:00:00"}) + "\n")  # out of window
                rows = load_registry("2026-07-10", "2026-07-20")
            finally:
                del os.environ["SOCIAL_REGISTRY_PATH"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scheduled_for"], "2026-07-17T07:00:00")

    def test_table_renders_without_rail_calls_for_buffer(self):
        from tools.social_scoreboard import build_table
        calls = []
        rows = [{"post_id": "bp1", "rail": "buffer", "brand": "paperandpurpose",
                 "platform": "instagram", "scheduled_for": "2026-07-16T12:00:00",
                 "content_id": "c", "utm_campaign": "paperandpurpose_c"}]
        table = build_table(rows, {}, lambda **kw: calls.append(kw))
        self.assertEqual(calls, [])
        self.assertIn("paperandpurpose", table)


if __name__ == "__main__":
    unittest.main()


# --- no-tap platforms: IG/TikTok captions must never carry raw URLs ----------
def test_strip_links_for_no_tap_removes_url_and_adds_bio_line():
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap(
        "Run the free AI Reality Check to find them: https://x.io/check?a=1\n\nMore text.")
    assert "https://" not in out and "utm" not in out
    assert "Run the free AI Reality Check to find them." in out
    assert out.endswith("Link in bio.")


def test_strip_links_no_duplicate_bio_line():
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap("Grab it, link in bio. https://x.io/p")
    assert out.count("bio") == 1


def test_strip_links_untouched_when_no_url():
    from tools.social_load import strip_links_for_no_tap
    assert strip_links_for_no_tap("No links here. DM me.") == "No links here. DM me."


def test_loader_strips_ig_but_tags_facebook(monkeypatch, tmp_path):
    # commit=True writes registry rows; without this override they land in the
    # REAL social_registry.jsonl (it happened: fake avi/acct1 rows found there
    # on 2026-09-15, 09-16 and 10-17, purged 2026-10-17).
    monkeypatch.setenv("SOCIAL_REGISTRY_PATH", str(tmp_path / "r.jsonl"))
    from tools.social_load import PostJob, load_jobs
    captured = {}

    def _publish(**kw):
        captured[kw["platforms"][0]] = kw["content"]
        return {"_id": "x", "status": "scheduled"}

    rails = {"zernio_list": lambda: [], "zernio_publish": _publish,
             "media_fetch": lambda url: (b"", "image/png"),
             "media_upload": lambda **kw: "https://media.zernio.com/x.png",
             "buffer_list": lambda cid: [], "buffer_draft": lambda *a: "[]"}
    jobs = [PostJob(brand="avi", platform=p, content="See it: https://a.io/x",
                    scheduled_for="2026-08-13T12:00:00", content_id="c1",
                    entry_point="studio", account_id="acct1")
            for p in ("instagram", "facebook")]
    load_jobs(jobs, commit=True, rails=rails, cfg={"wd_rename_done": True})
    assert "https://" not in captured["instagram"]
    assert "Link in bio." in captured["instagram"]
    assert "utm_source=facebook" in captured["facebook"]


def test_strip_links_collapses_the_gap_left_by_the_url():
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap("Line one.\n\nhttps://x.io/p\n\n#tag")
    assert "\n\n\n" not in out


def test_strip_links_mid_sentence_leaves_no_stump():
    # Week of 2026-12-28: three WD Instagram captions shipped as "... review at  and
    # we'll go through yours" and the release reviewer refused them (ready_to_publish).
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap(
        "Request a free marketing review at https://worshipdigital.co/contact"
        "?utm_source=instagram&utm_medium=social and we'll go through yours.")
    assert out.startswith(
        "Request a free marketing review and we'll go through yours.")
    assert "  " not in out and " at " not in out and "https://" not in out
    assert out.endswith("Link in bio.")


def test_strip_links_mid_sentence_drops_each_lead_in():
    from tools.social_load import strip_links_for_no_tap
    for lead in ("at", "here", "via", ":", "->", "\u2192", "here:"):
        out = strip_links_for_no_tap(f"Book a call {lead} https://x.io/b and we'll talk.")
        assert out.split("\n")[0] == "Book a call and we'll talk.", (lead, out)


def test_strip_links_keeps_words_that_only_contain_a_lead_in():
    from tools.social_load import strip_links_for_no_tap
    assert strip_links_for_no_tap("Chat https://x.io/b now").split("\n")[0] == "Chat now."


def test_strip_links_trailing_url_still_closes_the_sentence():
    from tools.social_load import strip_links_for_no_tap
    assert strip_links_for_no_tap("Run the check: https://x.io/c").split("\n")[0] == \
        "Run the check."


def test_strip_links_keeps_the_punctuation_after_a_link():
    # The URL match used to swallow the comma: "Book a call it's free."
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap("Book a call via https://a.io/c, it's free.")
    assert out.split("\n")[0] == "Book a call, it's free."


def test_strip_links_trailing_url_with_a_period_gives_no_double_period():
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap("Run the check: https://x.io/y.")
    assert out.split("\n")[0] == "Run the check."
    assert ".." not in out


def test_tag_links_leaves_sentence_punctuation_outside_the_link():
    from tools.social_load import tag_links
    out = tag_links("Book: https://a.io/c, free. Or https://a.io/d.", "facebook",
                    "wd", "c1", "studio", "1")
    assert "https://a.io/c?utm_source=facebook" in out
    assert "utm_content=studio-1, free." in out
    assert out.endswith("utm_content=studio-1.")


def test_strip_links_is_fast_on_a_long_run_of_spaces():
    # Security N1, Dec 29 2026: the lead-in pattern stacked space runs, and 4,000
    # spaces before a link took 24 s. Runs are now cut to one space first.
    import time
    from tools.social_load import strip_links_for_no_tap
    for text, first_line in (
            ("x" + " " * 4000 + "y https://a.io", "x y."),
            ("x" + " \t" * 4000 + "at https://a.io and more", "x and more."),
            (" " * 4000 + "Run the check: https://a.io", "Run the check.")):
        start = time.perf_counter()
        out = strip_links_for_no_tap(text)
        assert time.perf_counter() - start < 0.5
        assert out.split("\n")[0] == first_line
        assert out.endswith("Link in bio.")


def test_strip_links_keeps_the_indent_of_a_line_that_keeps_its_words():
    from tools.social_load import strip_links_for_no_tap
    out = strip_links_for_no_tap("Intro.\n    Run the check: https://a.io")
    assert out.split("\n")[1] == "    Run the check."
