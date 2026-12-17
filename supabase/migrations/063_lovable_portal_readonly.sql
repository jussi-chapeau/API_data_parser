-- A least-privilege read role for the Lovable BI portal's SERVER side (2026-12-17).
--
-- WHO READS THIS. apukuski-dash-nexus (the Lovable BI portal). Its browser reads fifteen
-- public views and tables with the project's anon key today; requested by the BI chatbot's
-- audit of 2026-12-17, the city-sizing and Finland-benchmark objects move to one dedicated role
-- used only from the portal's server side (an edge function secret), and everything else moves
-- to the BI bot's API. Once the portal confirms the switch, anon's SELECT on these objects is
-- revoked (a later migration; see docs/GDPR_REVIEW.md, review log 2026-12-17).
--
-- WHAT IT MAY READ: the ten objects below, nothing else. Market-sizing figures per city and
-- segment, methodology text, run metadata. No order, customer or partner-person data. Verified
-- by column list 2026-12-17.
--
-- SEQUENCING, as migration 060. The role is created NOLOGIN. A human then sets LOGIN and the
-- password by hand (never in a file) and puts the password into the portal's secrets. Four of
-- the objects are tables with RLS enabled, so the role gets an explicit SELECT policy; the six
-- views are owner-rights (not security_invoker), so SELECT on the view is enough.
-- Idempotent.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lovable_portal_readonly') THEN
    CREATE ROLE lovable_portal_readonly NOLOGIN NOINHERIT;
  END IF;
END $$;

ALTER ROLE lovable_portal_readonly SET default_transaction_read_only = on;
ALTER ROLE lovable_portal_readonly SET statement_timeout = '15s';
ALTER ROLE lovable_portal_readonly CONNECTION LIMIT 5;
COMMENT ON ROLE lovable_portal_readonly IS
  'Lovable BI portal, server side only. SELECT on the city_sizing_* and finland_benchmark_* '
  'objects and nothing else. Password set by hand, never in a file. See migration 063.';

GRANT USAGE ON SCHEMA public TO lovable_portal_readonly;

GRANT SELECT ON
  public.city_sizing_phase_1a,
  public.city_sizing_expansion_overview,
  public.city_sizing_latest,
  public.city_sizing_reconciliation,
  public.city_sizing_vs_finland,
  public.city_sizing_market_segments,
  public.city_sizing_cities,
  public.city_sizing_runs,
  public.city_sizing_methodology,
  public.finland_benchmark_segments
TO lovable_portal_readonly;

-- RLS is on for the four tables; without a policy the role would read zero rows.
DROP POLICY IF EXISTS portal_select ON public.city_sizing_cities;
CREATE POLICY portal_select ON public.city_sizing_cities FOR SELECT TO lovable_portal_readonly USING (true);
DROP POLICY IF EXISTS portal_select ON public.city_sizing_runs;
CREATE POLICY portal_select ON public.city_sizing_runs FOR SELECT TO lovable_portal_readonly USING (true);
DROP POLICY IF EXISTS portal_select ON public.city_sizing_methodology;
CREATE POLICY portal_select ON public.city_sizing_methodology FOR SELECT TO lovable_portal_readonly USING (true);
DROP POLICY IF EXISTS portal_select ON public.finland_benchmark_segments;
CREATE POLICY portal_select ON public.finland_benchmark_segments FOR SELECT TO lovable_portal_readonly USING (true);

-- Nothing by default from here on: no default ACL grants this role anything new.
