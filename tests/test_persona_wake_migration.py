"""Guard for migrations/2026_06_28_persona_wake_tables.sql.

Postgres rejects an expression inside a table-level UNIQUE constraint
(syntax error at or near "("). That broke this migration on every boot from
PR #214 until the constraint became a unique expression index.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "migrations" / "2026_06_28_persona_wake_tables.sql"
PERSONA_WAKE = ROOT / "services" / "persona_wake.py"

DAY_EXPR = "((ts_added AT TIME ZONE 'UTC')::date)"


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _balanced(text: str, open_idx: int) -> str:
    """Return the text inside the parens that open at open_idx."""
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
    raise AssertionError("unbalanced parentheses in migration")


def _create_table_bodies(sql: str):
    for m in re.finditer(r"CREATE\s+TABLE[^(]*\(", sql, re.IGNORECASE):
        yield _balanced(sql, m.end() - 1)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def test_no_expression_inside_table_level_unique():
    sql = _strip_comments(MIGRATION.read_text())
    bodies = list(_create_table_bodies(sql))
    assert len(bodies) == 2
    for body in bodies:
        for m in re.finditer(r"\bUNIQUE\s*\(", body, re.IGNORECASE):
            cols = _balanced(body, m.end() - 1)
            assert "(" not in cols, f"expression inside table-level UNIQUE: {cols}"


def test_unique_index_keeps_original_expression_and_is_idempotent():
    sql = _norm(_strip_comments(MIGRATION.read_text()))
    assert (
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_owner_brief_queue_persona_window_day "
        f"ON owner_brief_queue (persona, brief_window, {DAY_EXPR});"
    ) in sql
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 2
    assert "CREATE TABLE " not in sql.replace("CREATE TABLE IF NOT EXISTS", "")


def test_on_conflict_target_matches_unique_index():
    src = _norm(PERSONA_WAKE.read_text())
    assert f"ON CONFLICT (persona, brief_window, {DAY_EXPR})" in src
