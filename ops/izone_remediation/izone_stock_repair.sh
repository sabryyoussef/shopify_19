#!/bin/bash
# Launcher: ./izone_stock_repair.sh --db DB --conf CONF [--simulate|--execute] [--i-have-owner-approval DB]
#           [--ledger /path.csv] [--only 1,2,3]
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
DB=""; CONF=""; EXEC=0; SIM=0; APPROVAL=""; LEDGER=""; ONLY=""
ODOO_BIN=${ODOO_BIN:-/opt/odoo/odoo/odoo-bin}; ODOO_PY=${ODOO_PY:-/opt/odoo/venv/bin/python3}; ODOO_USER=${ODOO_USER:-odoo}
EXTRA=${REPAIR_ODOO_ARGS:-}
while [ $# -gt 0 ]; do case "$1" in
  --db) DB=$2; shift 2;; --conf) CONF=$2; shift 2;; --execute) EXEC=1; shift;; --simulate) SIM=1; shift;;
  --i-have-owner-approval) APPROVAL=$2; shift 2;; --ledger) LEDGER=$2; shift 2;; --only) ONLY=$2; shift 2;;
  *) echo "unknown option $1" >&2; exit 2;; esac; done
[ -n "$DB" ] && [ -n "$CONF" ] || { echo "--db and --conf required" >&2; exit 2; }
if [ "$DB" = "izone_fresh" ] && [ "$APPROVAL" != "izone_fresh" ]; then
  echo "REFUSED: production DB requires --i-have-owner-approval izone_fresh" >&2; exit 3; fi
LEDGER=${LEDGER:-/tmp/izone_stock_repair_${DB}_$(date -u +%Y%m%dT%H%M%SZ).csv}
touch "$LEDGER"; chown "$ODOO_USER" "$LEDGER"
sudo -u "$ODOO_USER" env REPAIR_DB="$DB" REPAIR_EXECUTE="$EXEC" REPAIR_SIMULATE="$SIM" REPAIR_APPROVAL="$APPROVAL" REPAIR_LEDGER="$LEDGER" REPAIR_ONLY="$ONLY" \
  "$ODOO_PY" "$ODOO_BIN" shell -c "$CONF" -d "$DB" --no-http --max-cron-threads=0 --log-level=error $EXTRA < "$HERE/izone_stock_repair.py"
