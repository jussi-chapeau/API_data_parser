# GET /ledger and GET /ledger/enums — the settlement ledger (Backoffice API)

**Source:** Joonas Mykkänen's "Backoffice API — Ledger & Customer Export", 2026-12-16. Stored
here in substance; everything under "Verified against production" is this repo's own
measurement, 2026-12-17. Companion page for the third endpoint in that document:
[BACKOFFICE_CUSTOMER_EXPORT.md](BACKOFFICE_CUSTOMER_EXPORT.md). Backend source of truth:
`backend/src/apigw_backoffice/README.md` in the Apukuski repository.

Consumer in this repo: `scripts/sync_ledger.py` → `core.ledger_orders`, `core.ledger_rows`
(migration 061), hourly from `.github/workflows/ledger-sync.yml`. Views:
`public.ledger_order_economics` (per-order economics excl. VAT) and `core.partners`.

---

## What it is

Every euro of every order **executed** in a range, split by who holds it: `partner:{hubId}`,
`apukuski`, `subcontractor:{name}` or `customer`. One order has several rows. A row is never
deleted; a correction is an edit on it, a cancelled row stands at `VOIDED`. Partner rows move
`PENDING_PAYOUT` → `COMMITTED` → `PAID`; Apukuski's own rows stand at `N/A`.

Production only. Read only. Key in the `x-api-key` header, never in the URL.

## Conventions

| Topic | Rule |
|---|---|
| Money | Integer cents **as a string**: `"12550"` = 125.50 €. The field name says the VAT (`cents_excl_vat`, `cents_incl_vat`, `amount_paid_cents_incl_vat`). Can be negative. Never a decimal |
| VAT rate | A rate string, `"25.5"` |
| Months | Helsinki local time. `period=2026-12` = 1 Dec 00:00 → 1 Jan 00:00 Helsinki |
| Timestamps | Epoch strings (`"1796000000"`), except `*_at` fields in ISO 8601 UTC |
| Throttling | 5 req/s, burst 10, shared by everyone on the key → `429` |
| Time limit | **29 s per call** (API Gateway) → `504`. Retrying as-is never helps |
| Unknown params | **Ignored** on `/ledger` (other endpoints 400) |

## Request

```
GET {BO_URL}ledger?period=YYYY-MM&lookback=0&limit=500[&cursor=…][&include_voided=true][&view=rows|totals|history]
x-api-key: {BO_KEY}
```

| Param | Values | Default | Notes |
|---|---|---|---|
| `period` | `YYYY-MM` | current month | Orders **executed** that Helsinki month (job day, not sale day) |
| `from`, `to` | `YYYY-MM-DD` | — | Day range instead of `period`, both inclusive |
| `order` | order id | — | One order's ledger; fast; range ignored |
| `lookback` | 0–24 | **6** | Months before the range whose unpaid partner rows come as `carried_over`. **Always pass 0**: the default times out |
| `limit` | 1–500 | 100 | Orders per page; an order's rows never split |
| `cursor` | from the answer | — | Next page. **Loop until `null`** |
| `view` | `rows`, `totals`, `history` | `rows` | `totals` = per-holder sums, **of this page only** |
| `include_voided` | `true` | — | `VOIDED` rows are left out unless asked |
| `partner`, `hub`, `recipient`, `type`, `status`, `reason`, `edited`, `customer_payment` | see enums | — | Row filters, AND-ed; an order left with no rows is dropped from the page |

Allowed values for `type`, `status`, `reason`, `customer_payment` come from `GET /ledger/enums`
(10 lists on 2026-12-17: `task_types` 17, `statuses` 10, `settlement_statuses` 3, `reasons` 15,
`staff_reasons` 5, `recipient_kinds` 4, `customer_payment` 7, `note_to` 2, `invoice_states` 4,
`views` 3). Read them; do not hard-code.

## Response

```jsonc
{
  "period": "2026-12",
  "from": "2026-11-30T22:00:00+00:00", "to": "2026-12-31T22:00:00+00:00",   // UTC, to exclusive
  "lookback_months": 0,
  "orders_in_range": 222,          // found before filtering; paging counts these
  "cursor": "eyJvZmZzZXQiOiA1MH0", // null on the last page
  "orders": [ <order> ],
  "carried_over": [ <order> ],     // first page only
  "totals": { "<holder>": { "cents_excl_vat": "…", "cents_incl_vat": "…", "rows": 6, "by_status": {…} } }
}
```

