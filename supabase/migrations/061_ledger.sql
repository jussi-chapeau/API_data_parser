-- The settlement ledger: Backoffice GET /ledger -> core.ledger_orders + core.ledger_rows (2026-12-17).
--
-- WHY. The Backoffice shipped GET /ledger on 2026-12-16: every euro of every EXECUTED order,
-- split by who holds it (partner:{hubId}, apukuski, subcontractor:{name}, customer), excl. and
-- incl. VAT, with a settlement status per row. Until now partner settlement and Apukuski's own
-- revenue per order were not queryable here; ops did settlement by hand in Airtable from a VAT-
-- inclusive total. Contract and what was measured: docs/api/BACKOFFICE_LEDGER_ENDPOINT.md.
-- Writer: scripts/sync_ledger.py, hourly from a GitHub Action (.github/workflows/ledger-sync.yml).
--
-- MEASURED LIVE 2026-12-17, December 2026: 222 orders in range, 189 with ledger rows, 975 rows,
-- 0 duplicate (order_id, task_id). `created_reason` was present on 161 of 975 rows only, so it
-- is nullable here. `order_type` is an object {en, fi}, not the documented null; only `fi` is kept.
--
-- WHAT IS DELIBERATELY NOT STORED. The order's `sk` (it is `USER#{customerId}`: a customer key,
-- and this repo has no reason to hold one -- GDPR_REVIEW.md). The row's `notes` and `edits`
-- text (free text written by staff about partners and customers; `edits_count` and `version`
-- keep the "something changed" signal without the words). The `invoice` record. The row's
-- `meta` (type-specific detail such as a commission rate; absent on 74% of rows). The sync copies
-- an allowlist of named fields and nothing else, so a new upstream field cannot leak in.
--
-- MONEY IS INTEGER CENTS, bigint, never numeric euros. The API sends cents as strings and the
-- field name states the VAT; the names here say the same. Negative values are real (discounts,
-- complaints, refunds).
--
-- WHY `core` AND AN RPC. PostgREST exposes only `public`, so the sync cannot POST at a core table
-- (406; scripts/sync_airtable_feedback.py learned that). Same pattern as migration 049: a
-- SECURITY DEFINER function in `public`, executable by service_role only. `core` carries no
-- default grants to anon/authenticated (033), and its default SELECT for bi_chatbot_readonly
-- (022) applies to both tables -- stated here so it is a choice, not a surprise. Nothing in
-- these tables identifies a customer; organization_name is a partner trade name (worker data
-- where a sole trader trades under a personal name -- see GDPR_REVIEW.md).
--
-- PERIOD IS THE EXECUTION MONTH. /ledger groups by the job day (`executed_at`), Helsinki time.
-- docs/REVENUE_DEFINITIONS.md books liikevaihto by SOLD date. The two will not agree month by
-- month, and the public view carries that as a column so an LLM consumer cannot miss it.

