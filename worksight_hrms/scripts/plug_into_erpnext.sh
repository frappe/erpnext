#!/usr/bin/env bash
set -euo pipefail

# Zero-touch installer for plugging `worksight_hrms` into a new or existing ERPNext + HRMS Frappe Bench.
# Works whether cloned from the standalone `worksight-hrms` branch or inside `ERPnext_Master/worksight_hrms`.

BENCH_DIR="${BENCH_DIR:-}"
SITE_NAME="${FRAPPE_SITE:-}"
ENV_FILE=""
API_BASE_URL=""
API_KEY=""
COMPANY=""
TIMEZONE=""
AWAY_AFTER=""
PUBLIC_URL=""
WEBHOOK_SECRET=""
BEARER_TOKEN=""
REGISTER_WEBHOOK=0
RUN_SYNC=0
FROM_DATE=""
TO_DATE=""
SKIP_SCHEDULER=0
COPY_APP=0
RELINK=0
RESTART_BENCH=0
INSTALL_HRMS=0
HRMS_BRANCH="version-16"

usage() {
  cat <<'EOF'
Usage: plug_into_erpnext.sh [options]

Plug `worksight_hrms` from a cloned directory into an ERPNext + HRMS Frappe Bench site.

Options:
  --bench-dir <path>      Path to Frappe Bench directory (auto-detected if omitted)
  --site <site_name>      Target ERPNext site (auto-detected if only 1 site or default_site set)
  --env-file <path>       Optional .env file with WORKSIGHT_* overrides (defaults to ./.env if present)
  --api-key <key>         WorkSight API Key (ws_live_...)
  --api-base-url <url>    WorkSight API Base URL (default: https://worksight.hashnate.com/api/v1)
  --company <name>        Default Company in WorkSight Settings (must already exist in ERPNext)
  --timezone <iana>       Default Office Timezone (e.g. Asia/Colombo)
  --away-after <mins>     Away threshold in minutes (1-120, default: 1)
  --public-url <https>    Public HTTPS URL of this ERPNext site for live webhook registration
  --webhook-secret <sec>  Explicit webhook secret (optional; auto-saved by --register-webhook)
  --bearer-token <tok>    Optional Bearer token for webhook authentication
  --register-webhook      Register live HTTPS webhook with WorkSight (requires --api-key and --public-url)
  --sync                  Run initial sync_all after installation (requires --api-key)
  --from-date <YYYY-MM-DD> Sync start date (used with --sync, default: 7 days ago)
  --to-date <YYYY-MM-DD>   Sync end date (used with --sync, default: today)
  --copy                  Copy app into bench/apps instead of symlinking
  --relink                Replace existing bench/apps/worksight_hrms link/folder before migrating
  --skip-scheduler        Do not run `bench --site <site> enable-scheduler`
  --install-hrms          Download (if missing) and install `hrms` before `worksight_hrms`
  --hrms-branch <branch>  Git branch to use when downloading `hrms` (default: version-16)
  --restart               Run `bench restart` after installation
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bench-dir) BENCH_DIR="$2"; shift 2 ;;
    --site) SITE_NAME="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --api-key) API_KEY="$2"; shift 2 ;;
    --api-base-url) API_BASE_URL="$2"; shift 2 ;;
    --company) COMPANY="$2"; shift 2 ;;
    --timezone) TIMEZONE="$2"; shift 2 ;;
    --away-after) AWAY_AFTER="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    --webhook-secret) WEBHOOK_SECRET="$2"; shift 2 ;;
    --bearer-token) BEARER_TOKEN="$2"; shift 2 ;;
    --register-webhook) REGISTER_WEBHOOK=1; shift ;;
    --sync) RUN_SYNC=1; shift ;;
    --from-date) FROM_DATE="$2"; shift 2 ;;
    --to-date) TO_DATE="$2"; shift 2 ;;
    --copy) COPY_APP=1; shift ;;
    --relink) RELINK=1; shift ;;
    --skip-scheduler) SKIP_SCHEDULER=1; shift ;;
    --install-hrms) INSTALL_HRMS=1; shift ;;
    --hrms-branch) HRMS_BRANCH="$2"; shift 2 ;;
    --restart) RESTART_BENCH=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ ! -f "$APP_DIR/pyproject.toml" || ! -f "$APP_DIR/worksight_hrms/hooks.py" ]]; then
  echo "Error: Expected worksight_hrms app root at $APP_DIR (missing pyproject.toml or hooks.py)." >&2
  exit 1
fi

detect_bench_dir() {
  if [[ -n "$BENCH_DIR" ]]; then
    echo "$BENCH_DIR"
    return 0
  fi

  local probe
  probe="$(pwd)"
  for _ in 1 2 3 4; do
    if [[ -d "$probe/sites" && -d "$probe/apps" ]]; then
      echo "$probe"
      return 0
    fi
    probe="$(dirname "$probe")"
  done

  for candidate in "$HOME/frappe-bench" "/home/frappe/frappe-bench" "/opt/frappe/frappe-bench"; do
    if [[ -d "$candidate/sites" && -d "$candidate/apps" ]]; then
      echo "$candidate"
      return 0
    fi
  done

  return 1
}

