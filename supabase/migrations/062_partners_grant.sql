-- Explicit read grants for the BI chatbot on the ledger tables (2026-12-17).
--
-- Migration 061 created core.ledger_orders, core.ledger_rows and core.partners and assumed
-- core's default privileges (migration 022) would let bi_chatbot_readonly read them. Verified
-- live 2026-12-17: false for all three -- the defaults apply only to objects created by the
-- role that set them. public.ledger_order_economics is security_invoker, so the BI role was
-- refused even on the view ("permission denied for table ledger_orders").
--
-- The BI chatbot also reads core.ledger_rows directly (task_type x recipient x status), not
-- only the order-level view. No personal data in any of the three: order ids, companies,
-- money, statuses; the customer key is never stored (see 061).
--
-- Applied to production by hand the same day; this file records it. Idempotent.

GRANT USAGE ON SCHEMA core TO bi_chatbot_readonly;
GRANT SELECT ON core.ledger_orders, core.ledger_rows, core.partners TO bi_chatbot_readonly;