-- ---------------------------------------------------------------------------
-- 1. Tables
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS core.ledger_orders (
  order_id                     text PRIMARY KEY,
  executed_at                  timestamptz,
  period                       text NOT NULL,          -- YYYY-MM, Helsinki month of executed_at
  state                        text,
  hub_id                       text,
  organization_id              text,
  organization_name            text,
  order_type_fi                text,
  route_id                     text,
  payment_method               text,
  customer_payment             text,
  amount_paid_cents_incl_vat   bigint,
  agreed_price_cents_incl_vat  bigint,
  live_cents_excl_vat          bigint,
  live_cents_incl_vat          bigint,
  synced_at                    timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS ledger_orders_period_idx ON core.ledger_orders (period);
CREATE INDEX IF NOT EXISTS ledger_orders_hub_idx    ON core.ledger_orders (hub_id);

COMMENT ON TABLE core.ledger_orders IS
  'One row per order that has ledger rows, from Backoffice GET /ledger. Period = EXECUTION month '
  '(job day), not sold month. No customer key (sk), no invoice record. Cents are integers. '
  'See docs/api/BACKOFFICE_LEDGER_ENDPOINT.md and migration 061.';
COMMENT ON COLUMN core.ledger_orders.order_type_fi IS
  'order_type.fi from the API (the API sends {en, fi}; the doc said null). e.g. Muuttopalvelu.';
COMMENT ON COLUMN core.ledger_orders.live_cents_excl_vat IS
  'Sum of the order''s non-voided rows excl. VAT = what the order is worth = valitetty myynti '
  'excl. VAT for this order. Not Apukuski revenue.';
COMMENT ON COLUMN core.ledger_orders.agreed_price_cents_incl_vat IS
  'Set when staff re-priced the order; NULL = the sold price stands.';

CREATE TABLE IF NOT EXISTS core.ledger_rows (
  order_id         text NOT NULL REFERENCES core.ledger_orders (order_id) ON DELETE CASCADE,
  task_id          text NOT NULL,
  task_type        text,
  recipient        text,                               -- apukuski | partner:{hubId} | subcontractor:{name} | customer
  status           text,                               -- PENDING_PAYOUT | COMMITTED | PAID | N/A | VOIDED | booking states
  cents_excl_vat   bigint,
  cents_incl_vat   bigint,
  vat_rate         numeric(5,2),
  paid_at          timestamptz,
  created_reason   text,                               -- SALE or an edit reason; absent on most live rows
  version          integer,
  edits_count      integer,
  synced_at        timestamptz NOT NULL,
  PRIMARY KEY (order_id, task_id)
);

CREATE INDEX IF NOT EXISTS ledger_rows_recipient_idx ON core.ledger_rows (recipient);
CREATE INDEX IF NOT EXISTS ledger_rows_status_idx    ON core.ledger_rows (status);

COMMENT ON TABLE core.ledger_rows IS
  'One row per (order, task) from GET /ledger: who holds the money, how much excl./incl. VAT, '
  'settlement status. Rows are never deleted upstream; a cancelled row stands at VOIDED, so the '
  'sync walks with include_voided=true and the views filter VOIDED out. No notes/edits text, no '
  'meta. See migration 061.';
COMMENT ON COLUMN core.ledger_rows.edits_count IS
  'Number of edits on the row (len of the API''s edits list). The edits themselves are not stored.';
COMMENT ON COLUMN core.ledger_rows.created_reason IS
  'SALE = written at the sale; anything else = born later by an edit. NULL where the API omits it '
  '(814 of 975 December 2026 rows).';

REVOKE ALL ON core.ledger_orders, core.ledger_rows FROM anon, authenticated, PUBLIC;

-- ---------------------------------------------------------------------------
-- 2. The write path. SECURITY DEFINER so service_role can reach core through PostgREST's
--    `public` surface. search_path pinned; the function body names every schema explicitly.
--    Parameters are p_orders / p_rows (ROWS is a SQL keyword; not worth the ambiguity). PostgREST
--    maps the JSON body keys to these names, so the script sends {"p_orders": [...], "p_rows": [...]}.
--    Upsert on the primary keys; an order's rows are replaced only by rows with the same
--    (order_id, task_id), never deleted -- the API itself never deletes a row.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.upsert_ledger(p_orders jsonb, p_rows jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, core
AS $$
DECLARE
  n_orders integer;
  n_rows   integer;
BEGIN
  IF jsonb_typeof(p_orders) IS DISTINCT FROM 'array' OR jsonb_typeof(p_rows) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'upsert_ledger: p_orders and p_rows must be JSON arrays';
  END IF;

  INSERT INTO core.ledger_orders AS o (
    order_id, executed_at, period, state, hub_id, organization_id, organization_name,
    order_type_fi, route_id, payment_method, customer_payment, amount_paid_cents_incl_vat,
    agreed_price_cents_incl_vat, live_cents_excl_vat, live_cents_incl_vat, synced_at)
  SELECT r.order_id, r.executed_at, r.period, r.state, r.hub_id, r.organization_id,
         r.organization_name, r.order_type_fi, r.route_id, r.payment_method, r.customer_payment,
         r.amount_paid_cents_incl_vat, r.agreed_price_cents_incl_vat, r.live_cents_excl_vat,
         r.live_cents_incl_vat, r.synced_at
  FROM jsonb_to_recordset(p_orders) AS r (
    order_id text, executed_at timestamptz, period text, state text, hub_id text,
    organization_id text, organization_name text, order_type_fi text, route_id text,
    payment_method text, customer_payment text, amount_paid_cents_incl_vat bigint,
    agreed_price_cents_incl_vat bigint, live_cents_excl_vat bigint, live_cents_incl_vat bigint,
    synced_at timestamptz)
  WHERE r.order_id IS NOT NULL AND r.period IS NOT NULL
  ON CONFLICT (order_id) DO UPDATE SET
    executed_at = EXCLUDED.executed_at, period = EXCLUDED.period, state = EXCLUDED.state,
    hub_id = EXCLUDED.hub_id, organization_id = EXCLUDED.organization_id,
    organization_name = EXCLUDED.organization_name, order_type_fi = EXCLUDED.order_type_fi,
    route_id = EXCLUDED.route_id, payment_method = EXCLUDED.payment_method,
    customer_payment = EXCLUDED.customer_payment,
    amount_paid_cents_incl_vat = EXCLUDED.amount_paid_cents_incl_vat,
    agreed_price_cents_incl_vat = EXCLUDED.agreed_price_cents_incl_vat,
    live_cents_excl_vat = EXCLUDED.live_cents_excl_vat,
    live_cents_incl_vat = EXCLUDED.live_cents_incl_vat, synced_at = EXCLUDED.synced_at;
  GET DIAGNOSTICS n_orders = ROW_COUNT;

  INSERT INTO core.ledger_rows AS l (
    order_id, task_id, task_type, recipient, status, cents_excl_vat, cents_incl_vat, vat_rate,
    paid_at, created_reason, version, edits_count, synced_at)
  SELECT r.order_id, r.task_id, r.task_type, r.recipient, r.status, r.cents_excl_vat,
         r.cents_incl_vat, r.vat_rate, r.paid_at, r.created_reason, r.version, r.edits_count,
         r.synced_at
  FROM jsonb_to_recordset(p_rows) AS r (
    order_id text, task_id text, task_type text, recipient text, status text,
    cents_excl_vat bigint, cents_incl_vat bigint, vat_rate numeric, paid_at timestamptz,
    created_reason text, version integer, edits_count integer, synced_at timestamptz)
  WHERE r.order_id IS NOT NULL AND r.task_id IS NOT NULL
    AND EXISTS (SELECT 1 FROM core.ledger_orders o WHERE o.order_id = r.order_id)
  ON CONFLICT (order_id, task_id) DO UPDATE SET
    task_type = EXCLUDED.task_type, recipient = EXCLUDED.recipient, status = EXCLUDED.status,
    cents_excl_vat = EXCLUDED.cents_excl_vat, cents_incl_vat = EXCLUDED.cents_incl_vat,
    vat_rate = EXCLUDED.vat_rate, paid_at = EXCLUDED.paid_at,
    created_reason = EXCLUDED.created_reason, version = EXCLUDED.version,
    edits_count = EXCLUDED.edits_count, synced_at = EXCLUDED.synced_at;
  GET DIAGNOSTICS n_rows = ROW_COUNT;

  RETURN jsonb_build_object('orders', n_orders, 'rows', n_rows);
END
$$;

-- A SECURITY DEFINER function that writes is exactly what anon must never be able to call.
REVOKE ALL ON FUNCTION public.upsert_ledger(jsonb, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.upsert_ledger(jsonb, jsonb) TO service_role;

COMMENT ON FUNCTION public.upsert_ledger(jsonb, jsonb) IS
  'Write path for scripts/sync_ledger.py into core.ledger_orders / core.ledger_rows. '
  'service_role only. See migration 061.';

-- ---------------------------------------------------------------------------
-- 3. Reporting view, excl. VAT, per docs/REVENUE_DEFINITIONS.md. The caveat is a column because
--    the consumer is an LLM whose column descriptions live in a hardcoded dict in its own repo
--    (same reasoning as 045, 048, 051, 056).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW public.ledger_order_economics
WITH (security_invoker = on) AS
WITH live AS (
  SELECT r.order_id,
         count(*)                                                                   AS row_count,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient = 'apukuski')              AS liikevaihto_excl_vat_cents,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient LIKE 'partner:%')          AS partner_excl_vat_cents,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient LIKE 'subcontractor:%')    AS subcontractor_excl_vat_cents,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient = 'customer')              AS customer_excl_vat_cents,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient LIKE 'partner:%'
                                         AND r.status IN ('PENDING_PAYOUT', 'COMMITTED')) AS partner_pending_excl_vat_cents,
         sum(r.cents_excl_vat) FILTER (WHERE r.recipient LIKE 'partner:%'
                                         AND r.status = 'PAID')                     AS partner_paid_excl_vat_cents
  FROM core.ledger_rows r
  WHERE r.status IS DISTINCT FROM 'VOIDED'
  GROUP BY r.order_id
)
SELECT o.order_id,
       o.executed_at,
       o.period,
       o.state,
       o.hub_id,
       o.organization_id,
       o.organization_name,
       o.order_type_fi,
       o.customer_payment,
       o.live_cents_excl_vat                              AS valitetty_myynti_excl_vat_cents,
       COALESCE(l.liikevaihto_excl_vat_cents, 0)          AS liikevaihto_excl_vat_cents,
       COALESCE(l.partner_excl_vat_cents, 0)              AS partner_excl_vat_cents,
       COALESCE(l.subcontractor_excl_vat_cents, 0)        AS subcontractor_excl_vat_cents,
       COALESCE(l.customer_excl_vat_cents, 0)             AS customer_excl_vat_cents,
       COALESCE(l.partner_pending_excl_vat_cents, 0)      AS partner_pending_excl_vat_cents,
       COALESCE(l.partner_paid_excl_vat_cents, 0)         AS partner_paid_excl_vat_cents,
       CASE WHEN o.live_cents_excl_vat > 0
            THEN round(COALESCE(l.liikevaihto_excl_vat_cents, 0)::numeric / o.live_cents_excl_vat, 4)
       END                                                AS take_rate,
       COALESCE(l.row_count, 0)::integer                  AS row_count,
       o.synced_at,
       'All money is INTEGER CENTS EXCL. VAT. period is the EXECUTION month (job day, Helsinki), '
       'while docs/REVENUE_DEFINITIONS.md books liikevaihto by SOLD date (orders.created_at): the '
       'two disagree month by month, so do not reconcile this against orders_reporting by month. '
       'liikevaihto_excl_vat_cents = rows held by apukuski (commission, platform fee, service). '
       'valitetty_myynti_excl_vat_cents = the order''s worth to the customer, NOT Apukuski revenue. '
       'VOIDED rows are excluded. Only orders that carry a ledger appear (189 of 222 executed in '
       'December 2026); manual orders without a ledger are absent, not zero. Settlement status is '
       'per partner row: partner_pending covers PENDING_PAYOUT and COMMITTED.'
         ::text                                           AS ledger_caveat
