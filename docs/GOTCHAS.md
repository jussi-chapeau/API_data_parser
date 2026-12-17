# Gotchas

Hard-won lessons. Read before changing sync transforms, financial fields, or dashboard metrics.

---

**Manual orders have no API fee breakdown.** `/manual-order` returns only `charge.charge`
(VAT-inclusive euro string) plus `paymentMethod`. Top-level `platformFee` / `serviceFee` are
null. Ops calculates partner payout and Apukuski margin by hand in Airtable. Do not
reverse-engineer fees from the total. Implemented in N8N Transform Orders →
`manual_data.total_incl_vat_*`. See `data/AWS_API_charge_object_bug_report.md`.

**Platform fees are excl. VAT; Airtable platform fee column is incl. VAT.** API `platformFee`
is net cents. Airtable "Alustamaksu (sis alv 25,5%)" ≈ API net × 1.255. Comparing without
normalizing looks like 100% mismatch.

**"Total gigs" ≠ "delivered gigs".** Total gigs for a month = count of rows from `/order` +
`/manual-order` with API date filter on **creation** (`created_at` in Supabase). Delivered
metrics use `order_state = DELIVERED`, `delivered_at`, or `first_schedule` — each gives
different numbers. Label dashboards explicitly.

**`/route` Lambda times out.** ~~`GET /production/route` returns 504 even for small date
windows.~~ **RESOLVED — verified 2026-09-23.** Measured: 1 day 1.1 s, 8 days 0.2 s, 30 days
0.2 s, no failures, 25 routes returned. The backend fixed it at some point without the fix
being noticed here, so this entry sat stale and the routes sync stayed written off.

**Its replacement gotcha is worse, because it is silent.** `/route` sends `internalCost` in
**EUROS** while `totalSales` is in **CENTS** — the only euro-unit field on the whole API.
`public.routes.internal_cost` was an `integer` column with no unit in its name sitting next
to cents, so `total_sales - internal_cost` was wrong by 100x, and the integer type rounded
the decimals away on top (2515.43 EUR stored as 2515). Fixed in migration 056: store
`internal_cost_cents`. The backend is renaming the field to `internalCostCents`, which has
NOT shipped; `scripts/sync_routes.py` reads both shapes and records which one it saw.
**FIXED UPSTREAM — verified 2026-12-15:** `/route` now sends `internalCostCents` (string
cents) and no `internalCost`. The residual trap was ours: the N8N *Routes Sync* workflow kept
reading the old name, got `undefined`, and wrote NULL into the route cost every night until it
was retired on 2026-12-15 (39 of 64 routes costless, 32 routes on `orders` never synced).
`scripts/sync_routes.py`, run by GitHub Actions, is now the only writer; it still accepts both
shapes and flags `internalCost_eur` as a regression. `totalSales` is deliberately not read — it
is a snapshot the backend does not recompute when orders join a route, so `total_sales_cents`
is written NULL.
**`/route` serves nothing dated before 2026-08-05** (measured 2026-12-15 across every 30-day
window from 2024-01-01 on: 0 routes until 2026-08-05, then 64). 32 route ids referenced by
`orders` (orders dated 2026-05-04..2026-08-05) therefore cannot be synced from here, and there is
no by-id fallback: `/route/{id}` → 403, `?routeId=` → 400 (allowed params are `start_date`,
`end_date`, `include` only). This is the backend index gap `docs/STATUS.md` tracks as
`backfill_route_gsi2pk.py` not confirmed in production — fix it there, not here. The sync's
default window starts 2026-05-01 so those routes land automatically once the backend does.

