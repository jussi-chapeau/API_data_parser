# POST /customer/export — the customers behind a list of orders (Backoffice API)

**Source:** Joonas Mykkänen's "Backoffice API — Ledger & Customer Export", 2026-12-16. Stored
here in substance. Sibling page: [BACKOFFICE_LEDGER_ENDPOINT.md](BACKOFFICE_LEDGER_ENDPOINT.md).

**This pipeline does not call this endpoint.** It returns name, email and phone for real
customers. Recorded so the next person knows it exists and what it costs to use. Any use from
this repo goes through `docs/GDPR_REVIEW.md` first (new data source, new PII columns): consent
is returned, not enforced — **the sending service must filter on it**.

---

## Request

```
POST {BO_URL}customer/export
x-api-key: {BO_KEY}
Content-Type: application/json

{ "orderIds": ["a1b2...", "c3d4..."] }
```

| Rule | |
|---|---|
| `orderIds` | non-empty list of strings, ≤ 100 chars each; duplicates count once |
| Batch size | hard cap 1000 (more → `400`). **Send ≤ 300 per call** (see Limits) |
| Unknown id | skipped, listed in `skipped_order_ids`; not an error |
| Staff gig (no customer) | skipped the same way |
| Bad body | `400 {"message": "..."}` |

## Response

One entry per **distinct customer** who placed any of the orders, sorted by first order, oldest
first. Everyone comes back **whatever their consent**.

```jsonc
{
  "customers": [{
    "customer_id": "5dedf80e-...",
    "profile_found": true,                       // false -> profile fields null
    "email": "...", "firstName": "...", "lastName": "...", "phoneNumber": "+358...", "company": null,
    "created": "1761567825.254781", "edited": "1761567825.254781",     // epoch strings
    "marketing": { "email": true, "sms": false, "updated": "1759740000", "defaulted": false },
    "personalized_marketing": { "enabled": false, "updated": null, "defaulted": true },
    "matched_order_ids": ["c3d4..."],            // the ids you sent that belong to this customer
    "order_ids": ["e5f6...", "c3d4..."],         // every order ever placed, oldest first
    "cancelled_order_ids": [],
    "order_count": 2,
    "first_order_created_helsinki": "2026-03-02T14:05:11",   // placed, Helsinki local, no offset
    "last_order_created_helsinki": "2026-12-03T10:12:00"
  }],
  "skipped_order_ids": ["..."]
}
```

| Consent field | Meaning |
|---|---|
| `marketing.email`, `marketing.sms` | per-channel consent. **Soft opt-in**: a customer who never chose counts as `true` |
| `personalized_marketing.enabled` | consent to ad-platform data sharing. **Opt-in**: never chose → `false` |
| `…updated` | epoch of the customer's last change in that group; `null` = never stored |
| `…defaulted` | `true` when the values are the defaults because the customer never chose |

Consent is kept in sync with Brevo: a change in the Apukuski app updates the Brevo contact, and
once Brevo webhooks are wired, an unsubscribe in a Brevo email/SMS turns the flag off here too.

## Limits (measured by the backend, production, 2026-12-16)

- 187 ids → 176 customers in 7.6 s, ~40 ms per id. 1000 ids would be ~40 s → `504` at 29 s
  (extrapolated, not measured). **Send ≤ 300 ids per call** (~12 s).
- A customer whose orders fall in two batches comes back from both: **de-duplicate by
  `customer_id`** and merge `matched_order_ids`.
- Time also grows with each customer's order history (largest in December: 89 orders).

## Errors

Same table as `/ledger`: `400` bad body, `403` key/path, `429` over 5 req/s (retry after ~1 s),
`500 Lambda Error` (retry once), `504` over 29 s (send fewer ids).

## Recipe from the source doc — customers of a month's Muuttopalvelu orders

1. `GET /order?start_date=…&end_date=…&limit=1000`, follow `nextCursor` to null (filters on the
   day the order was **placed**).
2. Keep orders whose `orderType`, upper-cased, is `MUUTTOPALVELU`.
3. Batches of ≤ 300 ids → `POST /customer/export`; merge on `customer_id`.
4. Email only where `marketing.email == true` and `email` non-empty; SMS only where
   `marketing.sms == true` and `phoneNumber` present.

Nothing in this repo runs that recipe. If something will, it is a new personal-data flow:
GDPR review row + log entry before any code.
