"""Decision 4 (2026-12-06): Agent Driveway SCHEDULED via the AvI profile,
CTA + website in the LinkedIn first comment, stacking beside AvI's daily post."""
import yaml
from pathlib import Path

from services.studio_social_gates import strip_body_links
from services.studio_social_publish import build_jobs, first_comment_for
from tools.studio_publish import STAGGER
from tools import social_load as sl

CFG = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" /
                      "studio_social_brands.yaml").read_text())["brands"]
AD = CFG["agent_driveway"]


def test_engine_never_posts_agent_driveway():
    """HELD 2026-12-10 (Michael): the engine paired Agent Driveway copy with a
    generic render from AvI's image references and posted it unapproved. Agent
    Driveway posts go through the Marketing chat with Iris sketch images and
    Michael's per-post yes. The weekly run must never select this brand."""
    assert AD["enabled"] is False
    enabled = [k for k, v in CFG.items() if v.get("enabled")]
    assert "agent_driveway" not in enabled


def test_config_is_scheduled_through_avi():
    assert AD.get("social_mode", "zernio") == "zernio"
    assert AD["zernio_profile"] == CFG["automotive_intelligence"]["zernio_profile"]
    assert AD["first_comment_cta"] and AD["stack_on_shared_profile"]
    assert AD["platforms"] == ["linkedin"]
    assert STAGGER["agent driveway"]["linkedin"] != STAGGER["automotive intelligence"]["linkedin"]


def test_first_comment_has_cta_site_and_attribution():
    c = first_comment_for(AD, 0)
    assert "https://agentdriveway.com" in c
    assert "Agent Driveway is a product of Automotive Intelligence." in c
    assert first_comment_for(AD, 1) != c  # rotates


def test_build_jobs_attaches_first_comment_on_linkedin():
    posts = [{"key": f"p{i}", "platforms": {"linkedin": "Line one.\n\nLine two."}}
             for i in (1, 2, 3)]
    jobs, skips = build_jobs(AD, posts, "2026-12-07", {"linkedin": "acct-avi-li"},
                             {}, STAGGER, "studio_weekly_2026-12-07")
    assert not skips and len(jobs) == 3
    for j in jobs:
        assert j["account_id"] == "acct-avi-li"
        assert j["scheduled_for"].endswith("T12:15:00")
        assert "agentdriveway.com" in j["platform_specific_data"]["firstComment"]
        assert "http" not in j["content"]


def test_body_links_stripped():
    out = strip_body_links([{"key": "p1", "platforms": {"linkedin":
        "Agents are visiting stores.\n\nSee https://agentdriveway.com/demo\n\nOnly the store says yes."}}])
    body = out[0]["platforms"]["linkedin"]
    assert "agentdriveway" not in body and "Only the store says yes." in body


def test_loader_tags_first_comment_and_stacks(monkeypatch):
    sent = []
    rails = {"zernio_list": lambda: [{"status": "scheduled", "scheduledFor": "2026-12-08T13:45:00Z",
                                      "platforms": [{"platform": "linkedin", "accountId": "acct-avi-li"}]}],
             "zernio_publish": lambda **kw: sent.append(kw) or {"_id": "x"},
             "media_fetch": None, "media_upload": None}
    job = sl.PostJob(brand="Agent Driveway", platform="linkedin", content="Body.",
                     scheduled_for="2026-12-08T12:15:00", content_id="studio_weekly_2026-12-07",
                     entry_point="studio", account_id="acct-avi-li",
                     platform_specific_data={"firstComment": "See it: https://agentdriveway.com/demo"})
    monkeypatch.setattr(sl, "append_registry", lambda row: None)
    blocked = sl.load_jobs([job], commit=True, rails=rails, cfg={})
    assert blocked[0]["action"] == "conflict"  # AvI already holds that day
    monkeypatch.setattr(sl, "append_registry", lambda row: None)
    res = sl.load_jobs([job], commit=True, allow_stack=True, rails=rails, cfg={})
    assert res[0]["action"] == "scheduled"
    fc = sent[0]["platform_specific_data"]["firstComment"]
    assert "utm_source=linkedin" in fc and "agentdriveway.com/demo" in fc


def test_first_week_pin_targets_current_week_future_slots():
    # The one-shot is pinned so it stages the week of 2026-12-07 (not 12-14, which
    # would make the Sunday run skip every brand), and 3 posts land Tue/Thu/Sat.
    import datetime as _dt
    import pytz
    from services.studio_social_engine import upcoming_monday
    from services.studio_social_publish import week_day_offsets
    as_of = pytz.timezone("America/Chicago").localize(_dt.datetime(2026, 12, 6, 17, 0))
    assert upcoming_monday(as_of) == "2026-12-07"
    assert sorted(week_day_offsets(3)) == [1, 3, 5]