if ! BENCH_DIR="$(detect_bench_dir)"; then
  echo "Error: Could not auto-detect Frappe Bench directory. Pass --bench-dir /path/to/frappe-bench" >&2
  exit 1
fi
BENCH_DIR="$(cd "$BENCH_DIR" && pwd)"

detect_site() {
  if [[ -n "$SITE_NAME" ]]; then
    echo "$SITE_NAME"
    return 0
  fi
  if [[ -f "$BENCH_DIR/sites/currentsite.txt" ]]; then
    local cur
    cur="$(tr -d '[:space:]' < "$BENCH_DIR/sites/currentsite.txt")"
    if [[ -n "$cur" && -d "$BENCH_DIR/sites/$cur" ]]; then
      echo "$cur"
      return 0
    fi
  fi
  if [[ -f "$BENCH_DIR/sites/common_site_config.json" ]]; then
    local def
    def="$(python3 -c 'import json, sys; print((json.load(open(sys.argv[1])) or {}).get("default_site") or "")' "$BENCH_DIR/sites/common_site_config.json" 2>/dev/null || true)"
    if [[ -n "$def" && -d "$BENCH_DIR/sites/$def" ]]; then
      echo "$def"
      return 0
    fi
  fi

  local -a found=()
  for d in "$BENCH_DIR/sites"/*; do
    if [[ -d "$d" && -f "$d/site_config.json" ]]; then
      found+=("$(basename "$d")")
    fi
  done
  if [[ ${#found[@]} -eq 1 ]]; then
    echo "${found[0]}"
    return 0
  fi
  return 1
}

if ! SITE_NAME="$(detect_site)"; then
  echo "Error: Could not auto-detect target ERPNext site. Pass --site <site_name>." >&2
  exit 1
fi

if [[ ! -d "$BENCH_DIR/sites/$SITE_NAME" ]]; then
  echo "Error: Site '$SITE_NAME' not found under $BENCH_DIR/sites." >&2
  exit 1
fi

# Load optional .env file before applying explicit CLI flags
if [[ -z "$ENV_FILE" && -f "$APP_DIR/.env" ]]; then
  ENV_FILE="$APP_DIR/.env"
fi
if [[ -n "$ENV_FILE" ]]; then
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "Error: Env file not found: $ENV_FILE" >&2
    exit 1
  fi
  echo "--- Loading environment overrides from $ENV_FILE ---"
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

# CLI flags take precedence over .env / shell env
[[ -n "$API_BASE_URL" ]] && export WORKSIGHT_API_BASE_URL="$API_BASE_URL"
[[ -n "$API_KEY" ]] && export WORKSIGHT_API_KEY="$API_KEY"
[[ -n "$COMPANY" ]] && export WORKSIGHT_DEFAULT_COMPANY="$COMPANY"
[[ -n "$TIMEZONE" ]] && export WORKSIGHT_DEFAULT_TIMEZONE="$TIMEZONE"
[[ -n "$AWAY_AFTER" ]] && export WORKSIGHT_AWAY_AFTER_MINUTES="$AWAY_AFTER"
[[ -n "$PUBLIC_URL" ]] && export WORKSIGHT_PUBLIC_WEBHOOK_URL="$PUBLIC_URL"
[[ -n "$WEBHOOK_SECRET" ]] && export WORKSIGHT_WEBHOOK_SECRET="$WEBHOOK_SECRET"
[[ -n "$BEARER_TOKEN" ]] && export WORKSIGHT_BEARER_TOKEN="$BEARER_TOKEN"

cd "$BENCH_DIR"

echo "=== Plugging WorkSight HRMS into Bench: $BENCH_DIR (Site: $SITE_NAME) ==="

INSTALLED_APPS="$(bench --site "$SITE_NAME" list-apps)"
if [[ "$INSTALL_HRMS" -eq 1 ]] && ! printf '%s\n' "$INSTALLED_APPS" | grep -qx "hrms"; then
  if [[ ! -d "$BENCH_DIR/apps/hrms" ]]; then
    echo "--- Downloading Frappe HRMS ($HRMS_BRANCH) ---"
    bench get-app --branch "$HRMS_BRANCH" --skip-assets hrms
  fi
  echo "--- Installing hrms on $SITE_NAME ---"
  bench --site "$SITE_NAME" install-app hrms
  INSTALLED_APPS="$(bench --site "$SITE_NAME" list-apps)"
fi

for req in erpnext hrms; do
  if ! printf '%s\n' "$INSTALLED_APPS" | grep -qx "$req"; then
    echo "Error: Required app '$req' is not installed on site '$SITE_NAME'." >&2
    if [[ "$req" == "hrms" && ! -d "$BENCH_DIR/apps/hrms" ]]; then
      echo "Download and install HRMS (v16) first:" >&2
      echo "  bench get-app --branch $HRMS_BRANCH --skip-assets hrms" >&2
      echo "  bench --site $SITE_NAME install-app hrms" >&2
      echo "Or re-run this script with --install-hrms (uses --branch $HRMS_BRANCH)." >&2
    else
      echo "Install prerequisites first: bench --site $SITE_NAME install-app $req" >&2
    fi
    exit 1
  fi
done

ensure_app_in_bench() {
  local target_app="$BENCH_DIR/apps/worksight_hrms"
  if [[ -e "$target_app" || -L "$target_app" ]]; then
    if [[ "$RELINK" -eq 1 ]]; then
      echo "--- Removing existing $target_app (--relink) ---"
      rm -rf "$target_app"
    else
      echo "--- worksight_hrms already present in $BENCH_DIR/apps ---"
      return 0
    fi
  fi

  if [[ -d "$APP_DIR/.git" && "$COPY_APP" -eq 0 ]]; then
    echo "--- Linking standalone git app into bench via bench get-app --soft-link ---"
    bench get-app --soft-link "$APP_DIR"
    return 0
  fi

  if [[ "$COPY_APP" -eq 1 ]]; then
    echo "--- Copying worksight_hrms into $target_app ---"
    mkdir -p "$target_app"
    cp -a "$APP_DIR/." "$target_app/"
  else
    echo "--- Symlinking $APP_DIR -> $target_app ---"
    ln -s "$APP_DIR" "$target_app"
  fi

  local pip_bin="$BENCH_DIR/env/bin/pip"
  if [[ -x "$pip_bin" ]]; then
    echo "--- Installing worksight_hrms into bench virtualenv ---"
    "$pip_bin" install -q -e "$target_app" || "$pip_bin" install -q --no-build-isolation -e "$target_app"
  else
    echo "Warning: $pip_bin not found; skipping pip install -e" >&2
  fi

  local apps_txt="$BENCH_DIR/sites/apps.txt"
  touch "$apps_txt"
  if ! grep -qx "worksight_hrms" "$apps_txt"; then
    printf '\nworksight_hrms\n' >> "$apps_txt"
    # Strip any blank lines added
    python3 -c 'p=open(__import__("sys").argv[1]); lines=[l.strip() for l in p if l.strip()]; open(__import__("sys").argv[1],"w").write("\n".join(lines)+"\n")' "$apps_txt"
  fi
}

ensure_app_in_bench

if ! printf '%s\n' "$INSTALLED_APPS" | grep -qx "worksight_hrms"; then
  echo "--- Installing worksight_hrms on $SITE_NAME ---"
  bench --site "$SITE_NAME" install-app worksight_hrms
fi

echo "--- Running bench migrate on $SITE_NAME ---"
bench --site "$SITE_NAME" migrate

echo "--- Building worksight_hrms Desk assets ---"
bench build --app worksight_hrms || true

if [[ "$SKIP_SCHEDULER" -eq 0 ]]; then
  echo "--- Enabling scheduler on $SITE_NAME ---"
  bench --site "$SITE_NAME" enable-scheduler
fi

if [[ "$REGISTER_WEBHOOK" -eq 1 ]]; then
  if [[ -z "${WORKSIGHT_API_KEY:-}" ]]; then
    echo "Error: --register-webhook requires --api-key or WORKSIGHT_API_KEY." >&2
    exit 1
  fi
  KWARGS="$(python3 -c 'import json, os; print(json.dumps({"public_url": os.environ.get("WORKSIGHT_PUBLIC_WEBHOOK_URL") or None, "away_after_min": int(os.environ.get("WORKSIGHT_AWAY_AFTER_MINUTES") or 1)}))')"
  echo "--- Registering live WorkSight webhook ---"
  bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.services.worksight_client.register_worksight_webhook --kwargs "$KWARGS"
fi

if [[ "$RUN_SYNC" -eq 1 ]]; then
  if [[ -z "${WORKSIGHT_API_KEY:-}" ]]; then
    echo "Error: --sync requires --api-key or WORKSIGHT_API_KEY." >&2
    exit 1
  fi
  KWARGS="$(python3 -c 'import json, sys; print(json.dumps({"from_date": sys.argv[1] or None, "to_date": sys.argv[2] or None, "process_auto_attendance": 1, "finalize_today": 0}))' "$FROM_DATE" "$TO_DATE")"
  echo "--- Running initial WorkSight sync_all ---"
  bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.services.worksight_client.sync_all --kwargs "$KWARGS"
fi

echo "--- Clearing cache & verifying plugin readiness ---"
bench --site "$SITE_NAME" clear-cache
bench --site "$SITE_NAME" execute worksight_hrms.worksight_hrms.install.verify_plugin_setup

if [[ "$RESTART_BENCH" -eq 1 ]]; then
  echo "--- Restarting bench ---"
  bench restart
fi

echo ""
echo "WorkSight HRMS is plugged into '$SITE_NAME'!"
echo "Open Desk Workspace: /app/worksight-hrms (or /desk/worksight-hrms on Frappe v16+)"
echo "Open Settings:       /app/worksight-settings (or /desk/worksight-settings)"
