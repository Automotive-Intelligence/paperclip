"""_gh_write tries a 409 again (Dec 27, 2026: the weekly run and the tick wrote to
avo-telemetry at the same moment and AvI's whole batch was held on a 409)."""
from __future__ import annotations

import pytest

from services import social_gate_store as st


class _Resp:
    def __init__(self, code, js=None):
        self.status_code, self._js = code, js or {}
        self.ok = 200 <= code < 300

    def json(self):
        return self._js


@pytest.fixture
def real_write(_offline_social_gate):
    # conftest swaps st._gh_write for an in-memory fake; these tests drive the real one.
    return _offline_social_gate.real_gh_write


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN_TELEMETRY", "test-token")
    sleeps, puts, plan = [], [], []
    monkeypatch.setattr(st.time, "sleep", lambda s: sleeps.append(s))
    shas = []          # the sha each GET returns, in order; repeats the last one
    def get(*a, **k):
        return _Resp(200, {"sha": shas.pop(0) if len(shas) > 1 else (shas[0] if shas else "s0")})
    monkeypatch.setattr(st.requests, "get", get)

    def put(url, headers=None, json=None, timeout=None):
        puts.append(json["sha"])
        return _Resp(plan.pop(0))
    monkeypatch.setattr(st.requests, "put", put)
    return plan, puts, sleeps, shas


def test_a_409_on_an_unchanged_file_is_tried_again(gh, real_write):
    plan, puts, sleeps, shas = gh
    shas += ["s1"]                     # the file itself never changes: main moved
    plan += [409, 409, 201]
    real_write("studio_packets/x/2026-12-28/a.json", b"{}", "m")
    assert puts == ["s1", "s1", "s1"] and sleeps == [1.0, 2.0]


def test_a_409_because_the_file_changed_is_never_overwritten(gh, real_write):
    plan, puts, sleeps, shas = gh
    shas += ["s1", "s2"]               # another writer changed this file
    plan += [409, 201]
    with pytest.raises(RuntimeError, match="changed under us"):
        real_write("studio_packets/audit.jsonl", b"{}", "m")
    assert puts == ["s1"]


def test_four_409s_fail_loud(gh, real_write):
    plan, puts, _, _ = gh
    plan += [409] * 4
    with pytest.raises(RuntimeError, match="failed: 409"):
        real_write("studio_packets/x/2026-12-28/a.json", b"{}", "m")
    assert len(puts) == 4


@pytest.mark.parametrize("code", [403, 422, 500])
def test_any_other_failure_is_not_tried_again(gh, code, real_write):
    plan, puts, sleeps, _ = gh
    plan += [code]
    with pytest.raises(RuntimeError, match=f"failed: {code}"):
        real_write("studio_packets/x/2026-12-28/a.json", b"{}", "m")
    assert len(puts) == 1 and sleeps == []


def test_no_token_still_fails_closed(monkeypatch, real_write):
    monkeypatch.delenv("GITHUB_TOKEN_TELEMETRY", raising=False)
    monkeypatch.delenv("SLIPSTREAM_GH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="packet NOT written"):
        real_write("p.json", b"{}", "m")
