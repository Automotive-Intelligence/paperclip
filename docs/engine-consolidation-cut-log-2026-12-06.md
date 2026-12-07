# Engine consolidation cut log, 2026-12-06

Ordered by Michael via Mikey (AVO Team Principal). Disable or deregister only; no code deleted.

## Cut 1: persona crew deregistered (69 scheduler jobs)

Mechanism: `services/engine_cuts.apply_cuts` removes these ids from the scheduler at boot, right before `scheduler.start()`. Every function and admin route stays in place. To re-enable, set `PERSONA_CREW_ENABLED=1` on Railway.

Reason: revenue path paused since 2026-10-24, zero proven output, source of October's OpenRouter cost pile-up.

- `alex_daily_briefing`
- `atlas_daily_intel`
- `axiom_ceo_nightly`
- `brenda_revops_2h`
- `carlos_daily_retention`
- `chase_daily_content`
- `clint_build_daily`
- `cole_outbound_036`
- `cole_outbound_1036`
- `cole_outbound_1236`
- `cole_outbound_1436`
- `cole_outbound_1636`
- `cole_outbound_436`
- `cole_outbound_836`
- `debra_content_mon6am`
- `dek_daily_briefing`
- `hayes_revops_050`
- `hayes_revops_1050`
- `hayes_revops_1150`
- `hayes_revops_1250`
- `hayes_revops_1350`
- `hayes_revops_1450`
- `hayes_revops_1550`
- `hayes_revops_1650`
- `hayes_revops_1750`
- `hayes_revops_1850`
- `hayes_revops_450`
- `hayes_revops_850`
- `hayes_revops_950`
- `jennifer_daily_retention`
- `joshua_pitwall_2h`
- `marcus_prospecting_032`
- `marcus_prospecting_1032`
- `marcus_prospecting_1232`
- `marcus_prospecting_1432`
- `marcus_prospecting_1632`
- `marcus_prospecting_432`
- `marcus_prospecting_832`
- `marshall_weekly_brief`
- `michael_meta_daily_briefing`
- `persona_wake_daily`
- `persona_wake_every_4h`
- `persona_wake_hourly`
- `persona_wake_twice_daily`
- `phoenix_daily_delivery`
- `quinn_daily_cs`
- `randy_revops_4h`
- `reid_daily_intel`
- `ryan_data_prospecting_034`
- `ryan_data_prospecting_1034`
- `ryan_data_prospecting_1234`
- `ryan_data_prospecting_1434`
- `ryan_data_prospecting_1634`
- `ryan_data_prospecting_434`
- `ryan_data_prospecting_834`
- `sherry_design_daily`
- `sofia_daily_content`
- `sterling_web_daily`
- `sutton_daily_marketing`
- `tammy_community_6h`
- `tyler_prospecting_030`
- `tyler_prospecting_1030`
- `tyler_prospecting_1230`
- `tyler_prospecting_1430`
- `tyler_prospecting_1630`
- `tyler_prospecting_430`
- `tyler_prospecting_830`
- `wade_sponsors_mon9am`
- `zoe_daily_content`

Kept on purpose: `ape_persona_executor_tick` and `ape_post_snapshot_sweep` (the CEO Brief reads the APE digest queue), and `cto_daily_sweep` (Operations).

## Cut 2: Book'd out of the SDR Engine

- `sdr_daily_railway`: brand loop is now `("wd", "avi")` (was `("wd", "avi", "bookd")`).
- `sdr_first_touch_daily`: the `bookd` row is commented out of `services/sdr_first_touch._BRANDS`. It could never send anyway (motion flag False).

## Cut 3: Agent Empire off in Studio Social

- `studio_social_weekly`: `config/studio_social_brands.yaml` `agent_empire.enabled: false`.
- WD stays `social_mode: export` (manual outbox), per Michael's 2026-09-03 decision that Zernio costs money. NOT changed; it's his call.

## Cut 4: TP Daily deregistered (Decision 2, Michael, 2026-12-06)

- `tp_daily_railway`: removed at boot by `services/engine_cuts.ENGINE_CUTS`. The code stays. To re-enable, set `TP_DAILY_ENABLED=1`.
- Reason: all four Instantly keys (AIPG, Book'd, P&P, AvI) return HTTP 402, so it was blind on every brand while headlining "nothing is sending". The last real reading was 2026-08-21 (sent=285). If outbound returns on a new tool, rebuild the monitor against that tool.

## Live verification

- PR #327 (cuts 1 to 3) deployed 2026-12-06 20:27 CT. Boot log: `deregistered 69 persona jobs`, `Started 41 agent jobs`.

## Also in this change

- Stack inventory: a quiet week now commits a refreshed "Last verified against live" line instead of skipping.
- Studio Social: an `agent_driveway` entry was added HELD (`enabled: false`), with its blockers written inline.
- Accounting: finance sentinel spec at `docs/accounting/finance-sentinel-spec-2026-12-06.md`. Phase 1 (OpenRouter) was approved and built 2026-12-06 as `finance_sentinel_daily`; Phases 2 and 3 are spec only.