An **order**: `order_id, sk, executed_at, period, state, hub_id, organization_id,
organization_name, order_type, route_id, payment_method, amount_paid_cents_incl_vat,
customer_payment, invoice, agreed_price_cents_incl_vat, live_cents_excl_vat,
live_cents_incl_vat, rows[]`. `sk` is `USER#{customerId}` or `HUB#{hubId}` — **a customer key;
this repo does not store it**. `live_*` = sum of the order's non-voided rows = what the order
is worth. `agreed_price` is set when staff re-priced; `null` = the sold price stands.

A **row**: `SK, task_id, task_type, recipient, status, cents_excl_vat, cents_incl_vat, vat_rate,
actual_paid_cents_incl_vat, paid_at, created_at, created_by, created_reason, created_from,
quoted_from_slot, meta, version, edits[], notes[]`. `version` = number of edits. `edits` and
`notes` carry staff free text — **not stored here**.

## Paging rules (the ones that bite)

1. **A page can hold 0 orders while `cursor` is set.** Orders whose rows were all filtered away
   are dropped from the page but counted in `orders_in_range`. Stop **only** on `cursor: null`.
2. **The cursor is a position, not a bookmark.** An order can repeat or be skipped if the range
   shifts while you page. Walk a range in one go and de-duplicate by `order_id`.
3. **`totals` covers one page.** For a month's totals, fit the month in one page (`limit=500`)
   and check `cursor` is null, or sum the pages yourself.
4. **`lookback=0` or `504`.** Each lookback month costs ~4–5 s on the first page; the default 6
   crosses the 29 s wall.

## Errors

| Status | When | Do |
|---|---|---|
| `400` | bad `period`, `view`, `lookback`, `limit`, foreign cursor | fix the request |
| `403` | missing/wrong key, or a path/method that does not exist | check key and path |
| `429` | over 5 req/s | wait ~1 s, retry |
| `500 Lambda Error` | database error upstream | retry once, then tell Joonas |
| `504` | over 29 s | **do not retry as-is**: `lookback=0`, lower `limit` |

---

## Verified against production (this repo, 2026-12-17, December 2026)

| Measured | Result |
|---|---|
| `/ledger/enums` | 0.9 s, 10 lists |
| `period=2026-12&view=totals&lookback=0&limit=500` | 3–6 s, `orders_in_range` **222**, cursor null |
| `period=2026-12&lookback=0&limit=500&include_voided=true` | one page, **189 orders, 975 rows**, 0 `carried_over` |
| Duplicates | 0 duplicate `order_id`, 0 duplicate `(order_id, task_id)` |
| Row statuses | `PENDING_PAYOUT` 566, `N/A` 408, `BOOKED` 1, **`VOIDED` 0** |
| `sk` | `USER#…` on 189/189 |
| `invoice` | non-null on 12 orders |
| `edits` / `notes` | 175 edits, 0 notes |
| November `view=totals&lookback=0` | 4.7 s |
| `scripts/sync_ledger.py --period 2026-12 --dry-run` | 13 s incl. the totals check; **all 31 holders match `view=totals`** on `cents_excl_vat` and row count |

### Where production differs from the document

| Doc says | Production does | Handled |
|---|---|---|
| `"order_type": null` | an object `{"en": "Moving service", "fi": "Muuttopalvelu"}` on 189/189 orders | `order_type_fi` stored; a string or null also accepted |
| `meta` is a row field, "often null" | **absent** on 720 of 975 rows, present on 255 | not stored at all |
| `created_reason`, `created_from` are row fields | **absent on 814 of 975 rows** (present on 161) | `created_reason` nullable; `created_from` not stored |
| `limit` = orders per page | `limit=3` returned **1** order with a cursor set (rows-less orders dropped after the cut) | never stop on a short or empty page |
| row fields as listed | one `subcontractor:posti` row also carries `GSI3PK`, `GSI3SK`, `external_ref`, `attempts` (DynamoDB internals) | allowlist copy; reported in `BACKOFFICE_API_ISSUES.md` |

### What this repo stores, and what it drops on purpose

| Stored | Dropped |
|---|---|
| order: id, executed_at, period, state, hub/org id, org name, `order_type.fi`, route id, payment method, customer_payment, the four money fields | `sk` (customer key), `invoice` |
| row: task id/type, recipient, status, cents excl./incl., vat_rate, paid_at, created_reason, version, `len(edits)` | `edits` and `notes` text, `meta`, `SK`, `created_by`, `created_from`, `quoted_from_slot`, `actual_paid_cents_incl_vat`, stray DynamoDB keys |

Walk: `include_voided=true` so a row voided after first sync flips to `VOIDED` here; the views
filter `VOIDED` out. Period is the **execution** month — `docs/REVENUE_DEFINITIONS.md` books
liikevaihto by **sold** date, so the two do not reconcile month by month. The view says so in
its `ledger_caveat` column.
