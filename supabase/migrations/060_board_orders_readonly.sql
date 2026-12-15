-- A least-privilege read path for the Board dashboard (2026-11-17).
--
-- WHO READS THIS. apukuski-dash-nexus, edge function `aws-master-data`, mode `order_origins`,
-- which feeds the Board page. Today it pulls full orders from the Backoffice API (stops, customer
-- data and all) and keeps 15 compact fields. This view serves those fields from Supabase to one
-- dedicated login role, `board_readonly`, instead of handing the function `service_role` -- which
-- would work (it already reads orders_reporting) but bypasses RLS on every table in the project.
--
-- WHY AN OWNER-RIGHTS VIEW, NOT COLUMN GRANTS. Column grants were the other legitimate option and
-- cannot work here. orders_reporting (043) is security_invoker, so its caller needs SELECT on
-- every base column the view *references* -- and it references `stops` (housing_type) and
-- `manual_data` (to strip keys from it). Granting those to read the view grants exactly the
-- 12,826 addresses and `manual_data.customer` we must not expose. Column grants on `orders`
-- directly would instead lose the manual-order price (it lives only inside manual_data) and the
-- pickup city (it lives only inside stops; `orders.pickup_city` is NULL on every row, verified
-- 2026-11-17). An owner-rights view can read those columns and emit only the derived values.
--
-- WHY THERE IS NO RLS POLICY, UNLIKE bi_chatbot_readonly. That role reads `orders` itself, so its
-- policy is evaluated. This role holds no privilege on `orders` at all; the view reads it as its
-- owner, `postgres`, which has BYPASSRLS (verified live). A policy `TO board_readonly` on
-- `orders` would never be evaluated -- it would look like protection and be none. The boundary
-- is the column list below plus the grants at the bottom, nothing else. Decided with Jussi.
--
-- WHY A `board` SCHEMA, NOT `public`. Every new table/view `postgres` creates in `public`
-- inherits default ACLs granting anon/authenticated/service_role full DML and
-- bi_chatbot_readonly SELECT -- the trapdoor that has bitten this repo five times. `board`
-- has no default ACLs, is not exposed through PostgREST, and the explicit REVOKEs below are
-- still stated rather than relied on.
--
-- FIELD MAP (Board compact key -> column). Two Board fields DO NOT EXIST in this database:
--   `d` (demo flag) and `g` (GSI1PK, 'EXTERNAL' = partner app) are not synced by any workflow.
--   The Board excludes both kinds of order, so until the sync carries them, Board counts from
--   this view will include demo and partner-app orders. A sync change, deliberately not here.
--   id->order_id  r->route_id  o->origin  t->order_type  m->is_manual  a->is_asuntosaatio_gig
--   s->order_state  f->first_schedule  v->price_eur_incl_vat  h->hub_id
--   pn->organization_name  rt->review_rating  c->pickup_city
--
-- MANUAL PRICE SEMANTICS CHANGE. The edge function regex-strips charge.charge, so "119e/h"
-- becomes EUR 119. docs/GOTCHAS.md records why that is wrong (an hourly rate is not a total);
-- here a manual price is total_incl_vat_cents when numeric, else NULL (2,272 of 4,778 numeric on
-- 2026-11-17). Board GMV will move when it switches source. That is the correction, not a bug.
--
-- organization_name is the partner (subcontractor) trade name: 91 distinct values, not customer
-- data. Some partners are sole traders trading under a personal name -- see GDPR_REVIEW.md.
--
-- SEQUENCING. This creates the role NOLOGIN. After applying, LOGIN and the password are set by
-- hand (never in a file) and the password goes into dash-nexus secrets. Then run the privilege
-- check at the bottom of this file and compare with the expected result written there.

-- ---------------------------------------------------------------------------
-- 1. The role. NOLOGIN until a human sets the password. The read-only setting is a DEFAULT,
--    not a barrier: tested 2026-11-17, the role can `SET default_transaction_read_only = off`
--    and open a read-write transaction (it then creates a TEMP table, via PUBLIC's database-level
--    TEMP). It only stops an accidental write. The real barrier is that it holds no write grant.
-- ---------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'board_readonly') THEN
    CREATE ROLE board_readonly NOLOGIN NOINHERIT;
  END IF;
END
$$;

ALTER ROLE board_readonly CONNECTION LIMIT 5;
ALTER ROLE board_readonly SET default_transaction_read_only = on;
ALTER ROLE board_readonly SET statement_timeout = '30s';

