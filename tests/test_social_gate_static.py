"""Studio Social approval gate, step 2: static checks (spec section 9, tests 8 and
13; S2-D and S2-E).

GATE TESTS. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

  * A5 / S2-E: the Zernio approve call is built in one place (tools/zernio_lock.py)
    and called from one function only, verify_and_release(). This scan lists every
    reference to it, and to the other bound writes, in every code file.
  * 5.4: only verify_and_release() writes an approval record (writer grep), and no
    code has an UPDATE or DELETE on the approvals table.
  * S2-D: the pull-back entry allows exactly {"isDraft": true}, nothing else.
"""
from __future__ import annotations

import ast
import os
import re

import pytest

from tools import zernio_lock as L

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", "tests"}
_EXT = {".py", ".js", ".ts", ".sh", ".mjs", ".cjs"}


def _code_files():
    for root, dirs, files in os.walk(_REPO):
        dirs[:] = [d for d in dirs if d not in _SKIP]
        for f in files:
            if os.path.splitext(f)[1] in _EXT:
                yield os.path.relpath(os.path.join(root, f), _REPO)


def _read(rel):
    with open(os.path.join(_REPO, rel), encoding="utf-8", errors="ignore") as fh:
        return fh.read()


def _refs(word):
    pat = re.compile(r"\b" + re.escape(word) + r"\b")
    return sorted(rel for rel in _code_files() if pat.search(_read(rel)))


# Every reference to each bound write, outside tests. Adding one is a gate change.
EXPECTED_REFS = {
    "approve_post": ["services/social_gate_release.py", "tools/zernio_lock.py"],
    "send_dm_reply": ["services/social_gate_release.py", "tools/zernio_lock.py"],
    "send_comment_reply": ["services/social_gate_release.py", "tools/zernio_lock.py"],
    "approve_post_by_rules": ["services/social_gate_release.py", "tools/zernio_lock.py"],
    "insert_rule_pass": ["services/social_gate_db.py", "services/social_gate_release.py"],
    "record_engine_packet": ["services/social_gate_db.py", "services/studio_social_engine.py"],
    "engine_packets_for": ["services/social_gate_db.py", "services/social_gate_release.py"],
    "pull_back_post": ["services/social_gate_checker.py", "tools/zernio_lock.py"],
    "insert_approval": ["services/social_gate_db.py", "services/social_gate_release.py"],
    "_bound_call": ["tools/zernio_lock.py"],
    "BOUND_WRITE_LIST": ["tools/zernio_lock.py"],
}


@pytest.mark.parametrize("word", sorted(EXPECTED_REFS))
def test_every_reference_to_a_bound_write_is_listed(word):
    assert _refs(word) == EXPECTED_REFS[word]


def _calls_in(rel, name):
    """(enclosing function, line) for each call to `name` in one file."""
    tree = ast.parse(_read(rel))
    out = []

    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.Call):
                f = child.func
                called = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                if called == name:
                    out.append((fn, child.lineno))
            walk(child, here)
    walk(tree, None)
    return out


@pytest.mark.parametrize("name,rel,fn", [
    ("approve_post", "services/social_gate_release.py", "verify_and_release"),
    ("send_dm_reply", "services/social_gate_release.py", "verify_and_release"),
    ("send_comment_reply", "services/social_gate_release.py", "verify_and_release"),
    ("insert_approval", "services/social_gate_release.py", "verify_and_release"),
    ("approve_post_by_rules", "services/social_gate_release.py", "release_by_rules"),
    ("insert_rule_pass", "services/social_gate_release.py", "release_by_rules"),
    ("record_engine_packet", "services/studio_social_engine.py", "_write_packet"),
    ("engine_packets_for", "services/social_gate_release.py", "release_by_rules"),
    ("pull_back_post", "services/social_gate_checker.py", "pull_back_to_draft"),
])
def test_each_bound_write_is_called_from_its_one_function(name, rel, fn):
    calls = _calls_in(rel, name)
    assert calls and {c[0] for c in calls} == {fn}, calls


def test_approve_post_is_called_exactly_once_in_verify_and_release():
    assert len(_calls_in("services/social_gate_release.py", "approve_post")) == 1


def test_the_review_approve_body_is_built_only_in_the_lock():
    pat = re.compile(r"[\"']decision[\"']\s*:\s*[\"']approve[\"']")
    assert sorted(rel for rel in _code_files() if pat.search(_read(rel))) == ["tools/zernio_lock.py"]


def test_the_approve_call_is_not_on_the_general_allow_list():
    with pytest.raises(L.ZernioLockRefused):
        L.check("POST", "/posts/abc/review", {"decision": "approve"})


# --------------------------------------------------------------------------- 5.4 writer grep
def test_only_the_db_module_holds_sql_for_the_approvals_table():
    pat = re.compile(r"social_gate_approvals", re.I)
    assert sorted(rel for rel in _code_files() if pat.search(_read(rel))) == [
        "services/social_gate_db.py"]


def test_no_code_updates_or_deletes_an_approval_row():
    src = _read("services/social_gate_db.py")
    for verb in ("UPDATE social_gate_approvals", "DELETE FROM social_gate_approvals",
                 "TRUNCATE social_gate_approvals"):
        assert verb.lower() not in src.lower()
    # The DB refuses them too (S2-F, tests/test_social_gate_db.py).
    assert "BEFORE UPDATE OR DELETE ON social_gate_approvals" in src
    assert "BEFORE TRUNCATE ON social_gate_approvals" in src


