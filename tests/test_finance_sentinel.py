"""Finance Sentinel Phase 1 (OpenRouter), approved 2026-12-06."""
from services import finance_sentinel as fs

TH = {"day_over_usd": 10.0, "spike_mult": 2.0, "low_balance_usd": 10.0}
T = "2026-12-07"


def rules(out):
    return sorted(a["rule"] for a in out)


def test_quiet_day_files_nothing():
    out = fs.evaluate({"total_usage": 500, "balance": 40}, {"spent_usd": 1.2, "hours": 24},
                      1.0, T, TH)
    assert out == []


def test_day_over_ten():
    out = fs.evaluate({"total_usage": 500, "balance": 40}, {"spent_usd": 10.5, "hours": 24},
                      9.0, T, TH)
    assert rules(out) == ["day_over"]
    assert out[0]["fingerprint"] == f"finance:openrouter:day_over:{T}"


def test_spike_at_double_average_even_under_ten():
    out = fs.evaluate({"total_usage": 500, "balance": 40}, {"spent_usd": 4.0, "hours": 24},
                      2.0, T, TH)
    assert rules(out) == ["spike"] and "2.0x" in out[0]["title"]


def test_low_balance():
    out = fs.evaluate({"total_usage": 500, "balance": 7.5}, None, None, T, TH)
    assert rules(out) == ["low_balance"] and "$7.50" in out[0]["title"]


def test_unreadable_is_a_line_not_a_zero():
    out = fs.evaluate(None, None, None, T, TH)
    assert rules(out) == ["unreadable"]


def test_no_baseline_yet_only_balance_checks():
    assert fs.evaluate({"total_usage": 1, "balance": 50}, None, None, T, TH) == []


def test_multi_day_window_is_normalized_per_day():
    # 72h since the last snapshot, $24 spent = $8/day: under the $10 line.
    out = fs.evaluate({"total_usage": 1, "balance": 50}, {"spent_usd": 24.0, "hours": 72},
                      None, T, TH)
    assert out == []
    out = fs.evaluate({"total_usage": 1, "balance": 50}, {"spent_usd": 36.0, "hours": 72},
                      None, T, TH)
    assert rules(out) == ["day_over"] and "per day over the last 3.0 days" in out[0]["title"]


def test_run_files_and_snapshots(monkeypatch):
    import services.brief_items as bi
    import services.llm_ledger as ll
    filed, snaps = [], []
    monkeypatch.setattr(ll, "openrouter_usage", lambda: {"total_usage": 100.0, "balance": 5.0})
    monkeypatch.setattr(ll, "snapshot_provider", lambda p, t, b: snaps.append((p, t, b)))
    monkeypatch.setattr(bi, "add", lambda kind, title, **k: filed.append((kind, title)) or True)
    monkeypatch.setattr(fs, "_history", lambda total: ({"spent_usd": 12.0, "hours": 24.0}, 3.0))
    out = fs.run(commit=True)
    assert sorted(out["filed_new"]) == ["day_over", "low_balance", "spike"]
    assert all(k == "finance" for k, _ in filed)
    assert snaps == [("openrouter", 100.0, 5.0)]


def test_dry_run_writes_nothing(monkeypatch):
    import services.brief_items as bi
    import services.llm_ledger as ll
    monkeypatch.setattr(ll, "openrouter_usage", lambda: {"total_usage": 100.0, "balance": 50.0})
    monkeypatch.setattr(ll, "snapshot_provider", lambda *a: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(bi, "add", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(fs, "_history", lambda total: (None, None))
    assert fs.run(commit=False)["anomalies"] == []
