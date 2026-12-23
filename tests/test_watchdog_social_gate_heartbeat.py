"""The Studio Social gate checker reports its own liveness to the Railway watchdog.

Every completed run_checker run records the 'social_gate_checker' heartbeat, and
config/watchdog.yaml ages it, so a dead checker raises an anomaly on the hourly
sweep with no chat session watching. A failed heartbeat write never breaks the
checker; a run that raises records nothing. No auto-remediation for this one.

Zernio is the same fake transport the gate tests use (tests/social_gate_helpers.py).
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest

from services import social_gate_checker as C
from services import watchdog
from services import watchdog_remediation as rem
from tests import social_gate_helpers as H


@pytest.fixture
def zernio(monkeypatch):
    H.clock(monkeypatch)
    return H.install_zernio(monkeypatch)


@pytest.fixture
def brief(monkeypatch):
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append((kind, title)) or True)
    return lines


@pytest.fixture
def beats(monkeypatch):
    names = []
    monkeypatch.setattr(watchdog, "record_heartbeat", names.append)
    return names


# ---- the checker records it ------------------------------------------------

@pytest.mark.parametrize("stop", ["", "1"])
def test_a_completed_run_records_the_heartbeat(gate_fakes, zernio, brief, beats, monkeypatch, stop):
    monkeypatch.setenv("SOCIAL_GATE_STOP", stop)       # set or not, the checker runs
    r = C.run_checker(H.NOW)
    assert r["ok"] is True and r["profiles_read"] == 1 and r["posts_checked"] == 0
    assert beats == ["social_gate_checker"]


def test_a_run_that_finds_zernio_unreadable_still_records_it(gate_fakes, zernio, brief, beats,
                                                              monkeypatch):
    from tools import zernio_lock as L
    monkeypatch.setattr(L, "list_profiles", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    r = C.run_checker(H.NOW)
    assert r["ok"] is False                           # reported through the Brief, as before
    assert beats == ["social_gate_checker"]


def test_a_run_that_raises_records_nothing(gate_fakes, zernio, brief, beats, monkeypatch):
    monkeypatch.setattr(C, "_proofs_readable", mock.Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        C.run_checker(H.NOW)
    assert beats == []


def test_a_heartbeat_failure_never_breaks_the_checker(gate_fakes, zernio, brief, monkeypatch):
    expected = C._run_checker_once(H.NOW)
    monkeypatch.setattr(watchdog, "record_heartbeat",
                        mock.Mock(side_effect=RuntimeError("db down")))
    assert C.run_checker(H.NOW) == expected
    watchdog.record_heartbeat.assert_called_once_with("social_gate_checker")


# ---- the watchdog ages it ----------------------------------------------------

def test_the_watchdog_config_ages_the_checker_heartbeat():
    from config.watchdog_config import load_watchdog_config
    assert load_watchdog_config()["heartbeats"]["social_gate_checker_max_age_hours"] == 1


def _ages(checker_age):
    now = H.NOW
    ts = (lambda name: now - checker_age if name == "social_gate_checker"
          else now - timedelta(minutes=5))
    with mock.patch.object(watchdog, "_heartbeat_ts", side_effect=ts), \
         mock.patch.object(watchdog, "_now_utc", return_value=now):
        return [a.fingerprint for a in watchdog._check_service_heartbeats()]


def test_a_stale_checker_heartbeat_is_an_anomaly_with_a_runbook():
    assert "service-heartbeat-stale-social_gate_checker" in _ages(timedelta(minutes=75))
    for fp in ("service-heartbeat-stale-social_gate_checker",
               "service-heartbeat-missing-social_gate_checker"):
        assert "[gate-checker]" in watchdog._runbook(fp)
        assert rem.action_for(fp) is None             # a human looks; no auto-fix


def test_a_healthy_checker_heartbeat_is_quiet():
    # Healthy: the hourly sweep sees at most ~15 min plus run time.
    assert "service-heartbeat-stale-social_gate_checker" not in _ages(timedelta(minutes=20))
