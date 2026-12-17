# GDPR review — api_data_parser

**Purpose:** track where this service touches personal data and where it could leave the EU
or be copied outside its intended store. Living document — see `CLAUDE.md` for when to
update it.

**Owner:** Jussi. **Last full review:** 2026-09-21.

---

## How this repo differs from apukuski-bi-chatbot's review

That repo's central question is *"does personal data end up in a prompt sent to a model
API."* **This repo has no LLM in it at all** — it is an N8N/Python sync pipeline between the
Backoffice API and Supabase. Nothing here calls a model provider, so the data-residency
question that dominates the BI review does not arise in the same form.

The risk here is different and simpler: **this pipeline is the thing that copies personal
data into Supabase in the first place, and (since 2026-09-02) the thing that deletes it.**
So the questions that matter are: what gets copied, what gets retained, and does deletion
actually delete.

---

## Data flow map — what this pipeline moves

| Source → destination | Personal data present | Status |
|---|---|---|
| Backoffice `/order`, `/manual-order` → `orders` | `stops` — **since 2026-09-21 a structured array, not a flat string** (platform orders, 8,404 of 8,404; manual orders are still flat text, 4,733 rows — measured 2026-11-17): per-stop street address, **apartment number**, lat/long coordinates, and on some orders **contact name and phone**. Also `manual_data.customer` (name/email/phone), `review` (free text), `userId` | 🟡 Synced in full — see Open issues #1 and #5 |
| Backoffice `/hub`, `/route` → `hubs`, `routes` | None (hub/partner reference data). `routes` re-verified 2026-12-15 against the live response: route id, service date, hub id, partner trade name, order ids, cost in cents — no customer fields. Since 2026-12-15 written by GitHub Actions (`scripts/sync_routes.py`), not N8N | ✅ Not a concern |
| Stripe → `payments_stripe` | **None** — `raw_payload` allowlisted at sync time; no cardholder/customer name/email/address | ✅ Verified live 2026-08-12/13 |
| Paytrail → `payments_paytrail` | **None now** — was storing `cardInfo` (BIN, last-4, country) verbatim until 2026-08-13; fixed with an allowlist and existing rows cleaned | ✅ Fixed + verified 2026-08-13 |
| ~~Supermetrics~~ → `ads_*`, `analytics_ga_*` | Aggregate only | ⚪ Being retired — GA4 leg switched off 2026-09-14, ads legs pending |
| **Windsor.ai** → `windsor.*` → `analytics_ga_daily_totals` view | **None** — verified live 2026-09-14, every column is a day-level aggregate (`sessions`, `totalusers`, `newusers`, `screen_page_views`, `bounce_rate`, `conversions`, `conversions_purchase`). No user ids, no client ids, no individual-level rows. | ✅ New sub-processor, see below |
| `orders` → **deletion backups** (`backups/deleted_orders/*.json`) | Full order rows, **including `stops`** | 🟡 See "Deletion backups" below — the reason this file exists |
| **Airtable `Palautteet`** → `core.feedback` → `public.customer_feedback` | **Email deliberately NOT synced** — `Sähköposti` holds a real address on 1,342 of 1,344 source records and is dropped at ingest by an allowlist. Free-text comments ARE synced, scrubbed for emails/phones/addresses/IBANs. Measured before deciding: across 1,339 staff comments, 0 emails, 0 phones, 0 addresses, 2 personal names. Live sync applied 1 redaction across 1,344 rows. No order key exists on the source, so this cannot be joined to `orders`. **Scheduled daily from 2026-12-17** (`.github/workflows/feedback-sync.yml`, records modified in the last 7 days, same allowlist and scrubber); before that it had run once by hand. Measured 2026-12-17 in a dry run: 78 new source records since the first sync, 0 redactions among them, email check clean. | ✅ New source 2026-09-22; daily from 2026-12-17 |
| **Statistics Finland (Paavo WFS)** → `geo.paavo_area` | **None** — open public statistics about postcode *areas*, never about people. Verified against the live 2026 layer: every column is an area-level aggregate, and Statistics Finland itself withholds figures for areas too small to publish (91 of 3,018 areas). No inbound personal data; nothing about Apukuski is sent outward — the WFS request carries no customer data, only a layer name. | ✅ New source 2026-09-21 |
| `orders` → **`board.orders` view** → **Board dashboard** (`apukuski-dash-nexus` edge function `aws-master-data`) as login role `board_readonly` | **No customer identity.** Order id (pseudonymous: links back to a person only via the Backoffice), order state/type/origin, first schedule date, price incl. VAT, review **rating** (1–5, comment never leaves `orders`; 90 orders), hub id, partner **trade name** (91 values — subcontractors, not customers; some are sole traders trading under a personal name, e.g. a first name, so this is *worker* data), and **pickup city** derived inside the database from the address (11,873 orders, 262 cities, **157 of them with ≤ 2 orders** — village-level, a quasi-identifier when combined with date). No addresses, postcodes, customer name/email/phone, `user_id` or review text. The view stores nothing; erasure in `orders` takes effect at once. | 🟡 Migration 060 **applied 2026-12-17**; role NOLOGIN until the password is set by hand and handed to the Board's secrets; the edge function still reads with `service_role` until then (#11) |
| **Backoffice `/ledger`** → `core.ledger_orders`, `core.ledger_rows` → `public.ledger_order_economics`, `core.partners` (hourly, `scripts/sync_ledger.py` from a GitHub Action) | **No customer identity.** Order id (pseudonymous), execution time, hub/organization ids, partner **trade name** (worker data where a sole trader trades under a personal name, as in the Board row), money in cents excl./incl. VAT, settlement status. **Deliberately not stored, verified on the live December 2026 response (189 orders, 975 rows):** the order's `sk` (`USER#{customerId}`, a customer key, on 189/189 orders), the `invoice` record, the rows' `notes`/`edits` free text (175 edits; staff commentary about partners and customers), `meta`. The sync copies an allowlist of named fields, and `tests/test_sync_ledger.py` asserts the payload carries none of those keys. Readers: `service_role` (writer, via a SECURITY DEFINER RPC), `bi_chatbot_readonly` (SELECT on the view and, by explicit grant in migration 062, on the three `core` objects -- the assumption that 022's default privileges would cover them was measured false on 2026-12-17). | ✅ New source 2026-12-17; migrations 061 and 062 **applied 2026-12-17**, first sync 2026-11 + 2026-12 written the same day |

---

## Deletion backups — location, access, retention

`scripts/delete_approved_orders.py` hard-deletes phantom orders (rows Backoffice already
deleted; see `docs/STATUS.md` workstream G). Because that is irreversible, it writes the full
rows to a JSON backup first. **Those rows contain customer street addresses, so the backup is
a fresh copy of exactly the personal data the deletion is meant to erase.** Erasure is not
complete when the row merely leaves `orders`. Raised by the BI repo
(`apukuski-bi-chatbot/docs/GDPR_REVIEW.md` issue #8); defined here as requested.

| | |
|---|---|
| **Where** | `backups/deleted_orders/` in this repo's working tree. Overridable with `ORDER_DELETE_BACKUP_DIR`. **Not** the CWD — it previously defaulted there, which is the repo root and was committable. |
| **Git** | `backups/` and `deleted_orders_backup_*.json` are both in `.gitignore` (added 2026-09-02, verified a stray file in the repo root is ignored). These must never reach GitHub. |
| **Who can read** | Whoever holds the machine/account that runs the script — today, Jussi's laptop. Files are written `0600` and the directory `0700`, so not other local users. Not synced anywhere, not uploaded, not in git. |
| **How long** | **30 days**, then automatically deleted. Configurable via `ORDER_DELETE_BACKUP_RETENTION_DAYS`. |
| **Enforced by** | `prune_old_backups()`, which runs **on every invocation** of the delete script rather than on a separate schedule — so retention cannot silently lapse because a cleanup job was never wired up. Tested (`tests/test_delete_approved_orders.py`). |
| **Why 30 days** | Long enough to notice and reverse a wrong deletion (the realistic failure mode is someone spotting a bad month-end number), short enough that it is not a standing archive. If a restore has not been needed in a month, the backup's purpose has expired and it becomes pure liability. |

**Known limitation, stated plainly:** retention is enforced only when the script runs. If it
is never invoked again, the last backup sits until someone runs it or deletes the directory
by hand. A time-based cleanup independent of the script would close that gap — not built,
because the script is currently the only thing that creates these files and it is expected to
run whenever deletions are approved.

---

## New sub-processor: Windsor.ai (2026-09-14)

Windsor.ai replaces Supermetrics as the connector between GA4/ad platforms and Supabase. It
reads from Google/Meta/GA4 on our behalf and writes into the `windsor` schema.

**What it moves:** day-level aggregates only — verified against the live table, not inferred
from column names. No individual-level data reaches Supabase through it today.

**Two things to note, neither blocking:**
- **It is a new processor in the chain** and holds credentials to our GA4 and (soon) ad
  accounts. That is a vendor/DPA question rather than a pipeline one, but it belongs on the
  record: if Supermetrics had a DPA in place, Windsor needs the equivalent before it is the
  only route.
- **Planned expansion changes the picture slightly.** `analytics_ga_daily_geo` carries
  `city`/`region`/`country`. That is coarse and GA4-thresholded (small cities are suppressed
  by GA4 itself), so it stays aggregate — but when that feed is added, re-check that Windsor
  is not passing through a finer geo grain than the legacy feed did.

**Access:** `windsor_writer` can create and write **only inside the `windsor` schema** — it
cannot see `orders` or anything else in `public`. Confirmed by the grant setup in the
handover doc.

**Housekeeping:** the Windsor API key appeared in screenshots shared 2026-09-14. **Rotated
2026-09-16** — the exposed key is no longer valid.

## Open issues

### 🟡 #1 — `orders` retains full customer addresses indefinitely
`stops` (street addresses), `manual_data.customer` (name/email/phone) and `review` (free
text) are synced verbatim from Backoffice and kept for the life of the row. There is no
retention policy on `orders` at all — the table goes back to 2024-01.

This is not new and not caused by the deletion work, but it is the largest PII surface in
this repo and should have a defined retention position rather than an implicit "forever".
Needs a business/compliance decision, not a code change: how long does Apukuski need
order-level address history, and is anonymising older rows (keeping city/postcode, dropping
street) acceptable for the reporting that depends on it?

### 🟡 #2 — Deletion is gated on human approval, so erasure is not automatic
Phantom rows (deleted upstream, still here) are proposed by `orders-reconcile` and only
removed after a human approves. That gate is deliberate — it is what prevents a flaky API
from triggering mass deletion. But it means the window between "Backoffice deleted it" and
"we deleted it" is unbounded if nobody reviews the queue. **34 candidates have been pending
since 2026-09-02.** Worth an SLA on reviewing the queue, or the storage-limitation gap the
pipeline was built to close stays open in practice.

### ⚪ #3 — Backoffice `userId` now synced
`/order` began returning a real `userId` (confirmed 2026-08-24). It is a pseudonymous
identifier, not directly identifying, but it is the join key that would make customer-level
profiling possible. Tracking only; no action needed unless it starts being used that way.

### 🟡 #5 — `orders.stops` gained contact name, phone and apartment number (2026-09-21)
The Backoffice API changed `/order`'s `stops` from a flat address string to a structured array
around 2026-08. Because the scheduled syncs only touch a rolling 45-day window, ~6,300 older
orders were still holding the truncated string. `scripts/repair_stops_structure.py` refreshed
them from the API so that customer-area segmentation had coordinates to work with.

**That repair widened what Supabase holds.** Counted against the live table afterwards:

| Now present in `orders.stops` | Orders |
|---|---:|
| apartment number | 5,854 |
| phone number | 2,156 |
| contact name | 2,121 |
| email | 1 |

Roughly 2,100 orders gained a contact name and phone that were **not previously in Supabase at
all**. Street address + apartment + a moving date identifies a specific dwelling and household —
issue #9 in the BI repo's review already rates an address plus a moving date as higher-risk than
a customer name, and this makes that more true, not less.

**Nothing in this repo reads name or phone from `stops`.** The segmentation needs `address`,
`location` and `apartment` only. An allowlist sanitiser at sync time — the pattern already used
for `payments_stripe` and `payments_paytrail`, where an unexpected future field is excluded by
default — would strip name/phone/email and leave the pipeline fully functional with materially
less personal data retained.

**Decision 2026-09-21 (Jussi): left as-is for now**, recorded here rather than actioned. Revisit
if the retention question in #1 is taken up, since the two are the same decision at different
scopes.

**Update, same day — largely resolved for the BI consumer, not at source.**
`public.orders_reporting` (migration 043) removes `stops` from `bi_chatbot_readonly`'s reach
entirely, replacing it with a derived `housing_type` label. The BI repo's only live use of
`stops` was a housing-type regex, so serving the label costs them nothing (0 mismatches across
12,095 orders) and removes street addresses, apartment numbers, contact names and phone numbers
from that service. The same view redacts `manual_data`'s `customer`, `additionalInfo` and
`raw_charge_total` — **4,462 names, 3,613 emails, 4,036 phone numbers** that the BI repo had been
blocking in application code only. The data still sits in `orders` itself, so this narrows
exposure rather than closing #1.

### 🟢 #6 — Live Backoffice API key committed to a PUBLIC GitHub repo (found 2026-09-22, closed 2026-12-17)
**Closed 2026-12-17.** The key was rotated into five per-consumer keys, and the live N8N
workflows were updated through the N8N API the same day (not re-imported from these files).
The old key is being disabled by Joonas. Nine of the ten files are scrubbed: the four scripts
read `BACKOFFICE_API_KEY` from the environment and exit with an error if it is unset, and the
workflow JSONs carry the placeholder string `BACKOFFICE_API_KEY`, injected in the N8N UI at
import, the same convention as `SUPABASE_SERVICE_KEY`. The tenth, `routes-sync.json`, is being
deleted by a separate player. **Git history still holds the old value.** It was not rewritten
(Jussi's decision); once the old key is disabled, that copy authenticates nothing. **Still
open:** step 3's pre-commit/CI check. Nothing yet stops the next literal key being committed.

Original finding, kept for the record. `oz6Dcg…Mdi4`, then the live value of
`BACKOFFICE_API_KEY`, was hardcoded in **ten tracked files**:

| | |
|---|---|
| Scripts | `backfill_order_origin.py:24`, `reconcile_airtable_financials.py:29`, `verify_sync_counts.py:30`, `backfill_missing_months.py:38` |
| Workflows | `orders-cool.json`, `orders-warm.json`, `backfill.json`, ~~`routes-sync.json`~~ (file removed 2026-12-15 — the value stays in git history), `reference-sync.json`, `paytrail-payment-callback-tracking.json` |

Present since commit `ecfad66`. **`jussi-chapeau/API_data_parser` is PUBLIC** (confirmed via
`gh repo view`, 2026-09-22).

**Why this belongs in a GDPR file and not only a security note:** the key is not a nuisance
credential. It authenticates `/order` and `/manual-order`, which return customer street
addresses, apartment numbers, contact names and phone numbers for every order in the business.
Anyone who has read this repository can retrieve the full order book. Under Art. 32 this is a
failure of "appropriate technical measures", and if exploited it is a reportable breach — the
32-hour clock would start from the moment misuse were detected, not from today.

**This also directly violates `CLAUDE.md`**, which requires workflow JSON to carry the
`SUPABASE_SERVICE_KEY`-style placeholder and injects secrets at import time, and states plainly:
*"Never put secrets in files — including docs, workflow JSON committed to git, or chat."* The
placeholder discipline was applied to the Supabase key and not to this one.

**What actually fixes it, in order:**
1. **Rotate the key in AWS.** Scrubbing the files does not help: the value is in git history and
   in every fork and clone. Until it is rotated it stays valid.
2. Update `.env` and the N8N credential.
3. Replace all ten occurrences with an env lookup / placeholder, and add a pre-commit or CI
   check so the next one fails loudly rather than shipping.

Steps 1–3 done 2026-12-17 except the pre-commit/CI check (see the closing note above).

### 🟡 #7 — Our own repair snapshot was BI-readable (found and closed 2026-09-22)
`scripts/repair_stops_structure.py` wrote `public.orders_stops_backup_20260921` before the
2026-09-21 repair — in-database rather than to a file, deliberately, because `stops` is PII and
a file would be a second copy outside the trust boundary. That reasoning held. What was missed:
**creating any table in `public` inherits Supabase's default privileges**, so the snapshot was
immediately readable by `bi_chatbot_readonly`, `anon` and `authenticated`.

Measured before revoking: 12,298 rows, 11,798 carrying stops text, containing **612 phone
numbers, 9,738 address-like strings and 8 email addresses**.

**This defeated migration 043 completely.** That migration removed `stops` from the BI
consumer's reach and served a `housing_type` label instead — while a verbatim copy of the same
column sat one table away, ungated. The pending revoke on `public.orders` (migration 044) would
not have helped either.

Revoked from every BI and PostgREST role in **migration 052**; only `postgres`/`service_role`
retain access. **The snapshot itself is retained** — the repair is one day old and a rollback
window is reasonable — but it is a fresh copy of exactly the data issue #1 is about and should
be dropped once the repair is trusted. Deleting it is the owner's call, not this repo's.

**Third occurrence of the same trapdoor** (033 for `windsor`/`core`, 043 for the reporting view,
052 here). Every new object in `public` reopens it. A standing assertion — "no BI or PostgREST
role may hold SELECT outside an allowlist" — would catch the next one; remembering has now
failed three times.

### ⚪ #8 — Other `public` tables readable by the BI role may hold personal data
Noted while auditing #7, not investigated and **not actioned** — these belong to other
workstreams: `leads`, `prospects`, `whatsapp_messages`, `orders_delete_candidates` are all
SELECT-able by `bi_chatbot_readonly`. `whatsapp_messages` in particular sounds like message
content. Worth the same column-level review `orders` received in migration 043.

### 🔴 #9 — `anon` can read AND write personal data in `public` (found 2026-12-17)
Measured live with `has_table_privilege('anon', …)` over every `public` relation, prompted by
the BI chatbot's portal audit. The anon key is public by design: it sits in the browser bundles
of the Lovable BI portal and the Board app. Tables **without RLS** where anon holds SELECT,
INSERT, UPDATE and DELETE through `public`'s default ACL:
- `whatsapp_messages` (34,523 rows: `customer_phone`, `customer_name`, `message_text`, media
  flags) and `partner_whatsapp_messages` (42: `partner_phone`, `partner_name`, `message_text`) —
  written by the WhatsApp bot Veera, read by ASPA; **customer chat content readable and
  deletable by anyone holding the anon key**;
- `wa_report_log`, `partner_wa_report_log`, `wa_locks` — raw phone numbers;
- `payments_paytrail` (`raw_payload` with card BIN/last-4, see the Paytrail finding),
  `payments_stripe` (`raw_payload`);
- `faqs`, `b2b_memory`, five `*_legacy` analytics tables — no personal data, but anon-writable.
Tables **with RLS and a `FOR ALL … USING (true)` policy for `public`** (so anon has full
read/write): `leads` (18 rows: `contact_name`, `contact_email`, `contact_phone`, `address`),
`prospects` (65: `contact_name`, `contact_phone`, `contact_email`, `person_summary`,
`ai_draft`), `projects`, `target_groups` — the B2B prospecting tool's tables; the policy names
("anon all leads") say a browser app writes them with the anon key.
Also anon-readable, no personal data: `ads_*`, `analytics_*`, `city_sizing_*`,
`finland_benchmark_segments` views/tables (the portal's intended reads), and the view
`orders_delete_approvals_current` (order ids and approver names).
Every table **with RLS and no anon policy** (`orders`, `hubs`, `sync_log`, `research_*`,
`orders_delete_*`, …) returns zero rows to anon — not exposed.
**Why it happened:** `public`'s default privileges grant anon/authenticated full DML on every
new table (the trapdoor migration 060 describes); RLS was never enabled on the WhatsApp,
payments and WA-log tables, and the prospecting tool chose an open policy.
**Not actioned here — Jussi informed 2026-12-17.** Revoking breaks whichever app writes with
the anon key (Veera? the prospecting tool?), so the order is: identify the writer of each
table, give it a dedicated role or `service_role`, then `REVOKE ALL … FROM anon, authenticated`
and enable RLS. Target: decision by 2026-12-19, revoke within the week.

### 🔴 #10 — Partner Portal edge function returns raw Airtable records with customer PII to the browser (found 2026-12-17)
The Board app (`apukuski-dash-nexus`, `src/integrations/partnerPortal/api.ts` and the edge
function `investor-metrics`) calls `get-aggregated-monthly-data` on a **different Supabase
project** (`xhxueewawvdquypuwdms`, "Partner Portal", not under this account's Management API
token) with that project's anon key embedded in the browser bundle. The function answers
`401` without a key and, with the public anon key, returns Airtable *Tilitykset / Laskutukset*
records whole (`raw_fields: f`, kept per record and stored in the Board's own `raw_fields`
column). That Airtable table carries `Nimi`, `Puhelinnumero`, `Sähköposti` per settlement row
(field list checked 2026-12-15). Checked from the code and the field list, no records
downloaded. **A public endpoint serving customer name, phone and email.** Owner unknown to
this repo — Jussi to identify (Arttu's Partner Portal?). Fix on their side: require a real
user JWT or a server-side secret, and return only the aggregate fields the Board uses
(`month`, `toteutunut_myynti`, `palvelumaksu`, `apukuskin_tuotto`, `alustamaksu`). On the
Board's side: stop storing `raw_fields`. The 2026-12-15 Board decision already moves gig and
revenue counts off Airtable onto the BI bot's board feed, which removes this call entirely.

### 🟡 #11 — `service_role` key held by the Lovable portal; rotation plan (2026-12-17)
The Board app's edge function `aws-master-data` reads `orders`, `hubs`, `routes`, `sync_log`
from this project with the `service_role` key (secret `AWS_SUPABASE_SERVICE_KEY`), which
bypasses RLS everywhere. Migration 060 (`board_readonly`, merged 2026-12-15) was built for
exactly this and was **applied 2026-12-17** (role NOLOGIN until the password is set by hand). Known holders of the `service_role` key, by key NAME,
2026-12-17: this repo's `.env` and GitHub Actions secret `SUPABASE_SERVICE_KEY`
(`ledger-sync.yml`; `routes-sync.yml` once merged); N8N Cloud — the credential used by 16
workflow JSONs in `n8n-workflows/`; Lovable (`AWS_SUPABASE_SERVICE_KEY`, being removed by the
portal); the market-research enrichment project's `.env` (`SUPABASE_SERVICE_ROLE_KEY`, points
at this project); `agent_runner/seed_data.py` reads a `SUPABASE_SERVICE_KEY` (project unknown).
The BI chatbot does **not** hold it (connects as `bi_chatbot_readonly`). Railway/production
env of other services cannot be inventoried from this repo. **Plan:** (1) apply 060, set
`board_readonly`'s password by hand, hand it to the portal — by 2026-12-19; (2) portal
confirms `AWS_SUPABASE_SERVICE_KEY` is unreferenced; (3) rotate `service_role` in the Supabase
dashboard and update GitHub secret, N8N credential, local `.env` files the same hour — target
week of 2026-12-22, outside N8N's hourly order sync window; (4) `sync_log` shows every N8N
workflow succeeding within the next cycle.

### ✅ #12 — `core.customer_contact`: a live customer-email table whose migration never reached this branch (found and closed 2026-12-17)
Found when the `audience-emails` player was dropped. On 2026-10-15 that player applied its
migration 059 to production and ran its sync once; the branch was never committed or merged,
so this repo carried no record of the table. Measured live 2026-12-17: **3,010 rows, 2,640
distinct customer emails** (sources `stripe` 2026-01-09 onwards and `manual`), last written
2026-10-15, never touched since. No reader: `anon`, `authenticated`, `service_role`,
`bi_chatbot_readonly`, `board_readonly` and `lovable_portal_readonly` all lack SELECT; the
only path is the three `public` RPCs the migration created (`audience_emails`,
`upsert_customer_contact`, `refresh_manual_customer_contact`). The audiences it produced
were imported into Attio by hand in October. **Purpose gone:** the Backoffice now serves
customer email with marketing consent through `POST /customer/export`, consumed by the
marketing bot, so this copy has no consumer and no erasure path. **Closed the same evening:** Jussi
decided to drop it; migration 064 dropped the table and the three RPCs, no backup, verified
(0 tables, 0 RPCs left). The player's files, saved outside git at
`~/apukuski_exports/audience-emails-player-2026-10-15/`, can be deleted too.

### ⚪ #4 — Infrastructure regions
Supabase is confirmed **EU (Frankfurt, eu-central-1)** — seen directly in the project
dashboard 2026-08-12. N8N Cloud's processing region and the Backoffice API's own hosting are
not confirmed from this repo. Not asserting they are non-EU; just that this document cannot
confirm them.

---

## Mitigations already in place

- **`payments_stripe` allowlist** (2026-08-12): `raw_payload` is built from an explicit
  allowlist of transactional fields; customer email/name/address never enter Supabase.
- **`payments_paytrail` allowlist** (2026-08-13): same approach, added after finding
  `cardInfo` (BIN/last-4/country) being stored verbatim. Allowlist, not denylist —
  an unexpected future field from the provider is excluded by default. Existing rows cleaned.
- **Deletion pipeline** (2026-09-02): gives the system a delete path at all, closing the case
  where data the controller had already erased survived here indefinitely.
- **Backup retention** (2026-09-02): location, permissions, gitignore and a 30-day enforced
  window, as documented above.

---

## When to update this file

Update whenever a change:
1. Adds, removes or changes a data source this pipeline reads from or writes to.
2. Changes which fields are synced — especially anything added to a `raw_payload` or other
   verbatim-copy column.
3. Adds or changes a deletion, retention, anonymisation or backup mechanism.
4. Resolves or newly discovers an item in "Open issues".

Verify against live data before writing anything down here — a column name does not tell you
what it contains. Every claim in this file was checked against the real database or a live
API response on the date given.

---

## Review log

- **2026-12-15** — **`routes` writer moved from N8N to GitHub Actions** (`.github/workflows/
  routes-sync.yml` running `scripts/sync_routes.py`; N8N *Routes Sync* retired, its JSON removed).
  Checked against the live `/route` response before writing this: the fields are route id,
  service date, hub id, partner trade name, order ids, warehouse order ids and a cost in cents —
  no customer name, address or contact, so the "Not a concern" row above still holds. Three
  points for the record:
  - **Credentials now also live in GitHub Actions secrets** (`BACKOFFICE_API_URL`,
    `BACKOFFICE_API_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`): a new place the Backoffice key
    and the Supabase service-role key are held. The workflow runs on `schedule` and
    `workflow_dispatch` only — never `pull_request` — because the repo is public and a fork PR
    must not see them. The Supabase key is service-role, so it can read `orders`; the Action
    uses it only to upsert `routes` and insert `sync_log`, and that is reviewable in one file.
  - **Issue #6 shrinks by one file, not in substance:** removing `routes-sync.json` takes one
    of the ten hardcoded copies of the live `BACKOFFICE_API_KEY` out of the tree, but the value
    remains in git history and in the other nine files. Rotation is still the fix.
  - **Fewer fields, not more:** `total_sales_cents` is now written NULL (stale snapshot, not
    personal data). Nothing new is copied. `sync_log` gains `started_at`, which it always had a
    column for.
- **2026-08-12/13** — `payments_stripe` verified PII-free before being documented as safe;
  `payments_paytrail` found storing `cardInfo` verbatim during a cross-repo review, fixed
  with an allowlist and existing rows cleaned.
- **2026-09-02** — First GDPR review file for this repo, created at the BI repo's request
  (their issue #8) to define deletion-backup handling. Defined location/access/retention and
  implemented enforced pruning. Found and fixed along the way: **backups defaulted to the
  repo root and were not gitignored** — a stray backup containing customer addresses was
  committable. Also documented Open issue #1 (no retention policy on `orders` at all), which
  is larger than the backup question that prompted this file.
- **2026-09-14** — Windsor.ai added as a data source (GA4 leg), replacing Supermetrics.
  Verified against the live `windsor.ga4_daily_totals` table that it carries no
  individual-level data before recording it as safe. Supermetrics GA4 workflow deactivated.
  Also added `analytics_freshness` + a watchdog: unrelated to PII, but it closes a monitoring
  gap that let a data feed sit broken for five weeks unnoticed.
- **2026-09-16** — Windsor migration completed for GA4 (totals/source/geo), Google Ads and
  Meta; all three Supermetrics workflows deactivated. Added a durable `core` layer between
  the vendor's staging tables and reporting, after a misconfigured vendor task deleted a
  month of production data. Windsor API key (exposed in screenshots 09-14) rotated.
  No change to what personal data is carried: all feeds remain day-level aggregates, with
  geography at city/country grain — `region` was dropped, so the new feed is slightly
  *coarser* than the Supermetrics one it replaces.
- **2026-09-21** — Customer-area segmentation, stage 1. Added **Statistics Finland (Paavo)** as
  a reference data source (migration 036, `scripts/load_paavo.py`): 3,018 postcode areas with
  geometry and area-level statistics. Carries no personal data in either direction, and sends
  nothing about Apukuski outward. Loaded into a **new `geo` schema deliberately kept outside
  `core`**, because migration 022's `ALTER DEFAULT PRIVILEGES` would otherwise grant the BI
  consumer SELECT on any new `core` table automatically — verified after loading that `geo` has
  no grants beyond `postgres`.
  Also recorded, not fixed: **Open issue #5**, the contact name/phone/apartment that entered
  `orders.stops` via the 2026-09-21 structural repair. Quantified against the live table rather
  than estimated. Jussi's decision was to leave it for now.
  Still outstanding before the consumer-facing views are built: a documented
  **legitimate-interest basis** for area segmentation (a new purpose for existing data), and
  the narrowing of `bi_chatbot_readonly`'s SELECT on `public.orders` — until that lands, any
  k-anonymity claim about a segmentation view is defeated by reading the underlying table.
  Stages 2–3 completed the same day (migrations 037–042). Two things worth recording here:
  **`geo.stop_resolution` is a new store of location data**, but a deliberately minimal one —
  postal code and a salted address hash per stop, no coordinates, no address text, no contact
  details. Unlike `orders`, it *can* carry a retention policy, because nothing downstream needs
  the postcode once the area label is bound; dropping it after binding would make this feature a
  net reduction in retained personal data. Proposed, not yet implemented.
  Also: `ALTER DEFAULT PRIVILEGES IN SCHEMA core REVOKE SELECT ... FROM bi_chatbot_readonly`
  was applied (migration 039). It changes no existing grant, so it cannot break the BI repo —
  it only closes the trapdoor where a future `core` table becomes consumer-readable with no
  grant line in the migration for a reviewer to notice.
  **Legitimate-interest basis for area segmentation: confirmed by Jussi 2026-09-21**, recorded
  as a dated controller decision in the BI repo's `docs/GDPR_REVIEW.md` together with the design
  that makes it defensible (no individual profiled, suppression in a view rather than
  application code, Paavo is data about places). Open issue #2 in this file therefore no longer
  blocks the published views; the remaining gate is the migration 044 cutover.
- **2026-09-22 (later)** — Added **Airtable `Palautteet`** as a data source (migration 049,
  `scripts/sync_airtable_feedback.py`): 1,344 customer feedback records. Design decisions taken
  by Jussi and recorded here: customer **email dropped entirely** (nothing downstream needs it;
  the Airtable record id is the key), free-text comments **synced with scrubbing**, and the
  staff-opinion field **included** after measuring it rather than assuming — it contains 2
  personal names in 1,339 comments and no emails, phones or addresses. Residual risk is
  indirect rather than direct: with few partners per city a specific complaint could still point
  at a worker, which is why no worker identifier is carried alongside the text.
  The write path uses a `SECURITY DEFINER` RPC rather than exposing the `core` schema to
  PostgREST, and the RPC is explicitly revoked from `anon`/`authenticated` — verified false for
  both after applying. `public.customer_feedback` is granted to `bi_chatbot_readonly` only.
- **2026-09-22** — Found the live `BACKOFFICE_API_KEY` hardcoded in ten tracked files in a
  **public** repository (new issue #6), while investigating an unrelated Airtable question.
  Logged, not actioned, at Jussi's direction. Also added a `conversions_caveat` column to the
  GA views (migration 045): GA4's `conversions` counts `session_start` and `add_to_cart` as key
  events, so the BI portal and bot had been quoting a number that runs at 7–9 per session on
  every source. No personal data involved, recorded here because it is a data-integrity control
  of the same family as the suppression work.
- **2026-09-21 (later)** — `public.orders_reporting` added (migration 043); see issue #5.
  **A hole was opened and closed during this work, recorded because the class of it recurs:**
  creating a view in `public` inherits Supabase's default privileges, so `anon` and
  `authenticated` immediately held SELECT/INSERT/UPDATE/DELETE/TRUNCATE on it — and a Postgres
  view runs as its *owner* unless told otherwise, so it would have read `orders` with RLS
  bypassed (`orders` has RLS enabled with a policy). Fixed in the same migration with
  `security_invoker = on` and an explicit `REVOKE ALL ... FROM anon, authenticated, PUBLIC`,
  then re-verified: only `bi_chatbot_readonly` (SELECT) and `service_role` remain.
  **Every new object in `public` reopens this.** Migration 033 PART 2 closed the same trapdoor
  for `windsor`/`core`. Worth a standing assertion rather than remembering each time.
- **2026-11-17** — **New consumer of order data: the Board dashboard** (migration 060, written
  and tested, **not applied** — Jussi decides when). The Board's edge function today pulls full
  orders from the Backoffice API, addresses and customer data included, and keeps 15 fields; this
  gives it a narrower path from Supabase. Design, each point decided or verified rather than
  assumed:
  - A dedicated login role `board_readonly` (NOLOGIN until the password is set by hand) with
    **SELECT on one owner-rights view, `board.orders`, and nothing on `orders`**.
    `service_role` would have worked and was rejected: it bypasses RLS on every table.
  - **Column grants were ruled out by measurement, not taste.** `orders_reporting` is
    security_invoker and reads `stops` and `manual_data` internally, so reading it means holding
    SELECT on exactly those columns. Its `pickup_city` is NULL on all 13,182 rows, and it has no
    rating, so it could not serve the Board anyway.
  - **No RLS policy, deliberately** (Jussi, 2026-11-17). The view runs as `postgres`, which has
    BYPASSRLS, and the role touches `orders` through nothing else, so a policy would never be
    evaluated. The boundary is the view's column list plus the grants.
  - **A new `board` schema, not `public`**, so none of `public`'s default ACLs apply (full DML
    for anon/authenticated, SELECT for `bi_chatbot_readonly`); explicit REVOKEs anyway.
  - Tested on a local Postgres 17 replica of the live roles and default ACLs: anon,
    authenticated, service_role and the BI role are denied; `board_readonly` is denied on
    `orders`, its columns, `orders_reporting` and every write. The privilege check in the
    migration returns exactly SELECT on `board.orders` plus schema USAGE on `board` and
    `public`, and it flagged a planted column grant, policy and membership.
  - **What any login role inherits through PUBLIC, checked live:** USAGE on `public` (holds no
    data grant to PUBLIC), TEMP on the database, and EXECUTE on 11 SECURITY DEFINER refresh
    functions in `core`/`geo`, which are unreachable because PUBLIC has no USAGE on those
    schemas. The role's `default_transaction_read_only` is a default the role can switch off
    (tested), so it is not counted as a control.
  - Residual risk, recorded rather than fixed: pickup city is village-grain (157 cities with
    ≤ 2 orders). Combined with a date and the order id it narrows to a household for someone
    who already has Backoffice access. The Board receives the same field today, so this is no
    new disclosure; coarsening it would change the Board's city KPI and is the Board owner's
    call.
  - Not personal data, recorded so the numbers are not misread: the demo flag and `GSI1PK`
    are not synced, so the Board cannot exclude demo and partner-app orders from this source
    yet. Manual prices that are not a total (`"119e/h"`) are NULL here rather than EUR 119.
- **2026-12-17** — **New source: Backoffice `GET /ledger`** (the settlement ledger), synced hourly
  into `core.ledger_orders` / `core.ledger_rows` by `scripts/sync_ledger.py` (migration 061,
  written and dry-run tested, **not applied**; Jussi applies). Checked on the live December
  response rather than the document: every order carries `sk = USER#{customerId}`, a direct
  customer key; 12 orders carry an `invoice` record; rows carry `notes` and `edits` with staff
  free text (175 edits, 0 notes in December). **None of those is stored.** The sync builds its
  payload from an allowlist of named fields, so a new upstream field cannot arrive by accident,
  and a test asserts the serialised payload contains no `sk`, `USER#`, `HUB#`, `notes`, `edits`,
  `invoice` or `meta`. What is stored is order id, time, hub/org ids, partner trade name and
  money. `organization_name` is the same worker-data field the Board row already records.
  Write path is a SECURITY DEFINER RPC in `public` executable by `service_role` only (pattern
  from 049); `anon`/`authenticated`/`PUBLIC` are revoked on both tables and both views.
  `bi_chatbot_readonly` reads the `core` tables through 022's default privileges, stated in the
  migration so it is a decision, not a leftover. **Noted, not adopted:** the same document
  describes `POST /customer/export`, which returns name, email, phone and marketing consent for
  the customers behind a list of orders (`docs/api/BACKOFFICE_CUSTOMER_EXPORT.md`). Nothing in
  this repo calls it. If something will, that is a new personal-data flow: row + log entry here
  first, and consent filtering is the caller's job, not the API's.

- **2026-12-17** — **Portal audit follow-up (BI chatbot request).** (a) Measured what `anon`
  can read and write in `public`: opened 🔴 #9 (WhatsApp, payments, leads/prospects readable and
  writable by the public key) and 🔴 #10 (Partner Portal function serving raw Airtable records
  with customer PII to the browser). Both reported to Jussi the same day; **nothing revoked yet**
  because the writers of those tables must get their own role first. (b) Migration 062: explicit
  grants for `bi_chatbot_readonly` on the ledger objects — the 022 default-privilege assumption in
  061's row above was false; the row is corrected. (c) Migration 063 **applied**: role
  `lovable_portal_readonly` (NOLOGIN until a human sets the password), SELECT on the ten
  `city_sizing_*` / `finland_benchmark_segments` objects only plus an RLS policy on the four
  tables, verified: cannot read `orders`. No personal data in scope. anon's SELECT on those ten
  stays until the portal confirms it reads through the role; then a revoke migration. (d) 🟡 #11:
  `service_role` key holders inventoried and a dated rotation plan written; depends on 060 being
  applied first. (e) Airtable feedback (`core.feedback`, 1,345 rows) stopped at 2026-09-22
  because `scripts/sync_airtable_feedback.py` ran once and was never scheduled, while *Palautteet*
  still receives rows (newest 2026-12-07). Scheduling it is a player task; no new data category.

- **2026-12-17 (later)** — **Airtable feedback sync scheduled** (closes (e) above). New GitHub
  Action `.github/workflows/feedback-sync.yml` runs `scripts/sync_airtable_feedback.py` daily
  with a 7-day `--since` window (Airtable `LAST_MODIFIED_TIME()`, so edits are caught too);
  triggers `schedule` + `workflow_dispatch` only; secrets `AIRTABLE_API_KEY`, `SUPABASE_URL`,
  `SUPABASE_SERVICE_KEY`. **No new data category and no new field:** the allowlist, the scrubber
  and the merge-only `public.upsert_feedback` RPC are unchanged; `Sähköposti` stays out, and
  `tests/test_sync_airtable_feedback.py` asserts the payload holds only the RPC's columns.
  Measured against live Airtable (dry run, nothing written): 1,423 records, 78 created after the
  last synced row (2026-09-22 20:45 UTC), newest 2026-12-13; 0 redactions in the window, 1 across
  the whole table (the one already recorded); email check clean. Field names on new records match
  the old ones. `Partner` is blank on every response since at least 2026-03, a form issue
  outside this sync. First real write is the conductor's, after merge.

- **2026-12-17** — **#6 closed: old Backoffice key scrubbed.** The key was rotated into five
  per-consumer keys; Joonas is disabling the old one. Its literal was removed from the four
  scripts (now `os.environ["BACKOFFICE_API_KEY"]` with an exit if unset) and from six workflow
  JSONs (`orders-hot/warm/cool`, `backfill`, `paytrail-payment-callback-tracking`,
  `reference-sync`; now the `BACKOFFICE_API_KEY` placeholder). `routes-sync.json` is deleted
  by another player. Checked with a fixed-string grep for the old value across the working
  tree and a 40-char-token grep over `scripts/` and `n8n-workflows/`. History not rewritten.
  No change to what data is synced. The pre-commit/CI secret check is still not built.
- **2026-12-17 (evening)** — **`audience-emails` player dropped; `core.customer_contact` found
  live.** Opened 🟡 #12: 3,010 rows / 2,640 customer emails in production since 2026-10-15 with
  no reader role and no record in this branch. Its migration and scripts are preserved outside git
  for the record. Recommendation: drop table and RPCs by migration; awaiting Jussi's yes.
- **2026-12-17 (evening, later)** — **#12 closed.** Migration 064 applied: `core.customer_contact`
  (3,010 rows / 2,640 emails) and its three RPCs dropped, no backup. `orders.user_id` kept (#3).
