"""Studio Social approval gate, step 2: the Iris record writer (spec section 11,
CTO ruling 2).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

The tool runs against a throwaway local git repo standing in for the
avo-telemetry checkout. The push is stubbed: no test pushes anywhere and nothing
touches the network.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from tools import iris_verdict as IV

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKET = "studio_packets/avi/2027-01-04/z1.json"
PNG = b"\x89PNG\r\n\x1a\n-iris-test-bytes"
NOW = datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)


def _run(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True
                          ).stdout.decode()


@pytest.fixture
def telemetry(tmp_path, monkeypatch):
    """A local repo whose refs/remotes/origin/main holds a packet and its image,
    plus an unrelated local commit and a dirty working tree that must not be carried."""
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.test"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.test")):
        monkeypatch.setenv(k, v)
    repo = tmp_path / "avo-telemetry"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    folder = repo / "studio_packets" / "avi" / "2027-01-04"
    folder.mkdir(parents=True)
    (folder / "z1.png").write_bytes(PNG)
    (folder / "z1.json").write_text(json.dumps({
        "item_id": "z1", "road": "zernio", "brand": "avi", "week": "2027-01-04",
        "state": "drafted", "images": [{"file": "z1.png", "type": "image",
                                        "sha256": "0" * 64}]}))   # a wrong label hash
    (folder / "t1.json").write_text(json.dumps({"item_id": "t1", "road": "zernio",
                                                "images": []}))
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", "packets")
    _run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / "other-seat.txt").write_text("held")              # another seat's held commit
    _run(repo, "add", "other-seat.txt")
    _run(repo, "commit", "-q", "-m", "held, never pushed")
    (repo / "dirty.txt").write_text("uncommitted")
    pushed = []
    monkeypatch.setattr(IV, "_push", lambda r, commit: pushed.append(commit))
    return repo, pushed


def test_it_hashes_the_bytes_itself_and_writes_one_file_in_one_commit(telemetry):
    repo, pushed = telemetry
    out = IV.write_verdict(str(repo), PACKET, "pass", "avi", note="clean", now=NOW)
    assert out["path"] == "studio_packets/avi/2027-01-04/z1.iris.json"
    rec = json.loads(_run(repo, "show", f"{out['commit']}:{out['path']}"))
    real = hashlib.sha256(PNG).hexdigest()
    assert rec == {"item_id": "z1", "verdict": "pass", "image_sha256": real,
                   "image_sha256s": [real], "template": "avi",
                   "at": "2027-01-04T15:00:00+00:00", "reviewer": "iris", "note": "clean"}
    assert pushed == [out["commit"]]
    # Only that one file changed, on top of origin/main; nothing else carried.
    assert _run(repo, "rev-parse", f"{out['commit']}^").strip() == \
        _run(repo, "rev-parse", "refs/remotes/origin/main").strip()
    assert _run(repo, "diff", "--name-only", f"{out['commit']}^", out["commit"]).split() == \
        [out["path"]]
    assert (repo / "dirty.txt").read_text() == "uncommitted"
    assert "dirty.txt" in _run(repo, "status", "--porcelain")


def test_it_never_changes_the_packet_state(telemetry):
    repo, _ = telemetry
    out = IV.write_verdict(str(repo), PACKET, "send_back", "avi", now=NOW)
    before = _run(repo, "show", f"refs/remotes/origin/main:{PACKET}")
    assert _run(repo, "show", f"{out['commit']}:{PACKET}") == before


def test_the_gate_reads_what_it_writes(telemetry):
    from services import social_gate_store as st
    repo, _ = telemetry
    out = IV.write_verdict(str(repo), PACKET, "pass", "avi", now=NOW)
    rec = json.loads(_run(repo, "show", f"{out['commit']}:{out['path']}"))
    assert st.iris_problem(rec, [hashlib.sha256(PNG).hexdigest()]) == ""
    assert st.iris_problem(rec, [hashlib.sha256(PNG + b"x").hexdigest()]) != ""


@pytest.mark.parametrize("args,match", [
    (("studio_packets/avi/2027-01-04/t1.json", "pass", "avi"), "no media"),
    (("studio_packets/avi/2027-01-04/z1.iris.json", "pass", "avi"), "packet path"),
    (("../etc/passwd", "pass", "avi"), "packet path"),
    ((PACKET, "approve", "avi"), "verdict"),
    ((PACKET, "pass", ""), "template"),
])
def test_it_refuses_bad_input_and_pushes_nothing(telemetry, args, match):
    repo, pushed = telemetry
    with pytest.raises(IV.VerdictError, match=match):
        IV.write_verdict(str(repo), *args, now=NOW)
    assert pushed == []


def test_its_only_network_use_is_the_push():
    src = open(os.path.join(_REPO, "tools", "iris_verdict.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    mods = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    mods |= {(n.module or "").split(".")[0] for n in ast.walk(tree)
             if isinstance(n, ast.ImportFrom)}
    assert not mods & {"requests", "urllib", "http", "socket", "httpx", "services", "tools"}
    assert "zernio" not in src.lower().replace("never calls zernio", "")
    assert src.count('"push"') == 1 and "def _push" in src
    for word in ("fetch", "pull", "clone"):
        assert f'"{word}"' not in src


def test_no_service_imports_the_iris_tool():
    import re
    pat = re.compile(r"(from\s+tools\s+import\s+[^\n]*\biris_verdict\b|from\s+tools\.iris_verdict"
                     r"|import\s+tools\.iris_verdict|iris_verdict\.py)")
    hits = []
    for root, dirs, files in os.walk(_REPO):
        dirs[:] = [d for d in dirs if d not in {".git", "tests", "node_modules", "__pycache__",
                                                ".venv", "venv"}]
        for f in files:
            if f.endswith((".py", ".sh", ".js")):
                rel = os.path.relpath(os.path.join(root, f), _REPO)
                if rel == os.path.join("tools", "iris_verdict.py"):
                    continue
                text = open(os.path.join(root, f), encoding="utf-8", errors="ignore").read()
                if pat.search(text):
                    hits.append(rel)
    # The store's docstring names the tool; nothing imports or runs it.
    assert hits == ["services/social_gate_store.py"]
    src = open(os.path.join(_REPO, "services", "social_gate_store.py"), encoding="utf-8").read()
    assert "import iris_verdict" not in src and "tools.iris_verdict" not in src


def test_it_is_the_only_writer_of_iris_records():
    """No paperclip service writes *.iris.json: the store only reads it, and the
    engine writes the separate .iris-request.json queue file."""
    src = open(os.path.join(_REPO, "services", "social_gate_store.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_gh_write":
            assert "iris_path(" not in ast.unparse(node.args[0]), ast.unparse(node)
    writers = []
    for root, dirs, files in os.walk(_REPO):
        dirs[:] = [d for d in dirs if d not in {".git", "tests", "node_modules", "__pycache__"}]
        for f in files:
            if f.endswith(".py"):
                rel = os.path.relpath(os.path.join(root, f), _REPO)
                text = open(os.path.join(root, f), encoding="utf-8", errors="ignore").read()
                if '".iris.json"' in text or "'.iris.json'" in text:
                    writers.append(rel)
    assert sorted(writers) == ["services/social_gate_store.py", "tools/iris_verdict.py"]


def test_items_stuck_on_iris_for_a_day_get_one_brief_line(gate_fakes, monkeypatch):
    from services import social_gate_release as R
    from tests import social_gate_helpers as H
    lines = []
    monkeypatch.setattr("services.brief_items.add",
                        lambda kind, title, **kw: lines.append((title, kw["fingerprint"])) or True)
    old = H.write_zernio("old1")
    H.set_label(gate_fakes, old, history=[{"state": "drafted", "at": "2027-01-03T10:00:00+00:00"}])
    fresh = H.write_zernio("new1")
    H.set_label(gate_fakes, fresh, history=[{"state": "drafted", "at": "2027-01-04T14:00:00+00:00"}])
    text = H.write_zernio("txt1", png=None)
    H.set_label(gate_fakes, text, history=[{"state": "drafted", "at": "2027-01-01T10:00:00+00:00"}])
    H.install_zernio(monkeypatch)
    r = R.run_gate_tick(H.NOW)
    assert r["iris_waiting_over_24h"] == 1
    assert [t for t, _ in lines if "waiting on Iris" in t] == [
        "1 item(s) waiting on Iris for more than 24 hours"]
