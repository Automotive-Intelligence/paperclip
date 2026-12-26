from datetime import date
from unittest import mock

from services import studio_script_engine as se


def _video(**over):
    v = {
        "brand": "avi", "stage": "awareness", "title": "The empty CRM field nobody owns",
        "seconds": 60, "format": "on camera", "pillar": "orchestration", "cta": "follow",
        "destination": "https://automotiveintelligence.io",
        "hook": "Your store already has dashboards and none of them made a decision today.",
        "meat": ("A dashboard tells you what already happened. An intelligence layer "
                 "connects sales, service, and the website and tells you what to do next. "
                 "Which lead is heating up. Which customer is about to defect. Which deal "
                 "died between two systems that never talked. That gap is where the month "
                 "quietly goes missing, and nobody owns it because every screen looks fine."),
        "climax": "One of them creates work. The other one creates decisions.",
        "comment_ask": "What is the one report you actually open every morning? Tell me below.",
        "follow_ask": "For more like this, follow Automotive Intelligence.",
        "onscreen_hook": "Your dashboards are a rearview mirror",
        "broll": ["showroom push-in", "CRM over shoulder"],
        "captions": {"tiktok": "Dashboards are rearview mirrors. #automotive #BDC",
                     "facebook": "The difference is decisions. https://automotiveintelligence.io"},
    }
    v.update(over)
    return v


# ---------------------------------------------------------------- dates
def test_next_tuesday_from_sunday_is_two_days():
    assert se.next_tuesday(date(2026, 8, 9)) == date(2026, 8, 11)


def test_next_tuesday_on_tuesday_rolls_a_week():
    assert se.next_tuesday(date(2026, 8, 11)) == date(2026, 8, 18)


def test_next_tuesday_midweek():
    assert se.next_tuesday(date(2026, 8, 12)) == date(2026, 8, 18)


# ---------------------------------------------------------------- gate
def test_gate_passes_clean_video():
    assert se.gate_videos([_video()], ["missed call math"]) == []


def test_gate_catches_em_dash():
    v = _video(meat=_video()["meat"] + " and — this breaks")
    assert any("em-dash" in x for x in se.gate_videos([v], []))


def test_gate_catches_missing_part():
    v = _video(comment_ask="")
    assert any("COMMENT_ASK" in x for x in se.gate_videos([v], []))


def test_gate_catches_dollar_figure():
    v = _video(captions={"facebook": "Only $99 to start https://x.co"})
    assert any("dollar" in x for x in se.gate_videos([v], []))


def test_gate_blocks_unapproved_stat_allows_invoca_3pct():
    bad = _video(meat=_video()["meat"] + " 47% of stores fail.")
    assert any("unapproved stat" in x for x in se.gate_videos([bad], []))
    ok = _video(meat=_video()["meat"] + " Fewer than 3% of callers leave a voicemail.")
    assert not any("unapproved stat" in x for x in se.gate_videos([ok], []))


def test_gate_catches_banned_hashtag():
    v = _video(captions={"tiktok": "Watch this #fyp"})
    assert any("banned hashtag" in x for x in se.gate_videos([v], []))


def test_gate_rejects_any_script_for_a_stopped_brand():
    for brand in ("bae", "BAE", "bookd", "BOOK'D", "Book\u2019d", "Build Agent Empire"):
        out = se.gate_videos([_video(brand=brand)], [])
        assert any("stopped brand" in x for x in out), brand
    for brand in ("avi", "AIPG", "WD", "WORSHIP DIGITAL"):
        assert not any("stopped brand" in x for x in se.gate_videos([_video(brand=brand)], []))


def test_rotation_is_the_live_brands_only():
    assert [b["key"] for b in se._BRANDS] == ["avi", "aipg", "wd", "ep"]
    assert set(se._money_pages()) == {"avi", "aipg", "wd", "ep"}


def test_generate_asks_the_model_for_live_brands_only():
    """The Sunday entry point's generator: one call per brand, none for BAE or
    Book'd, and neither name reaches the model in any prompt."""
    calls = []

    def fake(system, user, **k):
        calls.append(system + "\n" + user)
        return {"videos": [_video()]}

    with mock.patch.object(se, "llm_json", side_effect=fake):
        vids = se.generate_videos(["missed call math"])
    # Equity Pulse is PAUSED (Michael, Dec 25 2026), so three live brands.
    assert len(vids) == len(calls) == 3
    assert sum('Equity Pulse' in c.split('Angles already shot')[0] for c in calls) == 0
    for c in calls:
        assert not se._STOPPED_BRAND_RE.search(c), c


