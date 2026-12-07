# Finance Sentinel: ACCOUNTING's founding engine (spec, draft)

Status: Phase 1 (OpenRouter) APPROVED and BUILT 2026-12-06 (Michael, Decision 3): `services/finance_sentinel.py`, job `finance_sentinel_daily` at 6:45 AM CT. Approved thresholds: any day over $10, a day at 2x the 7-day average (no dollar floor), balance under $10. Phases 2 and 3 are SPEC ONLY; the subscription data source is still open. Asked for by Michael via Mikey (AVO Team Principal), 2026-12-06.

## What it does

Once a day, before the CEO Brief, it reads what we are being charged and writes **one line per anomaly** into the CEO Brief's "Needs you" ledger. When nothing is wrong, it writes nothing. It never pays, cancels, refunds, upgrades or retries anything. It only reads.

## Where it plugs in (all of this exists already)

| Piece | Existing code | Use |
|---|---|---|
| Output | `services/brief_items.add(kind, title, fingerprint=..., brand=..., detail=..., url=...)` | One row per anomaly. `kind="finance"`. The CEO Brief already renders open items. The fingerprint dedupes, so the same anomaly is never filed twice. |
| Clear | `brief_items.resolve(fingerprint)` | When a later run no longer sees the anomaly, it resolves the row. |
| OpenRouter | `llm_ledger.openrouter_usage()`, `snapshot_provider()`, `provider_delta()` | Daily usage delta and remaining balance. |
| Anthropic API (paperclip only) | `llm_ledger.window_totals(24)`, `month_to_date_total()` | Spend recorded by paperclip's own call sites. |
| Zernio | `llm_ledger.zernio_spend()` | Post count against the plan cap. |
| Schedule | APScheduler in `app.py` | `finance_sentinel_daily` at 6:45 AM CT, 15 minutes before the 7:00 Brief. |

New code: `services/finance_sentinel.py` (about 150 lines) and `config/finance_sentinel.yaml` (thresholds and the subscription list). Tests use fake providers and run with no network.

## Rules, in build order

**Phase 1: API spend, OpenRouter first** (the only part to build first)
1. OpenRouter day spike: the last 24h spend is more than 2x the trailing 7-day daily average AND more than $3. Example line: `OpenRouter $11.40 in 24h, 3.1x the 7-day average ($3.70/day)`.
2. OpenRouter month pace: month-to-date spend, projected to month end, passes the cap (`LLM_MONTHLY_CAP_USD`, $50 in PR #309; set in config).
3. OpenRouter low balance: under $10 of credit left. A drained key silently stops every engine; that is how the Slipstream blackout started.
4. Metering gap: OpenRouter usage moved but `llm_spend_ledger` recorded $0. Money is going out somewhere we don't instrument.
5. Zernio: posts this month are at 90% or more of the plan cap.

**Phase 2: subscription charges** (needs a read-only source; see Blockers)
6. New recurring charge: a vendor not on the known-subscriptions list in `config/finance_sentinel.yaml`.
7. Price change: a known subscription billed more than 10% above its listed amount.
8. Charge after cancel: a charge from a vendor marked cancelled (Instantly, Gojiberry, Explee and Polsia are already on record as cancelled or paused). Today the four Instantly keys return HTTP 402, so a cancelled vendor charging again is a real risk.

**Phase 3: failed payments**
9. A failed or declined payment on any AVO subscription, or an Instantly/Zernio/Vercel/Railway account showing a payment-required state (HTTP 402 counts). Example line: `Instantly: all 4 brand keys return 402 (payment required)`.

## Line format

`<vendor> [brand]: <what happened>, <number> (<baseline>)`. One sentence, no advice. The `detail` field holds the raw numbers and the URL of the billing page.

## Guardrails

- Read-only keys only. It never stores card data, and it never touches the Stripe write API.
- It never sends its own email. It writes into the Brief, which stays the ONE daily email to Michael.
- If a provider can't be read, that is one line too (`OpenRouter: usage unreadable (401)`), never a silent zero.
- Cost of running it: no LLM calls. Pure HTTP and SQL, about $0/day.

## Blockers (Michael's calls)

1. **Subscription source for phase 2.** There's no read-only feed of the card statement. Options: (a) a hand-kept list in the config, checked against vendor APIs where they exist, at $0; (b) read-only Stripe for the brands that bill through Stripe, which needs the Stripe connector authorized; (c) a bank or card feed, which is a new paid service and a new credential. Recommended: (a) now, (b) later.
2. **Credentials.** Phase 1 uses keys paperclip already has (OpenRouter, Zernio). Phase 2 and 3 need read-only keys for Vercel, Railway and Instantly billing. Per the standing rule, I won't create or fetch any new key without Michael's yes.
3. **Thresholds.** The $3 floor, 2x spike, $50 cap and $10 balance floor are starting numbers. Michael sets the real ones.

## Proof before enabling

Run phase 1 against the last 30 days of OpenRouter history (snapshots already exist). It must flag October's cost pile-up (186M tokens, +93%) on the days it happened and stay silent on quiet weeks. Then a 7-day shadow run that writes to a log only. The schedule goes on after that.