**`/ledger` needs `lookback=0`, and the only stop signal is `cursor: null`.** The default
`lookback=6` pulls six months of unpaid partner rows onto the first page and crosses API
Gateway's 29 s wall: `504 Endpoint request timed out`, and retrying the same call can never
help. Pass `lookback=0` (3–6 s for a month). While paging, a page can hold **0 orders with
`cursor` still set**, because orders whose rows were all filtered away are dropped from the page
but still counted in `orders_in_range` (December 2026: 222 in range, 189 returned; `limit=3`
gave 1 order). Stop only on `cursor: null`, de-duplicate by `order_id`. `totals` covers one
page, so a month's totals are valid only when the whole month fits one page (`limit=500`).
Also: `created_reason`, `created_from` and `meta` are **absent** (key missing) on most rows,
and `order_type` is `{en, fi}`, not `null`. `scripts/sync_ledger.py` does all of this and
checks its walk against `view=totals` per holder on every run.

**Non-numeric manual `charge.charge` values.** Some manual orders store rates or free text
(e.g. `"119e/h"`, `"119e/h + laatikot 3,20e/kpl"`). Parser must reject these for
`total_incl_vat_cents` but keep `raw_charge_total` in `manual_data`.

**Supabase service key placeholder in workflow JSON.** Committed workflows use
`SUPABASE_SERVICE_KEY`. Live N8N must have the real key injected — placeholder causes 401 on
every write. GitHub push protection blocks committing the real key.

**Duplicate N8N workflows caused lock contention.** Running duplicate Routes/Orders Hot syncs
simultaneously crashed Supabase (July 2026). Use canonical workflow IDs in
`N8N_WORKFLOW_IDS.md` only.

**Manual orders stay CONFIRMED in API.** Manual `/manual-order` rows often never show
`DELIVERED` state or delivery timestamps — do not expect manual orders in delivered-by-state
counts.

**`origin` is platform-order only.** Backoffice API adds top-level `origin` on `/order` rows
(e.g. `app`, `AVY#{id}`) from July 2026 onward. `/manual-order` has no `origin` field — store
null in Supabase for `is_manual=true`.

**Commission rate drift.** API `commissionRate` may not match Airtable settlement rate for
some partners (e.g. 0.25 vs 0.26). Settlement source of truth for rev-share is Airtable until
backend aligns rates.

**N8N date filter is on order creation, not execution.** Sync windows (`start_date` /
`end_date`) filter when the order was created, not `Toteutuspäivä` / `first_schedule`.

**`/order` silently omits unscheduled orders unless `includeUnscheduled=true` is passed.**
Offer/"schedule later" freight gigs (no `firstSchedule` yet, but real and paid — confirmed
via Paytrail) never appeared in any sync, at any date range, going back to project start.
Found 2026-08-08 after a daily gig-count mismatch (10 synced vs. 14 real for 2026-08-07).
Verified live: baseline vs. `includeUnscheduled=true` diff over 45 days found 96 hidden
orders, all with `firstSchedule: null`; other guessed param names all 400'd, so this one is
real and specific. Fixed in `orders-hot/warm/cool.json` + `backfill.json`; historical gap
backfilled via `scripts/backfill_unscheduled_orders.py`. Also partly explains
`docs/BACKOFFICE_API_ISSUES.md` #15's Huutokaupat.com "confirmed gap" — 9 of the 96 hidden
orders were Huutokaupat.com-tagged. Manual orders don't need this: `/manual-order` 400s if
you pass it.

