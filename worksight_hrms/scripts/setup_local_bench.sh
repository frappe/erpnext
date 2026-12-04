#!/usr/bin/env bash
set -euo pipefail

BENCH_DIR=""
SITE_NAME=""
MODE="import-json"
COMPANY=""
WEBHOOK_SECRET="worksight-local-test-secret"
ADMIN_PASSWORD=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bench-dir) BENCH_DIR="$2"; shift 2 ;;
    --site) SITE_NAME="$2"; shift 2 ;;
    --mode) MODE="$2"; shift 2 ;;
    --company) COMPANY="$2"; shift 2 ;;
    --webhook-secret) WEBHOOK_SECRET="$2"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="$2"; shift 2 ;;
    -h|--help)
      cat <<'EOF'
Usage: setup_local_bench.sh --site <site_name> [options]

Options:
  --bench-dir <path>       Path to Frappe Bench directory (auto-detected if run inside bench)
  --site <site_name>       Target site name (e.g. test.localhost or erpnext.localhost)
  --mode <mode>            import-json (default), db-restore, app-only, or plugin
  --company <name>         Optional existing Company name to remap records into (import-json mode)
  --webhook-secret <sec>   Local webhook secret (default: worksight-local-test-secret)
  --admin-password <pwd>   Reset Administrator password after db-restore (e.g. admin)
EOF
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "$SITE_NAME" ]]; then
  echo "Error: --site is required (e.g. --site test.localhost)" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -z "$BENCH_DIR" ]]; then
  if [[ -d "./sites" && -d "./apps" ]]; then
    BENCH_DIR="$(pwd)"
  elif [[ -d "$HOME/frappe-bench/sites" ]]; then
    BENCH_DIR="$HOME/frappe-bench"
  else
    echo "Error: Could not find bench directory. Pass --bench-dir /path/to/frappe-bench" >&2
    exit 1
  fi
fi

cd "$BENCH_DIR"

if [[ ! -e "apps/worksight_hrms" ]]; then
  if [[ -d "$APP_DIR/.git" ]]; then
    echo "--- Linking worksight_hrms into bench ($BENCH_DIR) ---"
    bench get-app --soft-link "$APP_DIR"
  else
    echo "--- Symlinking $APP_DIR -> $BENCH_DIR/apps/worksight_hrms ---"
    ln -s "$APP_DIR" "$BENCH_DIR/apps/worksight_hrms"
    if [[ -x "$BENCH_DIR/env/bin/pip" ]]; then
      "$BENCH_DIR/env/bin/pip" install -q -e "$BENCH_DIR/apps/worksight_hrms" || "$BENCH_DIR/env/bin/pip" install -q --no-build-isolation -e "$BENCH_DIR/apps/worksight_hrms"
    fi
    touch "$BENCH_DIR/sites/apps.txt"
    if ! grep -qx "worksight_hrms" "$BENCH_DIR/sites/apps.txt"; then
      printf '\nworksight_hrms\n' >> "$BENCH_DIR/sites/apps.txt"
      python3 -c 'p=open(__import__("sys").argv[1]); lines=[l.strip() for l in p if l.strip()]; open(__import__("sys").argv[1],"w").write("\n".join(lines)+"\n")' "$BENCH_DIR/sites/apps.txt"
    fi
  fi
fi

if ! bench --site "$SITE_NAME" list-apps | grep -qx "worksight_hrms"; then
  echo "--- Installing worksight_hrms on $SITE_NAME ---"
  bench --site "$SITE_NAME" install-app worksight_hrms
fi

echo "--- Running bench migrate on $SITE_NAME ---"
bench --site "$SITE_NAME" migrate

if [[ "$MODE" == "db-restore" ]]; then
  BACKUP_FILE="$APP_DIR/local_test_data/erpnext_worksight_sanitized.sql.gz"
  if [[ ! -f "$BACKUP_FILE" ]]; then
    echo "Error: Missing sanitized backup at $BACKUP_FILE" >&2
    exit 1
  fi
  echo "--- Restoring full sanitized database backup onto $SITE_NAME ---"
  bench --site "$SITE_NAME" restore "$BACKUP_FILE"
  bench --site "$SITE_NAME" migrate

  KWARGS=$(python3 -c 'import json, sys; print(json.dumps({"webhook_secret": sys.argv[1], "admin_password": sys.argv[2] or None}))' "$WEBHOOK_SECRET" "$ADMIN_PASSWORD")
  echo "--- Configuring local test defaults (webhook_secret & sanitized settings) ---"
  bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.services.local_snapshot.configure_local_test_defaults --kwargs "$KWARGS"
elif [[ "$MODE" == "import-json" ]]; then
  SNAPSHOT_FILE="$APP_DIR/local_test_data/erpnext_worksight_snapshot.json"
  if [[ ! -f "$SNAPSHOT_FILE" ]]; then
    echo "Error: Missing snapshot file at $SNAPSHOT_FILE" >&2
    exit 1
  fi
  KWARGS=$(python3 -c 'import json, sys; print(json.dumps({"snapshot_path": sys.argv[1], "target_company": sys.argv[2] or None, "webhook_secret": sys.argv[3]}))' "$SNAPSHOT_FILE" "$COMPANY" "$WEBHOOK_SECRET")
  echo "--- Importing all records from $SNAPSHOT_FILE into $SITE_NAME ---"
  bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.services.local_snapshot.import_snapshot --kwargs "$KWARGS"
elif [[ "$MODE" == "app-only" || "$MODE" == "plugin" ]]; then
  echo "--- Skipping data import (--mode $MODE) ---"
  bench build --app worksight_hrms || true
  bench --site "$SITE_NAME" enable-scheduler || true
  bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.install.verify_plugin_setup
else
  echo "Error: Unsupported --mode '$MODE'. Use import-json, db-restore, app-only, or plugin." >&2
  exit 1
fi

echo ""
echo "Setup complete for site: $SITE_NAME"
echo "Next steps:"
echo "  1. Start bench: bench start"
echo "  2. Test HMAC webhook locally:"
echo "     python3 \"$APP_DIR/scripts/test_local_webhook.py\" --base-url http://localhost:8000 --employee-code WS-DUMMY-101 --webhook-secret \"$WEBHOOK_SECRET\""
echo "  3. Open Desk: http://localhost:8000/desk/worksight-settings"