def test_the_rule_pass_table_is_append_only_too():
    pat = re.compile(r"social_gate_rule_passes", re.I)
    assert sorted(rel for rel in _code_files() if pat.search(_read(rel))) == [
        "services/social_gate_db.py"]
    src = _read("services/social_gate_db.py")
    for verb in ("UPDATE", "DELETE FROM", "TRUNCATE"):
        assert f"{verb} social_gate_rule_passes".lower() not in src.lower()
    assert "BEFORE UPDATE OR DELETE ON social_gate_rule_passes" in src
    assert "BEFORE TRUNCATE ON social_gate_rule_passes" in src


def test_the_engine_packet_table_is_append_only_too():
    pat = re.compile(r"social_gate_engine_packets", re.I)
    assert sorted(rel for rel in _code_files() if pat.search(_read(rel))) == [
        "services/social_gate_db.py"]
    src = _read("services/social_gate_db.py")
    for verb in ("UPDATE", "DELETE FROM", "TRUNCATE"):
        assert f"{verb} social_gate_engine_packets".lower() not in src.lower()
    assert "BEFORE UPDATE OR DELETE ON social_gate_engine_packets" in src
    assert "BEFORE TRUNCATE ON social_gate_engine_packets" in src
    from services.social_gate_db import MemoryGateDB, PgGateDB
    for cls in (MemoryGateDB, PgGateDB):
        names = [n for n in dir(cls) if "engine" in n.lower()]
        assert sorted(names) == ["engine_packets_for", "record_engine_packet"], (cls, names)


def test_the_engine_records_a_packet_before_writing_it():
    import inspect
    from services import studio_social_engine as E
    src = inspect.getsource(E._write_packet)
    assert src.index("record_engine_packet(") < src.index("return write_packet(")


def test_the_memory_db_has_no_update_or_delete_path_either():
    from services.social_gate_db import MemoryGateDB, PgGateDB
    for cls in (MemoryGateDB, PgGateDB):
        names = [n for n in dir(cls) if "approval" in n.lower()]
        assert sorted(names) == ["approvals_for", "insert_approval"], (cls, names)


# --------------------------------------------------------------------------- S2-D
@pytest.mark.parametrize("body", [
    {"isDraft": True, "content": "x"}, {"isDraft": True, "scheduledFor": "2027-01-06T09:00:00"},
    {"isDraft": True, "mediaItems": []}, {"isDraft": False}, {"isDraft": "true"},
    {"status": "draft"}, {}, {"isDraft": True, "timezone": "UTC"},
    {"isDraft": True, "platforms": []}])
def test_the_pull_back_entry_refuses_any_field_but_status(body):
    with pytest.raises(L.ZernioLockRefused):
        L.check_bound("pull_back", "PUT", "/posts/abc", body)


def test_the_pull_back_entry_allows_exactly_isdraft_true_on_its_own_path():
    assert L.check_bound("pull_back", "PUT", "/posts/abc", {"isDraft": True}) == {"isDraft": True}
    for method, path in (("DELETE", "/posts/abc"), ("POST", "/posts/abc"),
                         ("PUT", "/posts/abc/review"), ("PUT", "/posts"),
                         ("PUT", "/posts/../accounts")):
        with pytest.raises(L.ZernioLockRefused):
            L.check_bound("pull_back", method, path, {"isDraft": True})


@pytest.mark.parametrize("kind,method,path,body", [
    ("approve", "POST", "/posts/a/review", {"decision": "reject"}),
    ("approve", "POST", "/posts/a/review", {"decision": "approve", "comment": "x"}),
    ("approve", "PUT", "/posts/a/review", {"decision": "approve"}),
    ("reply_dm", "POST", "/inbox/conversations/c/messages", {"accountId": "a", "message": ""}),
    ("reply_dm", "POST", "/inbox/conversations/c/messages",
     {"accountId": "a", "message": "x", "attachments": []}),
    ("reply_comment", "POST", "/inbox/comments/p", {"accountId": "a", "message": "x"}),
    ("nope", "POST", "/posts", {}),
])
def test_bound_entries_refuse_anything_but_their_exact_shape(kind, method, path, body):
    with pytest.raises(L.ZernioLockRefused):
        L.check_bound(kind, method, path, body)


def test_the_bound_list_is_exactly_five_entries():
    assert [e[0] for e in L.BOUND_WRITE_LIST] == ["approve", "approve_rules", "pull_back",
                                                  "reply_dm", "reply_comment"]


def test_no_delete_is_reachable_from_the_gate():
    for rel in ("services/social_gate_checker.py", "services/social_gate_release.py",
                "services/social_gate_page.py"):
        src = _read(rel)
        assert "delete_post" not in src and '"DELETE"' not in src, rel


# --------------------------------------------------------------------------- the page
def test_the_page_has_no_inline_script_and_no_third_party_origin():
    from services import social_gate_page as P
    src = _read("services/social_gate_page.py")
    assert "<script>" not in src and "onclick" not in src.lower()
    csp = P.SECURITY_HEADERS["Content-Security-Policy"]
    assert "unsafe-inline" not in csp and "default-src 'self'" in csp and "http" not in csp
    for name in ("app.js", "register.js", "app.css"):
        static = _read(os.path.join("static", "social_gate", name))
        assert "http://" not in static and "https://" not in static, name
        assert "innerHTML" not in static, name


def test_no_recovery_or_reset_path_exists():
    src = _read("services/social_gate_page.py") + _read("services/social_gate_passkey.py")
    for word in ("@router.post(\"/reset", "@router.post(\"/recover", "backup_code",
                 "recovery_code", "add_credential", "replace_credential"):
        assert word not in src