def test_dedupe_list_skips_stopped_brand_scripts():
    files = [{"name": n} for n in (
        "SHOOT_2026-11-24.md", "avi_01_integration_tax.md", "aipg_02_missed_call_math.md",
        "wd_02_jargon_hides.md", "bae_01_cost_of_22_agents.md",
        "bookd_01_why_leads_go_cold.md", "notes.txt")]
    resp = mock.Mock(json=lambda: files, raise_for_status=lambda: None)
    with mock.patch.object(se.requests, "get", return_value=resp):
        got = se.list_existing_titles("tok")
    assert got[:3] == ["integration tax", "missed call math", "jargon hides"]
    assert got[3:] == se._SHOT_ELSEWHERE


def test_gate_catches_title_overlap_with_shot_library():
    v = _video(title="what one missed call actually costs")
    out = se.gate_videos([v], ["missed call actually costs what one"])
    assert any("overlaps existing" in x for x in out)


# ---------------------------------------------------------------- run paths
def test_run_emails_existing_sheet_without_generating(monkeypatch):
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    sent = {}
    with mock.patch.object(se, "fetch_repo_file", return_value="# SHOOT sheet body"), \
         mock.patch.object(se, "send_scripts_email",
                           side_effect=lambda s, b, **k: sent.update(subject=s, body=b) or True), \
         mock.patch.object(se, "generate_videos") as gen:
        r = se.run(dry_run=True, today=date(2026, 8, 9))
    assert r["ok"] and r["source"] == "existing_sheet"
    assert "SHOOT sheet body" in sent["body"]
    gen.assert_not_called()          # human sheets always win


def test_run_generates_gates_and_emails(monkeypatch):
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    sent = {}
    with mock.patch.object(se, "fetch_repo_file", return_value=None), \
         mock.patch.object(se, "list_existing_titles", return_value=["old angle"]), \
         mock.patch.object(se, "generate_videos", return_value=[_video()]), \
         mock.patch.object(se, "send_scripts_email",
                           side_effect=lambda s, b, **k: sent.update(subject=s, body=b) or True):
        r = se.run(dry_run=True, today=date(2026, 8, 9))
    assert r["ok"] and r["source"] == "generated" and r["videos"] == 1
    assert "[HOOK]" in sent["body"] and "Post kit" in sent["body"]


def test_run_gate_failure_twice_sends_loud_failure_email(monkeypatch):
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    bad = _video(comment_ask="")     # fails the gate every attempt
    sent = {}
    with mock.patch.object(se, "fetch_repo_file", return_value=None), \
         mock.patch.object(se, "list_existing_titles", return_value=[]), \
         mock.patch.object(se, "generate_videos", return_value=[bad]), \
         mock.patch.object(se, "send_scripts_email",
                           side_effect=lambda s, b, **k: sent.update(subject=s) or True):
        r = se.run(dry_run=True, today=date(2026, 8, 9))
    assert r["ok"] is False and "gate failed twice" in r["error"]
    assert r["failure_emailed"] and "FAILED" in sent["subject"]


def test_run_email_failure_opens_issue(monkeypatch):
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    issues = []
    with mock.patch.object(se, "fetch_repo_file", return_value="# sheet"), \
         mock.patch.object(se, "send_scripts_email", return_value=False), \
         mock.patch.object(se, "_alert_issue",
                           side_effect=lambda t, b, tok: issues.append(t) or True):
        r = se.run(dry_run=True, today=date(2026, 8, 9))
    assert r["ok"] is False and issues and "email FAILED" in issues[0]


# ---------------------------------------------------------------- render
def test_render_sheet_carries_all_parts_and_no_em_dash():
    md = se.render_sheet([_video()], date(2026, 8, 11), ["a", "b"])
    for marker in ("[HOOK]", "[MEAT]", "[CLIMAX]", "[COMMENT ASK]", "[FOLLOW ASK]",
                   "On-screen hook", "Post kit"):
        assert marker in md
    assert "—" not in md


