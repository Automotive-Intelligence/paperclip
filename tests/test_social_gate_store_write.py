"""_gh_write tries a 409 again (Dec 27, 2026: the weekly run and the tick wrote to
avo-telemetry at the same moment and AvI's whole batch was held on a 409)."""
from __future__ import annotations

import pytest

from services import social_gate_store as st


class _Resp:
    def __init__(self, code, js=None):
        self.status_code, self._js = code, js or {}
        self.ok = 200 <= code < 300

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(self.status_code)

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
        puts.append(json.get("sha"))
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


# --------------------------------------------------------------------------- read-modify-write (CTO, Dec 27)
def test_an_expected_sha_write_sends_that_sha_without_reading_again(gh, real_write):
    plan, puts, sleeps, shas = gh
    shas += ["s9"]
    plan += [201]
    real_write("studio_packets/audit.jsonl", b"x", "m", expected_sha="s1")
    assert puts == ["s1"]


def test_a_409_on_an_expected_sha_whose_file_changed_is_never_overwritten(gh, real_write):
    plan, puts, sleeps, shas = gh
    shas += ["s2"]                     # the file is no longer s1
    plan += [409, 201]
    with pytest.raises(st.WriteConflict):
        real_write("studio_packets/audit.jsonl", b"x", "m", expected_sha="s1")
    assert puts == ["s1"]


def test_a_409_on_an_expected_sha_that_still_matches_is_tried_again(gh, real_write):
    plan, puts, sleeps, shas = gh
    shas += ["s1"]                     # the file is unchanged: main moved elsewhere
    plan += [409, 201]
    real_write("studio_packets/audit.jsonl", b"x", "m", expected_sha="s1")
    assert puts == ["s1", "s1"]


def _slip_in(fake, path, change):
    """The other writer changes `path` right after the next read of it."""
    real = fake.read_sha
    done = []

    def read_sha(p):
        out = real(p)
        if p == path and not done:
            done.append(1)
            change()
        return out
    return read_sha


def test_an_audit_line_written_in_between_is_kept_with_ours(gate_fakes, monkeypatch):
    fake = gate_fakes
    fake.files[st.AUDIT_PATH] = b'{"n": 1}\n'

    def other():
        fake.files[st.AUDIT_PATH] += b'{"n": "other"}\n'
    monkeypatch.setattr(st, "_gh_read_sha", _slip_in(fake, st.AUDIT_PATH, other))
    st.append_audit({"n": "ours"})
    lines = fake.files[st.AUDIT_PATH].decode().splitlines()
    assert lines == ['{"n": 1}', '{"n": "other"}', '{"n": "ours"}']


def test_a_packet_change_written_in_between_is_kept_under_our_label(gate_fakes, monkeypatch):
    import json
    fake = gate_fakes
    path = "studio_packets/b/2026-12-28/b-2026-12-28-p1-facebook.json"
    fake.files[path] = json.dumps({"item_id": "x", "state": "drafted", "history": []}).encode()
    li = st.LoadedItem.__new__(st.LoadedItem)
    li.path, li.packet = path, json.loads(fake.files[path])

    def other():
        p = json.loads(fake.files[path])
        p["zernio_post_id"] = "6b31"
        fake.files[path] = json.dumps(p).encode()
    monkeypatch.setattr(st, "_gh_read_sha", _slip_in(fake, path, other))
    st.set_state(li, "submitted")
    got = json.loads(fake.files[path])
    assert got["zernio_post_id"] == "6b31" and got["state"] == "submitted"
    assert [h["state"] for h in got["history"]] == ["submitted"]


def test_read_sha_reads_the_bytes_of_exactly_that_sha(monkeypatch, _offline_social_gate):
    real = _offline_social_gate.real_gh_read_sha
    calls = []

    def get(url, headers=None, params=None, timeout=None):
        calls.append(url)
        if url.endswith("/contents/a.json"):
            return _Resp(200, {"sha": "abc123", "content": "ignored"})
        if url.endswith("/git/blobs/abc123"):
            r = _Resp(200); r.content = b"bytes-of-abc123"; r.raise_for_status = lambda: None
            return r
        return _Resp(404)
    monkeypatch.setattr(st.requests, "get", get)
    assert real("a.json") == (b"bytes-of-abc123", "abc123")
    assert real("missing.json") == (None, None)


def test_two_writers_creating_the_same_file_the_loser_conflicts(gh, real_write):
    plan, puts, sleeps, shas = gh
    plan += [422]                      # PUT without a sha, but the file exists now
    with pytest.raises(st.WriteConflict, match="422"):
        real_write("studio_packets/_audit/approvals.jsonl", b"x", "m", expected_sha=None)
    assert puts == [None]


def test_an_audit_file_created_in_between_is_kept_with_ours(gate_fakes, monkeypatch):
    fake = gate_fakes
    fake.files.pop(st.AUDIT_PATH, None)

    def other():
        fake.files[st.AUDIT_PATH] = b'{"n": "first"}\n'
    real_write = fake.write

    def write(path, raw, message, expected_sha=None):
        if path == st.AUDIT_PATH and expected_sha is None and path in fake.files:
            raise st.WriteConflict("422: the file appeared under us")    # like GitHub
        return real_write(path, raw, message, expected_sha=expected_sha)
    monkeypatch.setattr(st, "_gh_write", write)
    monkeypatch.setattr(st, "_gh_read_sha", _slip_in(fake, st.AUDIT_PATH, other))
    st.append_audit({"n": "ours"})
    assert fake.files[st.AUDIT_PATH].decode().splitlines() == ['{"n": "first"}', '{"n": "ours"}']