**`$input.all().map()` in an HTTP Request node's body still runs once per item unless
`executeOnce: true` is set on the node — and each run re-sends the full array.** N8N HTTP
Request nodes execute once per input item by default; `$input.all()` inside the body
expression doesn't change that, it just means every one of those per-item executions
independently re-evaluates to the *same full array* and re-sends it. Caused a real
production incident 2026-08-12: `payments-stripe-daily`'s Upsert node (322 checkout
sessions, no `executeOnce`) fired ~90+ near-simultaneous duplicate full-array POSTs to
`payments_stripe` within a 30ms window, causing real Postgres lock contention
(`ShareLock` waits, `canceling statement due to statement timeout` in Supabase's own logs)
that cascaded into a full outage — Database/PostgREST/Auth/Storage all went unhealthy
(Cloudflare 522s), Realtime/Edge Functions stayed up since they don't depend on the same
synchronous Postgres path. `orders-hot/warm/cool.json` and `backfill.json` already had
`executeOnce: true` on their Upsert nodes from an earlier lesson — but it didn't carry
forward when the marketing-sync workflows were built 2026-08-06, so `ads-google-daily`,
`ads-meta-daily`, and `analytics-ga-daily` had been running the identical bug daily,
just at low enough volume to not visibly break anything until Stripe's larger batch hit
it. All 4 fixed same day. **Check `executeOnce: true` is set on every future Upsert/batch
node that uses `$input.all()` in its body — this is not optional, it's the difference
between one request and N duplicate ones.**

**Monitoring workflows share credentials with what they monitor — and had two more
independent bugs on top of that.** A Supabase key rotation (2026-08) silently broke every
workflow writing to Supabase, ~2 days of missing order/route/hub data, zero alerts. Three
separate, independently-broken things had to each be fixed before alerting actually worked
again (fixing only the key was not enough):
1. The stale key itself, baked into 8 workflows including `Supabase Health Check`/
   `Sync Error Handler`.
2. `Sync Error Handler`'s `callerPolicy` was `workflowsFromSameOwner` — it lives in Jussi's
   **personal** N8N project, while `Orders Hot/Warm/Cool Sync` etc. live in the shared
   **"Apukuski" team project**. The `errorWorkflow` link was correctly configured on the
   callers, but n8n silently refused the actual cross-project call every time. Likely broken
   since whenever the team project was set up — probably well before this specific incident.
   Fixed: `callerPolicy: 'any'`.
3. `Supabase Health Check`'s `Healthy?` IF node had `typeValidation: 'strict'`, which crashed
   on Supabase's ping response (likely an `error: null` field strict mode can't coerce)
   *before* ever reaching the Slack-alert node — unrelated to the key, would have blocked
   alerting even with a valid key. Fixed: `typeValidation: 'loose'` (n8n's own error message
   suggested this exact fix).

Crashes that happen before a workflow's Log Sync node produce no `sync_log` row at all —
check `GET /executions` via the N8N API (or the UI) for silent failures, don't trust
`sync_log`'s absence of `'failed'` rows to mean things are healthy. And don't assume a
monitoring/alerting workflow works just because it's *there* — verify it actually fires,
end to end, occasionally.

**Asuntosäätiö B2B deals are recorded as €0.** Manual orders where Asuntosäätiö sponsors a
tenant's move ("signing bonus", free of charge to the tenant) always show
`manual_data.total_incl_vat_eur = 0` in the source data — Asuntosäätiö pays Apukuski outside
the order record. `orders.is_asuntosaatio_gig` (`'Yes'`/`'No'`, added 2026-08-06) flags these
(mention of "Asuntosäätiö" anywhere in the order + recorded value = €0, manual orders only)
and overrides the value to the real flat rate: €400 excl. VAT / €502 incl. VAT
(`manual_data.total_excl_vat_eur` / `total_incl_vat_eur`). Original €0 preserved in
`manual_data.original_total_incl_vat_eur` for audit. Applied in N8N Transform Orders (all 4
order-sync workflows) going forward, backfilled for 24 existing rows. Don't sum
`total_incl_vat_eur` for revenue without knowing this override exists, or Asuntosäätiö
volume will look like €0 in reports.

**A `raw_payload` column storing a provider's response verbatim needs an explicit
allowlist, not "it's probably fine."** Paytrail's `GET /payments/{id}` includes a
`cardInfo` object (card BIN, last-4, country) that isn't obvious from the fields used
elsewhere in the sync — found 2026-08-13 storing verbatim in `payments_paytrail.raw_payload`
for 2 days before catching it, inconsistent with `payments_stripe`'s explicit sanitizer
built the same day it shipped. When a new provider integration's `raw_payload` is built,
check the *full* live response (not just the fields you plan to use) for card/PII-adjacent
data, and allowlist known-safe fields rather than denylisting known-bad ones — a denylist
only catches what you already knew to look for; an unexpected future field from the
provider passes through an allowlist as excluded by default, not included by default.

