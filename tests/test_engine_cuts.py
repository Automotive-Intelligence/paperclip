"""2026-12-06 engine consolidation: the persona crew is deregistered, engines stay."""
import re
from pathlib import Path

from services.engine_cuts import ENGINE_CUTS, apply_cuts, apply_engine_cuts, is_cut, is_persona_crew

APP = Path(__file__).resolve().parents[1] / "app.py"

KEEP = {  # target-org engines + rails that must survive the cut
    "studio_social_weekly", "studio_script_weekly", "slipstream_engine_mwf",
    "media_worker_poll", "sdr_daily_railway", "sdr_first_touch_daily",
    "growth_monitor_railway", "ceo_brief_daily",
    "avo_watchdog_hourly", "cto_daily_sweep",
    "ape_persona_executor_tick", "ape_post_snapshot_sweep",
}


class _Job:
    def __init__(self, i):
        self.id = i


class _Sched:
    def __init__(self, ids):
        self.jobs = {i: _Job(i) for i in ids}

    def get_jobs(self):
        return list(self.jobs.values())

    def remove_job(self, i):
        del self.jobs[i]


def _registered_ids():
    src = APP.read_text()
    ids = set(re.findall(r'id="([a-z_0-9]+)"', src))
    for pref, hours in (("tyler_prospecting_", "30"), ("cole_outbound_", "36")):
        ids.add(f"{pref}8{hours}")
    return ids


def test_keeps_every_engine():
    assert not [k for k in KEEP if is_persona_crew(k)]


def test_named_crew_is_cut():
    for i in ("tyler_prospecting_830", "marcus_prospecting_1032", "ryan_data_prospecting_434",
              "hayes_revops_1750", "cole_outbound_036", "randy_revops_4h",
              "brenda_revops_2h", "zoe_daily_content", "sofia_daily_content",
              "persona_wake_hourly", "axiom_ceo_nightly"):
        assert is_persona_crew(i), i


def test_apply_cuts_removes_only_crew(monkeypatch):
    monkeypatch.delenv("PERSONA_CREW_ENABLED", raising=False)
    ids = _registered_ids() | KEEP
    s = _Sched(ids)
    removed = apply_cuts(s)
    assert removed and all(is_persona_crew(r) or r in ENGINE_CUTS for r in removed)
    assert KEEP <= set(s.jobs)


def test_env_override_keeps_crew(monkeypatch):
    monkeypatch.setenv("PERSONA_CREW_ENABLED", "1")
    monkeypatch.delenv("TP_DAILY_ENABLED", raising=False)
    s = _Sched({"randy_revops_4h", "tp_daily_railway"})
    assert apply_cuts(s) == ["tp_daily_railway"] and "randy_revops_4h" in s.jobs


def test_tp_daily_cut_and_its_own_flag(monkeypatch):
    monkeypatch.delenv("PERSONA_CREW_ENABLED", raising=False)
    monkeypatch.delenv("TP_DAILY_ENABLED", raising=False)
    s = _Sched({"tp_daily_railway", "ceo_brief_daily"})
    assert "tp_daily_railway" in apply_cuts(s) and set(s.jobs) == {"ceo_brief_daily"}
    monkeypatch.setenv("TP_DAILY_ENABLED", "1")
    s = _Sched({"tp_daily_railway"})
    assert apply_cuts(s) == [] and "tp_daily_railway" in s.jobs


def test_stack_inventory_weekly_cut_and_its_own_flag(monkeypatch):
    monkeypatch.delenv("STACK_INVENTORY_ENABLED", raising=False)
    s = _Sched({"stack_inventory_weekly", "ceo_brief_daily"})
    assert apply_engine_cuts(s) == ["stack_inventory_weekly"]
    assert set(s.jobs) == {"ceo_brief_daily"}
    monkeypatch.setenv("STACK_INVENTORY_ENABLED", "1")
    s = _Sched({"stack_inventory_weekly"})
    assert apply_engine_cuts(s) == [] and "stack_inventory_weekly" in s.jobs


def test_is_cut_follows_each_engines_own_flag(monkeypatch):
    for flag in ("TP_DAILY_ENABLED", "STACK_INVENTORY_ENABLED", "PERSONA_CREW_ENABLED"):
        monkeypatch.delenv(flag, raising=False)
    assert is_cut("tp_daily_railway") and is_cut("stack_inventory_weekly")
    assert is_cut("alex_daily_briefing") and is_cut("tyler_prospecting_9")
    assert not is_cut("growth_monitor_railway") and not is_cut("")
    monkeypatch.setenv("TP_DAILY_ENABLED", "1")
    monkeypatch.setenv("PERSONA_CREW_ENABLED", "1")
    assert not is_cut("tp_daily_railway") and not is_cut("alex_daily_briefing")
    assert is_cut("stack_inventory_weekly")
