"""Tier 1 self-healing: one attempt, grace hold, cooldown, receipts."""
from datetime import datetime, timedelta, timezone
from unittest import mock

from services import watchdog, watchdog_remediation as rem


def _now():
    return datetime(2026, 8, 7, 12, 0, tzinfo=timezone.utc)


def _cfg(enabled=True, cooldown=20):
    return {"auto_remediation": {"enabled": enabled, "cooldown_hours": cooldown}}


def _anom(fp="monitor-stale-tp_daily"):
    return watchdog.Anomaly(fp, "stale", "warn")


def test_disabled_touches_nothing():
    with mock.patch.object(rem, "_last_attempt") as seam:
        held, amended = rem.maybe_remediate([_anom()], _cfg(enabled=False), _now())
    assert held == set() and amended == {}
    seam.assert_not_called()


def test_unmapped_fingerprint_alerts_normally():
    held, amended = rem.maybe_remediate(
        [_anom("blog-stale-avi")], _cfg(), _now())
    assert held == set() and amended == {}


def test_first_detection_attempts_fix_and_holds_one_sweep():
    with mock.patch.object(rem, "_last_attempt", return_value=None), \
         mock.patch.object(rem, "_log_attempt") as log, \
         mock.patch.object(rem, "action_for",
                           return_value=("rerun-tp-daily", lambda: "receipt")):
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == {"monitor-stale-tp_daily"} and amended == {}
    log.assert_called_once()
    args = log.call_args[0]
    assert args[0] == "monitor-stale-tp_daily" and args[2] is True


def test_persisting_after_attempt_amends_not_holds():
    with mock.patch.object(rem, "_last_attempt", return_value=_now() - timedelta(hours=2)), \
         mock.patch.object(rem, "_log_attempt") as log, \
         mock.patch.object(rem, "action_for",
                           return_value=("rerun-tp-daily", lambda: "receipt")):
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == set()
    assert "auto-fix 'rerun-tp-daily' attempted 2h ago" in amended["monitor-stale-tp_daily"]
    log.assert_not_called()  # cooldown: never a retry loop


def test_cooldown_expiry_allows_a_fresh_attempt():
    with mock.patch.object(rem, "_last_attempt", return_value=_now() - timedelta(hours=25)), \
         mock.patch.object(rem, "_log_attempt"), \
         mock.patch.object(rem, "action_for",
                           return_value=("rerun-tp-daily", lambda: "receipt")):
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == {"monitor-stale-tp_daily"}


def test_failed_fix_alerts_immediately_with_receipt():
    def _boom():
        raise RuntimeError("engine down")
    with mock.patch.object(rem, "_last_attempt", return_value=None), \
         mock.patch.object(rem, "_log_attempt") as log, \
         mock.patch.object(rem, "action_for", return_value=("rerun-tp-daily", _boom)):
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == set()
    assert "FAILED just now" in amended["monitor-stale-tp_daily"]
    assert log.call_args[0][2] is False


def test_db_error_degrades_to_normal_alerting():
    with mock.patch.object(rem, "_last_attempt", side_effect=RuntimeError("db")), \
         mock.patch.object(rem, "action_for",
                           return_value=("rerun-tp-daily", lambda: "receipt")):
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == set() and amended == {}


def test_run_once_holds_healed_and_amends_failed():
    a_fix = _anom()
    a_other = _anom("blog-stale-avi")
    with mock.patch.object(watchdog, "_all_anomalies", return_value=[a_fix, a_other]), \
         mock.patch("services.watchdog_remediation.maybe_remediate",
                    return_value=({"monitor-stale-tp_daily"}, {"blog-stale-avi": " [amended]"})), \
         mock.patch.object(watchdog, "_active_fingerprints", return_value=set()), \
         mock.patch.object(watchdog, "_record_active"), \
         mock.patch.object(watchdog, "record_heartbeat"):
        anomalies, new = watchdog.run_once()
    fps = [a.fingerprint for a in anomalies]
    assert fps == ["blog-stale-avi"]
    assert anomalies[0].human.endswith(" [amended]")


def test_every_registered_action_maps_to_known_fingerprint_classes():
    for prefix, name, thunk in rem._ACTIONS:
        assert prefix.startswith(("monitor-stale-", "service-heartbeat-"))
        assert callable(thunk) and name
    # money/outbound/content-spend classes must NEVER be auto-fixed
    for forbidden in ("emails-sent-zero", "blog-stale-avi", "postal-inbox-reauth-avi",
                      "slipstream-queue-exhausted-avi", "vercel-deploy-blocked-x"):
        assert rem.action_for(forbidden) is None


def test_cut_engine_is_never_remediated(monkeypatch):
    """tp_daily_railway is cut (TP_DAILY_ENABLED unset): no action, no attempt-log
    read, and the engine is never run."""
    monkeypatch.delenv("TP_DAILY_ENABLED", raising=False)
    assert rem.action_for("monitor-stale-tp_daily") is None
    with mock.patch.object(rem, "_last_attempt") as seam, \
         mock.patch.object(rem, "_fix_tp_daily") as fix:
        held, amended = rem.maybe_remediate([_anom()], _cfg(), _now())
    assert held == set() and amended == {}
    seam.assert_not_called()
    fix.assert_not_called()


def test_re_enabled_engine_is_remediable_again(monkeypatch):
    monkeypatch.setenv("TP_DAILY_ENABLED", "1")
    assert rem.action_for("monitor-stale-tp_daily")[0] == "rerun-tp-daily"
    assert rem.action_for("monitor-stale-growth_monitor")[0] == "rerun-growth-monitor"


def test_every_action_maps_to_a_real_scheduler_job():
    import re
    from pathlib import Path
    app = (Path(__file__).resolve().parents[1] / "app.py").read_text()
    for _prefix, name, _thunk in rem._ACTIONS:
        job_id = rem._ACTION_JOB_IDS[name]
        assert re.search(rf'id="{job_id}"', app), job_id


def test_attempt_log_table_is_created_before_the_first_read():
    """Production bug: DDL ran only on the write path, which a failed read skips,
    so the table never existed. The read now ensures it first."""
    calls = []
    with mock.patch.object(rem, "_table_ready", False), \
         mock.patch("services.database.execute_query",
                    side_effect=lambda sql, *a, **k: calls.append(("ddl", sql))), \
         mock.patch("services.database.fetch_all",
                    side_effect=lambda sql, *a, **k: calls.append(("read", sql)) or []):
        assert rem._last_attempt("monitor-stale-growth_monitor") is None
    assert calls[0][0] == "ddl" and "CREATE TABLE IF NOT EXISTS watchdog_remediations" in calls[0][1]
    assert calls[1][0] == "read"
