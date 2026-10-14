# iZone finance, reconciliation, gift box and import tools (connector 19.0.1.9.15)

Status: implemented in an isolated working copy, **not deployed, not committed,
never run against a database**. Every document-generating path is off or
draft-only by default.

## Components

| Area | Model(s) | Entry points | Default safety |
|---|---|---|---|
| Settings | `shopify.finance.config` (one per company) | Shopify > Configuration > iZone Finance Settings | auto-generate OFF, auto-post OFF, undelivered policy `flag_only`, auto-evaluate OFF, gift box policy `block` |
| Adjustments / credit notes | `shopify.financial.adjustment`, `account.move.shopify_adjustment_key` (unique) | Finance & Reconciliation > Adjustments | draft documents; unique key per external txn / shipment / order |
| 1. Paymob reconciliation | `shopify.paymob.reconciliation` | `ingest_transaction(values)`, `sync_from_paymob_mirror()`, cron (inactive) | idempotent per Paymob transaction id; stores Gross / Fee / Net; compares **Gross** to order total |
| 2. Gift box | `product.template.izone_is_gift_box`, `shopify.gift.box.component`, `shopify.gift.box.consumption` | stock move validation | one consumption per origin move and direction |
| 3. Historical import | `shopify.historical.import.batch/line` | Finance & Reconciliation > Historical Imports | dry run by default; real runs make DRAFT invoices/bills only |
| 4. Shipping / undelivered | `shopify.shipping.cost.line`, `sale.order.izone_shipment_outcome` | `record_actual_shipping_cost()`, `import_carrier_statement_csv(dry_run=True)`, `_izone_evaluate_undelivered_shipping()`, cron (inactive) | flag only; draft credit notes only if the policy is changed, never auto-posted |
| 5. Closing inventory | `shopify.closing.inventory.batch/line` | Finance & Reconciliation > Closing Inventory | dry run only; apply blocked unless ICP `shopify.closing_inventory.allow_apply` = `1` |

The pure business rules live in `services/izone_finance_core.py` (no Odoo
imports). They are tested by `tests/pure/test_izone_finance_core.py`
(`python3 -m unittest discover -s tests/pure`).

## Adjustment categories and idempotency keys

| Category | Key | Document |
|---|---|---|
| A. Paymob electronic-payment discount (gross customer payment < order total) | `paymob:discount:<paymob txn id>` | customer credit note (`out_refund`) against the posted invoice, linked by `reversed_entry_id`; account = settings "Paymob discount account"; no tax. **Never** use Paymob fees as this difference. |
| A'. Over-collection (gross > order total) | same key | state `review`, no document |
| B. Paymob commission | `paymob:commission:<paymob txn id>` | misc. entry: Dr commission expense, Cr Paymob clearing. Skipped when the order already models the gateway fee (`shopify.payment.gateway.fee_apply_mode` line_item / invoice_discount, or `sale.order.shopify_gateway_fee`). Fees are expense, never a customer discount. |
| C. Carrier (Bosta) shipping fee difference | `shipping:<carrier>:<shipment ref>` | misc. entry: Dr shipping expense / Cr carrier payable (reversed for a decrease) |
| Undelivered shipping | `undelivered:shipping:<sale order id>` | policy `flag_only`: review record only. Policy `draft_credit_note`: draft `out_refund` for (invoiced shipping minus shipping already credited) |

**Amount breakdown (required):** Gross Customer Payment = Net Paymob Settlement + Paymob Fees.
Example: order 1,000 / customer paid 1,000 / fee 25 / net 975 → **matched** (not an amount difference).
Sale order shows `paymob_gross_payment`, `paymob_fee_amount`, `paymob_net_settlement`.
Ingest accepts Paymob Accept gross (`amount`) + `fee_amount` + optional `net_amount`, or settlement-shaped `net_amount` + `fee_amount`, or `amount_is_net=True`.

A document is never created twice. The key is unique on both the adjustment
and `account.move`, and generation re-links an existing move that has the same key.

## Undelivered policy (DECISION REQUIRED)

The repository does not document the "agreed treatment". The implemented
behaviour is the most conservative one:

- Only terminal outcomes count: cancelled, rejected, returned. A failed
  attempt may be re-delivered, so nothing happens.
- No posted invoice means nothing to correct.
- COD already collected leads to a flag only (a refund decision is needed).
- Shipping that was already credited is subtracted. This covers Shopify
  refunds with a "Shipping refund" line and full cancel reversals.
- Default: flag only. Credit notes are created only when the policy is
  switched to `draft_credit_note`, and they stay draft.

Finance must confirm the policy, the VAT treatment of the credited shipping
(currently credited without tax), and whether carrier return fees are charged.

## CSV schemas

Historical sales (`kind = sale`):
`source_ref,date,amount[,order_name,customer,currency,description,sku,quantity]`

Historical expenses (`kind = expense`):
`source_ref,date,amount,expense_account_code[,vendor,currency,description,tax_code]`

- Accepted dates: `YYYY-MM-DD`, `DD/MM/YYYY`, `DD-MM-YYYY`, `YYYY/MM/DD`. US `M/D/Y` is rejected.
- Periods: historical = up to 2026-08-31. September = 2026-09-01..30. Rows after 2026-09-30 are rejected.
- Dedupe key: `hist:<kind>:<source_system>:<source_ref>`.
- Amounts are imported as untaxed single-line documents, and the created documents stay draft.

Carrier statement: `shipment_ref,actual_fee[,order_ref,statement_ref,statement_date,expected_fee]`

Closing inventory count: `sku,qty` (extra columns are ignored). SKU matching uses
`product.default_code`. SKUs are trimmed, inner whitespace is collapsed and
matching is case-insensitive. Duplicate SKUs in Odoo and in the report are
reported and never adjusted.

## Missing external contracts / data

1. **Paymob to Shopify order linkage.** Shopify order transactions do not
   carry the Paymob transaction or order id in the stored fixtures. It is
   assumed that the Paymob `merchant_order_id` equals the Shopify order
   name/number or id. This assumption must be confirmed with a sample of real
   Paymob transactions (merchant_order_id format).
2. **Paymob real-time callback to Odoo.** There is no webhook URL, HMAC field
   list or payload sample for Shopify-initiated Paymob payments. Only the
   Odoo `payment_paymob` callback exists, and it only handles Odoo
   `payment.transaction` references. Reconciliation currently runs from the
   `petspot_paymob_sync` mirror, which is filled from Paymob's transaction
   inquiry API by that module's manual sync. That mirror has no cron.
3. **Bosta.** There is no API, webhook or statement format in the repo or on
   the server. Actual fees enter through the CSV or `record_actual_shipping_cost()`.
4. **Commission accounting decision.** See `docs/wp70/PAYMOB_FEES_ACCOUNTING_OPTIONS.md`, which is still open.
5. **Historical source files and the October count file.** None were found on the server.

## Deployment (later, after approval)

1. Review the patch `izone-finance-20260928.patch`.
2. Apply it to the live tree in a maintenance window: `patch -p1 --dry-run`, then `patch -p1`.
3. Upgrade on staging first: `-u custom_odoo_shopify_connector`, then run
   `--test-tags /custom_odoo_shopify_connector:izone_finance`.
4. Upgrade production (new tables and columns, version 19.0.1.9.15), then restart Odoo.
5. Configure iZone Finance Settings. Keep the crons inactive until the settings have been reviewed.
