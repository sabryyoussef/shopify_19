# -*- coding: utf-8 -*-
"""Generate DRAFT journal entries for open Paymob adjustments (commission +
campaign discount) by calling the module's own ``action_generate_document``.

Env (set by paymob_generate_drafts.sh): PM_DB, PM_EXECUTE ("1"), PM_APPROVAL,
PM_LEDGER, PM_SIMULATE ("1" = write path then roll back).
Never posts: refuses when the company config has auto-post enabled and
verifies every generated move is draft. Idempotent (move per idempotency key).
"""
import csv
import os

PRODUCTION_DATABASES = {"izone_fresh"}
db = os.environ.get("PM_DB", "")
execute = os.environ.get("PM_EXECUTE") == "1"
simulate = os.environ.get("PM_SIMULATE") == "1"
approval = os.environ.get("PM_APPROVAL", "")
ledger = os.environ.get("PM_LEDGER") or "/tmp/paymob_drafts_ledger.csv"
if env.cr.dbname != db:
    raise SystemExit("REFUSED: connected db %r != --db %r" % (env.cr.dbname, db))
if db in PRODUCTION_DATABASES and approval != db:
    raise SystemExit("REFUSED: %s is production; requires --i-have-owner-approval %s" % (db, db))

Adj = env["shopify.financial.adjustment"].sudo()
Move = env["account.move"].sudo()
CATS = ("paymob_commission", "paymob_discount")
todo = Adj.search([("category", "in", CATS), ("move_id", "=", False),
                   ("state", "in", ("draft", "pending_config", "error"))], order="source_date, id")
configs = {}
for company in todo.mapped("company_id"):
    cfg = env["shopify.finance.config"].sudo().search([("company_id", "=", company.id)], limit=1)
    if not cfg:
        raise SystemExit("REFUSED: no iZone finance config for company %s" % company.id)
    if cfg.auto_post_adjustments:
        raise SystemExit("REFUSED: auto_post_adjustments is ON for company %s; drafts only" % company.id)
    configs[company.id] = cfg
    print("CONFIG company=%s journal=%s discount=%s commission=%s clearing=%s auto_generate=%s auto_post=%s" % (
        company.id, cfg.adjustment_journal_id.code,
        cfg.paymob_discount_account_id.code, cfg.paymob_commission_account_id.code,
        cfg.paymob_clearing_account_id.code, cfg.auto_generate_adjustments, cfg.auto_post_adjustments))

def key_moves(key):
    return Move.search([("shopify_adjustment_key", "=", key)])

rows = []
for a in todo:
    existing = key_moves(a.idempotency_key)
    rows.append({"adjustment_id": a.id, "key": a.idempotency_key, "category": a.category,
                 "direction": a.direction, "amount": a.amount, "source_date": a.source_date,
                 "order": a.sale_order_id.name or "", "state_before": a.state,
                 "existing_moves": len(existing)})
summary = {}
for r in rows:
    k = (r["category"], r["direction"])
    c, s = summary.get(k, (0, 0.0))
    summary[k] = (c + 1, round(s + r["amount"], 2))
for k, (c, s) in sorted(summary.items()):
    print("OPEN %s %s count=%s total=%.2f" % (k[0], k[1], c, s))
if rows:
    print("DATES %s..%s existing_moves_for_keys=%s" % (min(r["source_date"] for r in rows),
          max(r["source_date"] for r in rows), sum(r["existing_moves"] for r in rows)))

if execute or simulate:
    todo.action_generate_document()
    env.flush_all()
    by_id = {r["adjustment_id"]: r for r in rows}
    bad = []
    for a in todo:
        r = by_id[a.id]
        moves = key_moves(a.idempotency_key)
        r.update({"state_after": a.state, "move": a.move_id.id or "", "move_name": a.move_id.name or "", "move_state": a.move_id.state or "",
                  "move_date": a.move_id.date or "", "moves_for_key": len(moves),
                  "lines": " | ".join("%s Dr%.2f Cr%.2f" % (l.account_id.code, l.debit, l.credit)
                                      for l in a.move_id.line_ids)})
        if a.move_id and a.move_id.state != "draft":
            bad.append((a.id, "posted"))
        if len(moves) > 1:
            bad.append((a.id, "duplicate"))
        if a.move_id and abs(sum(a.move_id.line_ids.mapped("debit")) - a.amount) > 0.005:
            bad.append((a.id, "amount"))
    gen = [r for r in rows if r.get("move")]
    for k in sorted(summary):
        sel = [r for r in gen if (r["category"], r["direction"]) == k]
        print("GENERATED %s %s count=%s total=%.2f draft=%s" % (k[0], k[1], len(sel),
              sum(r["amount"] for r in sel), sum(1 for r in sel if r["move_state"] == "draft")))
    states = {}
    for r in rows:
        states[r["state_after"]] = states.get(r["state_after"], 0) + 1
    print("STATES_AFTER %s" % states)
    if bad:
        print("VERIFY_FAILED %s" % bad[:10])
        env.cr.rollback()
        raise SystemExit(5)
    print("VERIFY_OK all draft, one move per key, amounts match")

cols = ["adjustment_id", "key", "order", "category", "direction", "amount", "source_date", "state_before",
        "existing_moves", "state_after", "move", "move_name", "move_state", "move_date", "moves_for_key", "lines"]
with open(ledger, "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
if execute and not simulate:
    env.cr.commit()
    print("COMMITTED")
else:
    env.cr.rollback()
    print("ROLLED BACK (%s)" % ("simulate" if simulate else "dry-run"))
