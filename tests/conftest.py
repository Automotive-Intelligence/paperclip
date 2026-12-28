"""Test-wide guards."""
import hashlib

import pytest


@pytest.fixture(autouse=True)
def _no_network_live_wait(monkeypatch):
    """slipstream_engine._distribute_social waits for the live site before
    scheduling social. Tests use fake URLs, so without this every test that
    reaches the distributor would poll the real network for ten minutes.
    Tests that exercise the wait itself pass their own `check`/`sleep`."""
    try:
        from services import slipstream_engine as se
    except Exception:
        return
    monkeypatch.setattr(se, "_url_live", lambda url: True)


@pytest.fixture(autouse=True)
def _offline_factcheck_gate(monkeypatch):
    """run_brand now runs the fact-check + editor gate, which fetches every link
    and calls a second model. Unit tests must do neither, so by default the gate
    is a stub that passes. Tests of the gate itself call
    services.slipstream_factcheck directly with fake HTTP and a fake LLM, and
    tests of the engine wiring re-patch se.run_factcheck with their own result.
    This stub exists ONLY in tests: production has no bypass switch."""
    try:
        from services import slipstream_engine as se
    except Exception:
        return
    monkeypatch.setattr(se, "run_factcheck", lambda post, cfg, **kw: {
        "ok": True, "violations": [], "error": None, "claims": [], "editor": [],
        "links": [], "counts": {}, "model": "test-stub", "llm_ran": False})


@pytest.fixture(autouse=True)
def _offline_listen_player_check(monkeypatch):
    """run_brand first confirms the brand's site has the listen player, which is a
    GitHub API call. Unit tests must not reach GitHub, so by default the check
    passes. tests/test_slipstream_listen_player.py tests the real function (imported
    before this patch applies) with fake HTTP. Production has no bypass switch."""
    try:
        from services import slipstream_engine as se
    except Exception:
        return
    monkeypatch.setattr(se, "_listen_player_violation", lambda cfg, token, http=None: None)


@pytest.fixture(autouse=True)
def _offline_related_map(monkeypatch):
    """run_brand adds every new post to the brand's Keep reading map, which reads
    the map file from GitHub. Unit tests must not reach GitHub, so by default the
    step passes and adds no file. tests/test_slipstream_related.py tests the real
    function (imported before this patch applies) with fake HTTP. Production has
    no bypass switch."""
    try:
        from services import slipstream_engine as se
    except Exception:
        return
    monkeypatch.setattr(se, "_related_map_update", lambda cfg, post, token, http=None: (None, {}))


class FakeTelemetry:
    """In-memory avo-telemetry for the approval gate's packet store. Test-only."""

    def __init__(self):
        self.files = {}
        self.writes = []

    def read(self, path):
        return self.files.get(path)

    @staticmethod
    def sha_of(data):
        return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

    def read_sha(self, path):
        data = self.files.get(path)
        return (None, None) if data is None else (data, self.sha_of(data))

    def write(self, path, raw, message, expected_sha=None):
        # Like GitHub: a write built on a sha that is no longer the file's conflicts.
        if expected_sha is not None and (path not in self.files
                                         or self.sha_of(self.files[path]) != expected_sha):
            from services import social_gate_store as st
            raise st.WriteConflict(f"{path} changed under us")
        self.files[path] = bytes(raw)
        self.writes.append(path)

    def list(self, path):
        prefix = path.rstrip("/") + "/"
        seen, out = set(), []
        for p in sorted(self.files):
            if not p.startswith(prefix):
                continue
            rest = p[len(prefix):]
            name = rest.split("/", 1)[0]
            if name in seen:
                continue
            seen.add(name)
            out.append({"name": name, "type": "dir" if "/" in rest else "file",
                        "path": prefix + name,
                        "sha": hashlib.sha1(
                            b"blob %d\0" % len(self.files[p]) + self.files[p]).hexdigest()})
        return out


@pytest.fixture(autouse=True)
def _offline_social_gate(monkeypatch):
    """The approval gate (step 2) reads and writes packets in avo-telemetry and its
    own tables in Postgres. Unit tests must touch neither, so by default both are
    in memory: a fake telemetry repo and MemoryGateDB. Tests of the Postgres SQL
    itself use a throwaway local server (tests/test_social_gate_db.py). This
    exists ONLY in tests: production has no switch."""
    try:
        from services import social_gate_db as gdb
        from services import social_gate_store as st
    except Exception:
        yield None
        return
    fake = FakeTelemetry()
    fake.real_gh_write = st._gh_write
    fake.real_gh_read_sha = st._gh_read_sha
    monkeypatch.setattr(st, "_gh_read", fake.read)
    monkeypatch.setattr(st, "_gh_read_sha", fake.read_sha)
    monkeypatch.setattr(st, "_gh_list", fake.list)
    monkeypatch.setattr(st, "_gh_write", fake.write)
    # Tests of the passkey road run with the release rules off; tests of the rules
    # turn them on. test_social_gate_rules.py asserts the shipped value.
    from services import social_gate_rules as gr
    monkeypatch.setattr(gr, "RULES_RELEASE_ON", False)
    db = gdb.MemoryGateDB()
    monkeypatch.setattr(gdb, "_DB", db)
    st.forget_loaded()
    from services import social_gate_release as gr_release
    gr_release._CLOSED.clear()
    gr_release._TRIED.clear()
    fake.db = db
    yield fake
    st.forget_loaded()


@pytest.fixture
def gate_fakes(_offline_social_gate):
    return _offline_social_gate