def _vid_with(dest):
    return {"brand": "avi", "stage": "awareness", "title": "a fresh angle",
            "hook": "h", "meat": " ".join(["w"] * 140), "climax": "c",
            "comment_ask": "q", "follow_ask": "f", "destination": dest}


def test_gate_rejects_link_in_bio():
    out = se.gate_videos([_vid_with("link in bio")], [])
    assert any("not a real URL" in x for x in out)


def test_gate_accepts_a_real_money_page():
    out = se.gate_videos([_vid_with("https://theaiphoneguy.com/discovery")], [])
    assert not any("not a real URL" in x for x in out)


def test_gate_accepts_the_tracked_phone_line():
    out = se.gate_videos([_vid_with("(817) 670-9689")], [])
    assert not any("not a real URL" in x for x in out)


def test_money_pages_come_from_the_shared_config():
    pages = se._money_pages()
    assert any("theaiphoneguy.com/discovery" in u for u in pages["aipg"])
    assert all(u.startswith("https://") for v in pages.values() for u in v)


def test_run_failure_dry_run_never_files_or_suppresses(monkeypatch):
    from services import brief_items
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    bad = _video(comment_ask="")
    with mock.patch.object(se, "fetch_repo_file", return_value=None), \
         mock.patch.object(se, "list_existing_titles", return_value=[]), \
         mock.patch.object(se, "generate_videos", return_value=[bad]), \
         mock.patch.object(se, "send_scripts_email", return_value=True), \
         mock.patch.object(brief_items, "add") as add, \
         mock.patch.object(brief_items, "last_detail", return_value="gate failed twice: x") as last:
        r = se.run(dry_run=True, today=date(2026, 8, 9))
    assert r["ok"] is False and r["failure_emailed"] and r["failure_repeat"] is False
    assert not add.called and not last.called


