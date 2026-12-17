-- Drop core.customer_contact and its RPCs (2026-12-17). Closes docs/GDPR_REVIEW.md #12.
--
-- WHAT IT WAS. A one-off store of customer emails for three marketing audiences, created by a
-- migration 059 that was applied to production on 2026-10-15 from a player branch that never
-- merged, so this repo had no record of it until 2026-12-17. Measured before the drop:
-- 3,010 rows, 2,640 distinct emails (sources stripe + manual), last written 2026-10-15, no role
-- with SELECT; reachable only through the three public RPCs dropped below.
--
-- WHY DROP. Its purpose is gone: the Backoffice now serves customer email together with
-- marketing consent (POST /customer/export, consumed by the marketing bot), so this copy had no
-- consumer and no erasure path. Deleting a store of personal data that is no longer needed is
-- the GDPR default, not an exception. Decided by Jussi 2026-12-17; no backup kept, on purpose.
--
-- NOT TOUCHED. orders.user_id (added by 059, recorded as GDPR #3) stays: it is a pseudonymous
-- key on an existing table, and the ledger/customer-export work may use it. Idempotent.

DROP FUNCTION IF EXISTS public.audience_emails(p_audience text, p_months integer);
DROP FUNCTION IF EXISTS public.refresh_manual_customer_contact(p_months integer);
DROP FUNCTION IF EXISTS public.upsert_customer_contact(rows jsonb);
DROP TABLE IF EXISTS core.customer_contact;