COMMENT ON ROLE board_readonly IS
  'Board dashboard (apukuski-dash-nexus aws-master-data). SELECT on board.orders and nothing '
  'else. Password set by hand, never in a file. See migration 060.';

-- ---------------------------------------------------------------------------
-- 2. The schema.
-- ---------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS board;
REVOKE ALL ON SCHEMA board FROM PUBLIC, anon, authenticated, service_role, bi_chatbot_readonly;
GRANT USAGE ON SCHEMA board TO board_readonly;

COMMENT ON SCHEMA board IS
  'Read surface for the Board dashboard only. Owner-rights views over public.orders that emit '
  'derived, non-identifying fields. Not exposed via PostgREST. See migration 060.';

-- ---------------------------------------------------------------------------
-- 3. The view. Runs as its owner (postgres) BY DESIGN -- stated explicitly so nobody "fixes" it
--    to security_invoker, which would make it unreadable for board_readonly. security_barrier
--    stops a caller's WHERE clause being pushed below the projection, so a leaky function in a
--    filter cannot see the raw stops/manual_data values the view reads internally.
--    Every cast is guarded: a malformed row yields NULL, never an error for the whole view.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW board.orders
WITH (security_invoker = off, security_barrier = on) AS
SELECT
  o.order_id,
  o.route_id,
  o.origin,
  o.order_type,
  o.is_manual,
  o.is_asuntosaatio_gig,
  o.order_state,

  -- firstSchedule ?? schedule[0], as firstScheduleDate() does
  COALESCE(
    o.first_schedule,
    CASE WHEN jsonb_typeof(o.schedule) = 'array'
          AND pg_input_is_valid(o.schedule->>0, 'timestamptz')
         THEN (o.schedule->>0)::timestamptz END
  ) AS first_schedule,

  o.hub_id,
  o.organization_name,

  -- platform: charge.vatPrice in cents (a string in the payload); manual: the parsed VAT-inclusive
  -- total, NULL when ops typed something that is not a total (see header)
  CASE
    WHEN NOT o.is_manual THEN
      CASE WHEN replace(o.charge->>'vatPrice', ',', '.') ~ '^-?[0-9]+(\.[0-9]+)?$'
           THEN round(replace(o.charge->>'vatPrice', ',', '.')::numeric / 100, 2) END
    ELSE
      CASE WHEN o.manual_data->>'total_incl_vat_cents' ~ '^-?[0-9]+$'
           THEN round((o.manual_data->>'total_incl_vat_cents')::numeric / 100, 2) END
  END AS price_eur_incl_vat,

  -- the 1-5 rating only; review.comment never leaves `orders`
  CASE WHEN o.review->>'rating' ~ '^[0-9]+(\.[0-9]+)?$' THEN
    CASE WHEN (o.review->>'rating')::numeric BETWEEN 1 AND 5
         THEN (o.review->>'rating')::numeric END
  END AS review_rating,

  -- pickupCity(): city word after a 5-digit postcode, else the part before a trailing
  -- ", Suomi/Finland"; letters only, so staff notes never leak through
  CASE WHEN length(c.city) >= 2 AND c.city !~* '^(hissi|ei|kerros)\y'
       THEN upper(left(c.city, 1)) || lower(substr(c.city, 2)) END AS pickup_city

FROM public.orders o
CROSS JOIN LATERAL (
  -- JSON stops (platform): the first role='pickup' element, else element 0; flat text (manual):
  -- the whole string
  SELECT btrim(CASE
    WHEN left(ltrim(o.stops), 1) = '[' AND pg_input_is_valid(o.stops, 'jsonb') THEN (
      SELECT CASE WHEN jsonb_typeof(p.el->'address') = 'string' THEN p.el->>'address' END
      FROM (SELECT COALESCE(
              (SELECT e FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof(o.stops::jsonb) = 'array' THEN o.stops::jsonb
                             ELSE '[]'::jsonb END) WITH ORDINALITY AS t(e, i)
               WHERE e->>'role' = 'pickup' ORDER BY i LIMIT 1),
              CASE WHEN jsonb_typeof(o.stops::jsonb) = 'array' THEN o.stops::jsonb->0 END
            ) AS el) p)
    ELSE o.stops
  END, E' \t\r\n') AS address
) a
CROSS JOIN LATERAL (
  SELECT COALESCE(
    substring(a.address FROM E'\\y[0-9]{5}\\s+([^,\n]+)'),
    (SELECT CASE WHEN count(*) >= 3
                  AND (array_agg(part ORDER BY i DESC))[1] ~* '^(suomi|finland)$'
                 THEN (array_agg(part ORDER BY i DESC))[2] END
     FROM (SELECT btrim(x, E' \t\r\n') AS part, i
           FROM unnest(string_to_array(a.address, ',')) WITH ORDINALITY AS s(x, i)) parts
     WHERE part <> '')
  ) AS raw
) r
CROSS JOIN LATERAL (
  SELECT substring(r.raw FROM '^[A-Za-zÅÄÖåäöÉéÜü-]+') AS city
) c;