def test_run_failure_repeat_reason_files_without_email(monkeypatch):
    from services import brief_items
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    bad = _video(comment_ask="")
    sent = []
    with mock.patch.object(se, "fetch_repo_file", return_value=None), \
         mock.patch.object(se, "list_existing_titles", return_value=[]), \
         mock.patch.object(se, "generate_videos", return_value=[bad]), \
         mock.patch.object(se, "send_scripts_email", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(se, "_commit_files_to_main", create=True), \
         mock.patch.object(brief_items, "add", return_value=True) as add, \
         mock.patch.object(brief_items, "last_detail",
                           side_effect=lambda prefix: "gate failed twice: " + "x" * 200):
        r = se.run(dry_run=False, today=date(2026, 8, 9))
    assert r["ok"] is False and add.called
    assert r["failure_repeat"] is (r["error"][:120] == ("gate failed twice: " + "x" * 200)[:120])
    assert r["failure_emailed"] is (not r["failure_repeat"])


def test_equity_pulse_has_real_destinations_even_before_the_config_lands():
    pages = se._money_pages()["ep"]
    assert pages and all(u.startswith("https://getequitypulse.com/") for u in pages)


@mock.patch.object(se, "_PAUSED", {})   # EP's own rules, as they apply once unpaused
def test_gate_catches_equity_pulse_banned_language():
    for line in ("You are pre-approved today.", "A guaranteed number.",
                 "We never sell your information."):
        v = _video(brand="Equity Pulse", meat=_video()["meat"] + " " + line)
        assert any("Equity Pulse banned language" in x for x in se.gate_videos([v], [])), line
    clean = _video(brand="Equity Pulse")
    assert not any("Equity Pulse" in x for x in se.gate_videos([clean], []))
    other = _video(brand="avi", meat=_video()["meat"] + " A guaranteed number.")
    assert not any("Equity Pulse" in x for x in se.gate_videos([other], []))


def test_already_shot_equity_pulse_angle_is_a_title_overlap():
    v = _video(brand="Equity Pulse", title="Rolling the Gap")
    out = se.gate_videos([v], se._SHOT_ELSEWHERE)
    assert any("overlaps existing script" in x for x in out)


# ---------------------------------------------------------------- paused brands
def _brand_echo(calls):
    """Fake model: one clean video labelled with the brand the prompt asked for."""
    def fake(system, user, **k):
        head = user.split("Angles already shot")[0]
        calls.append(head)
        name = head.split("Write ONE script for ", 1)[1].split(" for this week", 1)[0]
        return {"videos": [_video(brand=name, title=f"{name} fresh angle")]}
    return fake


def test_equity_pulse_is_paused_by_michael_dec_25():
    assert "ep" in se._PAUSED and "HeyCatch" in se._PAUSED["ep"]
    # The EP entry and its rules stay put; unpausing is deleting one dict entry.
    ep = [b for b in se._BRANDS if b["key"] == "ep"]
    assert ep and "ASSET LENS ONLY" in ep[0]["voice"]
    assert [b["key"] for b in se._live_brands()] == ["avi", "aipg", "wd"]


def test_paused_equity_pulse_gets_no_script_and_other_brands_still_generate():
    calls = []
    with mock.patch.object(se, "llm_json", side_effect=_brand_echo(calls)):
        vids = se.generate_videos(["missed call math"])
    assert [v["brand"] for v in vids] == ["AvI", "AIPG", "WD"]
    assert not any("Equity Pulse" in c or "getequitypulse" in c for c in calls)


def test_paused_brand_keeps_other_brands_stage_rotation():
    """EP was last in _BRANDS, so pausing it must not shift the AWARENESS /
    CONVERSION stage the other brands are assigned this week."""
    with mock.patch.object(se, "_PAUSED", {}):
        full = []
        with mock.patch.object(se, "llm_json", side_effect=_brand_echo(full)):
            se.generate_videos([])
    live = []
    with mock.patch.object(se, "llm_json", side_effect=_brand_echo(live)):
        se.generate_videos([])
    stage = lambda c: c.split("STAGE (assigned, do not change): ", 1)[1].split(".", 1)[0]
    assert [stage(c) for c in live] == [stage(c) for c in full[:3]]


def test_unpausing_is_one_dict_entry():
    calls = []
    with mock.patch.object(se, "_PAUSED", {}), \
         mock.patch.object(se, "llm_json", side_effect=_brand_echo(calls)):
        vids = se.generate_videos([])
    assert [v["brand"] for v in vids] == ["AvI", "AIPG", "WD", "Equity Pulse"]


def test_gate_rejects_a_script_for_a_paused_brand():
    for brand in ("ep", "EP", "Equity Pulse", "EQUITY PULSE"):
        out = se.gate_videos([_video(brand=brand)], [])
        assert any("paused brand 'ep'" in x for x in out), brand
    for brand in ("avi", "AIPG", "WD", "Worship Digital"):
        assert not any("paused brand" in x for x in se.gate_videos([_video(brand=brand)], []))
    with mock.patch.object(se, "_PAUSED", {}):
        assert not any("paused brand" in x
                       for x in se.gate_videos([_video(brand="Equity Pulse")], []))


def test_sunday_run_with_ep_paused_commits_and_emails_no_ep_script(monkeypatch):
    """The real Sunday path (not a dry run): the committed sheet and the email
    carry AvI, AIPG and WD, and nothing for Equity Pulse."""
    from services import studio_social_engine
    monkeypatch.setenv("SLIPSTREAM_GH_TOKEN", "tok")
    calls, sent, committed = [], {}, {}
    with mock.patch.object(se, "fetch_repo_file", return_value=None), \
         mock.patch.object(se, "list_existing_titles", return_value=["old angle"]), \
         mock.patch.object(se, "llm_json", side_effect=_brand_echo(calls)), \
         mock.patch.object(studio_social_engine, "_commit_files_to_main",
                           side_effect=lambda files, msg, tok: committed.update(files)), \
         mock.patch.object(se, "send_scripts_email",
                           side_effect=lambda s, b, **k: sent.update(subject=s, body=b) or True):
        r = se.run(dry_run=False, today=date(2026, 12, 25))
    assert r["ok"] and r["source"] == "generated" and r["videos"] == 3
    assert "(3 videos)" in sent["subject"]
    (sheet,) = committed.values()
    assert sheet == sent["body"]
    for body in (sheet, sent["body"]):
        assert "EQUITY PULSE" not in body and "getequitypulse" not in body
        for brand in ("AVI", "AIPG", "WD"):
            assert f". {brand} · " in body
    assert len(calls) == 3
