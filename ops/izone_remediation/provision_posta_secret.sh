#!/bin/bash
# Provision ir.config_parameter posta.webhook_secret (and optional replay window)
# without echoing the secret to the terminal, argv, shell history or logs.
#
# Usage (root on the Odoo host):
#   sudo ./provision_posta_secret.sh --db odoo_test --conf /etc/odoo.conf
#   POSTA_WEBHOOK_SECRET=... sudo --preserve-env=POSTA_WEBHOOK_SECRET ./provision_posta_secret.sh --db DB --conf CONF
#   production additionally requires: --i-have-owner-approval izone_fresh
# Options: --max-skew N   (sets posta.webhook_max_skew_seconds; 0 disables; omit = unchanged)
#          --dry-run      (validate only, write nothing)
set -euo pipefail
DB=""; CONF=""; APPROVAL=""; SKEW=""; DRY=0
ODOO_BIN=${ODOO_BIN:-/opt/odoo/odoo/odoo-bin}
ODOO_USER=${ODOO_USER:-odoo}
while [ $# -gt 0 ]; do
  case "$1" in
    --db) DB="$2"; shift 2;;
    --conf) CONF="$2"; shift 2;;
    --i-have-owner-approval) APPROVAL="$2"; shift 2;;
    --max-skew) SKEW="$2"; shift 2;;
    --dry-run) DRY=1; shift;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac
done
[ -n "$DB" ] && [ -n "$CONF" ] || { echo "--db and --conf are required" >&2; exit 2; }
[ -r "$CONF" ] || { echo "config not readable" >&2; exit 2; }
if [ "$DB" = "izone_fresh" ] && [ "$APPROVAL" != "izone_fresh" ]; then
  echo "REFUSED: production DB requires --i-have-owner-approval izone_fresh" >&2; exit 3
fi
if [ -n "$SKEW" ] && ! [[ "$SKEW" =~ ^[0-9]+$ ]]; then echo "--max-skew must be an integer" >&2; exit 2; fi
if [ -z "${POSTA_WEBHOOK_SECRET:-}" ]; then
  [ -t 0 ] || { echo "no TTY: export POSTA_WEBHOOK_SECRET instead" >&2; exit 2; }
  read -r -s -p "Posta webhook secret: " S1; echo
  read -r -s -p "Repeat: " S2; echo
  [ "$S1" = "$S2" ] || { echo "secrets differ" >&2; exit 2; }
  POSTA_WEBHOOK_SECRET="$S1"; unset S1 S2
fi
LEN=${#POSTA_WEBHOOK_SECRET}
[ "$LEN" -ge 24 ] || { echo "secret too short (min 24 chars)" >&2; exit 2; }
case "$POSTA_WEBHOOK_SECRET" in *[[:space:]]*) echo "secret must not contain whitespace" >&2; exit 2;; esac
export POSTA_WEBHOOK_SECRET POSTA_DB="$DB" POSTA_SKEW="$SKEW" POSTA_DRY="$DRY"
set +x
sudo -u "$ODOO_USER" --preserve-env=POSTA_WEBHOOK_SECRET,POSTA_DB,POSTA_SKEW,POSTA_DRY \
  "$ODOO_BIN" shell -c "$CONF" -d "$DB" --no-http --log-level=warn <<'PY'
import os
db = os.environ["POSTA_DB"]
assert env.cr.dbname == db, "db identity mismatch"
ICP = env["ir.config_parameter"].sudo()
secret = os.environ["POSTA_WEBHOOK_SECRET"]
had = bool((ICP.get_param("posta.webhook_secret") or "").strip())
skew = os.environ.get("POSTA_SKEW") or ""
if os.environ.get("POSTA_DRY") == "1":
    print("DRY-RUN db=%s existing_secret=%s new_len=%d max_skew=%s" % (db, had, len(secret), skew or "unchanged"))
else:
    ICP.set_param("posta.webhook_secret", secret)
    if skew != "":
        ICP.set_param("posta.webhook_max_skew_seconds", skew)
    env.cr.commit()
    ok = ICP.get_param("posta.webhook_secret") == secret
    print("SET db=%s replaced_existing=%s len=%d verified=%s max_skew=%s" % (
        db, had, len(secret), ok, ICP.get_param("posta.webhook_max_skew_seconds") or "0"))
PY
unset POSTA_WEBHOOK_SECRET