**The orders sync is upsert-only — deletions upstream never propagated.** For the project's
entire history there was no delete path: if Backoffice deleted an order, the row stayed in
Supabase forever, still counted in every downstream report and still holding customer street
addresses in `stops`. August 2026 overstated by 34 gigs / EUR 16,520 for exactly this reason.
Fixed 2026-09-02 with a detect→approve→delete pipeline (`docs/STATUS.md` workstream G), but
the general lesson outlives that specific incident: **an upsert-only sync silently diverges
from its source in one direction only, and that divergence is invisible to every check that
looks for missing rows rather than surplus ones.** Reconciliation has to compare both
directions. Note also that a phantom (deleted upstream) and a duplicate (still present
upstream) look similar in the data but have opposite fixes — deleting a duplicate here is
pointless, the hourly sync re-upserts it within the hour. See `BACKOFFICE_API_ISSUES.md` #17.

**Count comparisons hide single-row drift; compare ID sets.** `verify_sync_counts.py`
compared row counts per month and reported May 2026 as "off by 1" for three months. A
difference of 1 is indistinguishable from ordinary sync lag when all you have is two
integers, so nobody chased it — the row was genuinely missing the whole time. The ID-level
diff (`scripts/verify_order_parity.py`, 2026-09-03) names the specific `order_id` and the
direction, which turns "probably fine" into a row you can go fix. Related: reconciliation has
to run **both** directions. A sync that only looks for surplus rows will never notice absent
ones, and upsert-only pipelines drift in both directions for different reasons — deletions
upstream leave phantoms here, failed chunks leave gaps here.

**A sync reporting `success` proves nothing about the data — and `synced_at` can lie.** The
GA4 sync produced no new data from 2026-08-10 and nobody noticed for **five weeks**. Every
nightly run reported `success`, because it did exactly what it was told: it called
Supermetrics, got rows back for dates it already had, and upserted them. `synced_at` was
re-stamped to today on ~100 existing rows every night, while `MAX(date)` stayed frozen at
2026-08-10. The BI bot's staleness warning reads `MAX(synced_at)` — so the one alarm pointed
at this failure was **actively told everything was fine, for 35 days**. The same pattern hid
Meta going dark on 2026-09-02 (12 days of false freshness before it was found).

**Measure freshness as `MAX(date)` — how recent the DATA is — never `MAX(synced_at)` or job
exit status.** Both of those describe the job, not the data, and a job can succeed perfectly
while delivering nothing. `public.analytics_freshness` exposes both side by side
(`data_age_days` vs `false_freshness_days`) precisely so the gap stays visible, and the
`Data Freshness Watchdog` workflow alerts on the former. Generalises beyond marketing data:
any upsert-only pipeline with a `synced_at` column can fail this way.

**A vendor's staging table is not a system of record — copy it somewhere you own.** Windsor.ai
treats its destination tables as a rolling window IT manages: it deletes rows that fall outside
`Backfill data for`, replaces rows wholesale rather than merging, and will rewrite whatever
table a task points at. On 2026-09-16 two ad tasks were accidentally pointed at
`windsor.ga4_daily_totals` and a month of production GA4 data (08-17..09-15) vanished. It was
only recoverable because a snapshot had been taken that morning on a hunch — which is luck,
not a control.

Fixed with a durable layer (migration 022): `windsor.*` (volatile, vendor-owned) → `core.*`
(ours, **merge-only, never deleted**) → `public.*` views. Two properties make it work, and both
were tested empirically rather than assumed: **deletions do not propagate** (a row removed from
staging stays in core), and **NULLs never overwrite values** (`COALESCE(EXCLUDED.col, core.col)`,
so a narrowed field list cannot silently erase history — which nearly happened repeatedly while
configuring these tasks). Refreshed every 30 min by pg_cron.