FROM core.ledger_orders o
LEFT JOIN live l ON l.order_id = o.order_id;

COMMENT ON VIEW public.ledger_order_economics IS
  'Per-order economics excl. VAT from the Backoffice settlement ledger: valitetty myynti, '
  'liikevaihto (apukuski rows), partner share and its settlement status. Execution-month basis. '
  'See docs/api/BACKOFFICE_LEDGER_ENDPOINT.md and migration 061.';

GRANT SELECT ON public.ledger_order_economics TO bi_chatbot_readonly;
REVOKE ALL ON public.ledger_order_economics FROM anon, authenticated, PUBLIC;

INSERT INTO core.schema_contract (view_name, column_name, ordinal, data_type)
SELECT c.table_name, c.column_name, c.ordinal_position, c.data_type
FROM information_schema.columns c
WHERE c.table_schema = 'public' AND c.table_name = 'ledger_order_economics'
ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------------------
-- 4. The partner register: one row per (hub, organization) that has ever held a ledger row,
--    with first/last activity. "Active partners" = last_active within the window you pick;
--    two common windows are precomputed. Derived entirely from ledger_orders, so it only knows
--    partners since the ledger began (autumn 2026) -- older history is in public.orders.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW core.partners AS
SELECT o.hub_id,
       o.organization_id,
       (array_agg(o.organization_name ORDER BY o.executed_at DESC NULLS LAST))[1] AS organization_name,
       min(o.executed_at)                                                        AS first_active,
       max(o.executed_at)                                                        AS last_active,
       count(*)::integer                                                         AS orders_count,
       max(o.executed_at) >= now() - interval '30 days'                          AS active_last_30d,
       max(o.executed_at) >= now() - interval '90 days'                          AS active_last_90d
FROM core.ledger_orders o
WHERE o.hub_id IS NOT NULL
GROUP BY o.hub_id, o.organization_id;

COMMENT ON VIEW core.partners IS
  'Partner register derived from core.ledger_orders: one row per (hub_id, organization_id), '
  'latest trade name, first/last executed order, 30/90-day activity flags. Knows only the '
  'ledger era. Readable by bi_chatbot_readonly through core''s default privileges (022). '
  'See migration 061.';

REVOKE ALL ON core.partners FROM anon, authenticated, PUBLIC;

-- ---------------------------------------------------------------------------
-- CHECK AFTER APPLYING (read-only):
--   SELECT count(*) FROM core.ledger_orders;            -- 0 until the first sync runs
--   SELECT proname, prosecdef FROM pg_proc WHERE proname = 'upsert_ledger';   -- prosecdef = t
--   SELECT grantee, privilege_type FROM information_schema.routine_privileges
--    WHERE routine_name = 'upsert_ledger';              -- service_role EXECUTE (postgres as owner)
--   SELECT * FROM public.schema_contract_drift;         -- empty
-- ---------------------------------------------------------------------------