-- The owner is whoever applies this (postgres, via the management API). Pinned so that an
-- apply by another role cannot silently change whose rights the view runs with.
ALTER VIEW board.orders OWNER TO postgres;

COMMENT ON VIEW board.orders IS
  'One row per order, Board dashboard fields only. Owner-rights by design (reads stops and '
  'manual_data internally, emits only derived city and price). No addresses, customer data, '
  'review text, user ids or postcodes. demo flag and GSI1PK are not available. See migration 060.';
COMMENT ON COLUMN board.orders.price_eur_incl_vat IS
  'EUR incl. VAT. Platform: charge.vatPrice/100. Manual: total_incl_vat_cents/100, NULL when the '
  'typed charge is not a total (e.g. "119e/h"). Report NULL coverage alongside any sum.';
COMMENT ON COLUMN board.orders.pickup_city IS
  'Derived from the pickup address exactly as aws-master-data pickupCity() did. City only.';

-- ---------------------------------------------------------------------------
-- 4. Grants. Revoke first, from everyone who could have picked something up, then grant one
--    privilege to one role. Nothing on public.orders is granted to board_readonly.
-- ---------------------------------------------------------------------------
REVOKE ALL ON board.orders FROM PUBLIC, anon, authenticated, service_role, bi_chatbot_readonly;
GRANT SELECT ON board.orders TO board_readonly;

-- ---------------------------------------------------------------------------
-- PRIVILEGE CHECK -- run after applying (read-only). Everything board_readonly can reach,
-- directly or through PUBLIC, across every non-system schema.
--
-- EXPECTED, exactly these rows:
--   attrs         | board_readonly  | login=<true once the password is set> bypassrls=false super=false
--   schema USAGE  | board           |
--   schema USAGE  | public          |  <- PUBLIC's USAGE, unavoidable; holds no grant to PUBLIC
--   table SELECT  | board.orders    |
--   memberships   | (none)          |
-- Anything else -- a table in public, any write privilege, a policy, a membership -- is a fail.
-- (Functions are left out on purpose: PUBLIC holds EXECUTE on functions by default, but every
-- SECURITY DEFINER one lives in core/geo/extensions, where this role has no USAGE.)
--
-- WITH r AS (SELECT oid FROM pg_roles WHERE rolname = 'board_readonly'),
-- s AS (SELECT oid, nspname FROM pg_namespace
--       WHERE nspname NOT IN ('pg_catalog','information_schema') AND nspname NOT LIKE 'pg_t%')
-- SELECT 'attrs' AS kind, rolname AS object,
--        format('login=%s bypassrls=%s super=%s', rolcanlogin, rolbypassrls, rolsuper) AS detail
--   FROM pg_roles WHERE rolname = 'board_readonly'
-- UNION ALL
-- SELECT 'schema USAGE', nspname, '' FROM s
--  WHERE has_schema_privilege('board_readonly', s.oid, 'USAGE')
-- UNION ALL
-- SELECT 'table ' || p.priv, s.nspname || '.' || c.relname, ''
--   FROM pg_class c JOIN s ON s.oid = c.relnamespace
--   CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) AS p(priv)
--  WHERE c.relkind IN ('r','v','m','f','p')
--    AND (has_table_privilege('board_readonly', c.oid, p.priv)
--         OR (p.priv IN ('SELECT','INSERT','UPDATE')
--             AND has_any_column_privilege('board_readonly', c.oid, p.priv)))
-- UNION ALL
-- SELECT 'policy', schemaname || '.' || tablename, policyname FROM pg_policies
--  WHERE 'board_readonly' = ANY (roles)
-- UNION ALL
-- SELECT 'membership', g.rolname, '' FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
--  WHERE m.member = (SELECT oid FROM r)
-- ORDER BY 1, 2;
