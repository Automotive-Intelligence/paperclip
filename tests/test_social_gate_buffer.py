"""Studio Social approval gate, step 1: the Buffer rail is gone (spec R7, G4).

GATE TEST. Any edit or deletion of a test in this file is a gate change: the PR
calls it out, Security reviews it, and Michael gives the merge yes (spec G2).

Buffer was a road around the lock. paperclip code may not call Buffer's API or
read its key, and neither may the vendored agent CLIs under .agents/ (the
vendored Buffer CLI was removed by TP ruling, Dec 15). Retiring the Buffer key
itself is Michael's yes and is not done here.
"""
from __future__ import annotations

import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PATTERNS = [re.compile(re.escape("api." + "buffer" + ".com"), re.I),
             re.compile(re.escape("api." + "bufferapp" + ".com"), re.I),
             re.compile("BUFFER" + "_API_KEY")]
_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "static"}
_EXT = {".py", ".js", ".ts", ".sh", ".yaml", ".yml", ".json", ".toml"}


def test_no_paperclip_code_calls_buffer_or_reads_its_key():
    offenders = []
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in _SKIP]
        for f in files:
            if os.path.splitext(f)[1] not in _EXT:
                continue
            path = os.path.join(root, f)
            src = open(path, encoding="utf-8", errors="ignore").read()
            for p in _PATTERNS:
                if p.search(src):
                    offenders.append((os.path.relpath(path, REPO), p.pattern))
    assert offenders == [], offenders


def test_loader_has_no_buffer_rail():
    from tools import social_load as sl
    import inspect
    src = inspect.getsource(sl)
    assert "buffer_draft" not in src and "tools.buffer" not in src
    assert not os.path.exists(os.path.join(REPO, "tools", "buffer.py"))


def test_vendored_buffer_cli_is_gone():
    assert not os.path.exists(os.path.join(REPO, ".agents", "tools", "clis", "buffer.js"))
    assert not os.path.exists(os.path.join(REPO, ".agents", "tools", "integrations", "buffer.md"))