Generalises: any time a third party writes directly into a table your reporting reads, their
mistakes become your outage instantly. Put a layer you control in between.

**Renaming a table silently repoints every view that reads it.** Postgres views store the OID
of the object they read, not its name — so `ALTER TABLE x RENAME TO x_legacy` rewrites every
dependent view to say `FROM x_legacy`. If you then create a new view called `x`, the dependents
keep reading the *old frozen table* and nothing errors.

Hit on 2026-09-16: cutting Google Ads over to Windsor renamed the legacy table and put a view
in its place, which silently switched `analytics_freshness` to monitoring the frozen legacy
table. It would have reported the same `data_through` forever and never alerted — a monitor
quietly watching the wrong object, which is worse than no monitor because it reports healthy.
The only symptom was a one-day discrepancy between what freshness reported and what the view
actually contained.

**After any rename-and-replace-with-a-view, recreate every dependent view** and check
`pg_get_viewdef()` to confirm what it really references. Grep for the `_legacy` suffix in view
definitions as a quick tell.

**In a UNION ALL of two sources, bound BOTH halves — a filter on one side is a coincidence,
not a boundary.** Every contract view here is `legacy WHERE date <= B` UNION ALL `core`. The
legacy half was bounded and the core half was not, which was accidentally safe only while the
core table happened to start after B. It stopped being safe the moment core accumulated
earlier history than the vendor's staging table originally had — and the durable-copy layer
exists precisely so core's range CAN grow independently.

Result on 2026-09-16: 93 duplicated dates in `analytics_ga_daily_totals` and 98 duplicated
keys in `ads_meta_placement_daily`, live, double-counting every SUM over the affected range.
Spotted because Meta's 2026-03-31 spend read €72.02 against a true €36.01 — exactly doubled.

Always write both sides (`legacy WHERE date <= B` / `core WHERE date >= B+1`), and assert
zero duplicates on the natural key after any change to either side's range.

**Verifying a view migration on names and row counts is not enough — check TYPES.** Cutting the
marketing feeds over to Windsor preserved every column name, order and row count, and all of
that verified clean. Five columns still silently widened from `integer` to `numeric`, because
the Windsor staging tables are numeric throughout and a `UNION ALL` resolves to the wider type.
That broke casting code in apukuski-bi-chatbot, and **no amount of freshness monitoring could
have caught it** — the data was perfectly fresh; only the shape changed.

Two traps inside the fix. `CREATE OR REPLACE VIEW` **cannot change a column's type**
("cannot change data type of view column") — the view must be dropped and recreated, along with
anything depending on it, which is best done as one multi-statement call so readers never see a
missing view. And where the legacy half aggregates, `SUM(integer)` returns `bigint`, so **both**
halves need casting; fixing only the new side leaves the type wrong while looking fixed.

`public.schema_contract_drift` now compares every contract view against a frozen record of
name, ordinal position and type (`core.schema_contract`). Empty means the contract holds; any
row is a break a consumer will hit. Check it after any view change — and update the frozen
contract only when a change is intended and agreed, never to silence drift.

**Every `scripts/` Python runs once unless an Action schedules it; check `synced_at` before
trusting a table.** `scripts/sync_airtable_feedback.py` filled `core.feedback` on 2026-09-22 and
was never scheduled. The table looked healthy (1,345 rows, clean dates) while Airtable kept
receiving responses: 78 were missing by 2026-12-17, and the BI chatbot answered from a table that
had stopped three months earlier. Nothing failed, so nothing alerted. Before reading any table as
current, look at `max(synced_at)` (or the newest source date) and find the
`.github/workflows/*.yml` or N8N schedule that writes it. If neither exists, it is a snapshot.
Feedback is now daily from `.github/workflows/feedback-sync.yml`.
