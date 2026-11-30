#!/bin/bash

set -eo pipefail

export PATH="$HOME/pilot/bin:$HOME/.local/bin:$PATH"
export UV_PYTHON="${UV_PYTHON:-3.14}"

# Global config, since Pilot overrides GIT_CONFIG_* for its own git calls. The helper reads the
# token from the environment, so it is never written to disk.
ci_github_token=${CI_GITHUB_TOKEN:-${GITHUB_TOKEN:-}}
if [ -n "$ci_github_token" ]; then
    export CI_GITHUB_TOKEN="$ci_github_token"
    git config --global credential.https://github.com.username x-access-token
    git config --global credential.https://github.com.helper \
        '!f() { test "$1" = get && echo "password=$CI_GITHUB_TOKEN"; }; f'
fi
export GIT_TERMINAL_PROMPT=0

# FRAPPE_BRANCH may be a commit sha (repository_dispatch); Pilot pins it on develop.
frappeuser=${FRAPPE_USER:-frappe}
frappebranch=${FRAPPE_BRANCH:-develop}
frappecommit=""
if [[ "$frappebranch" =~ ^[0-9a-f]{40}$ ]]; then
    frappecommit=$frappebranch
    frappebranch=develop
fi

if [ "$DB" = postgres ] && ! command -v uv >/dev/null; then
    curl -fsSL https://astral.sh/uv/install.sh | sh
fi
if [ "$DB" = postgres ]; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq redis-server libmariadb-dev
fi
mkdir -p "$HOME/pilot"
pilot_tarball=${RUNNER_TEMP:-/tmp}/pilot.tar.gz
curl -fsSL -o "$pilot_tarball" https://github.com/frappe/pilot/releases/download/v1.0.0-rc.5/pilot.tar.gz
echo "a77380b032344e132cac04b0c8c3ac111a7c6f16df5f70b8bef48cd800f9cc74  $pilot_tarball" | sha256sum --check --strict -
tar -xzf "$pilot_tarball" -C "$HOME/pilot"

mariadb_server=false
if [ "$DB" = mariadb ] && [ "${TYPE:-}" = server ]; then
    mariadb_server=true
    uv venv "$HOME/pilot/.admin-venv"
    uv pip install --python "$HOME/pilot/.admin-venv/bin/python" -r "$HOME/pilot/pyproject.toml" --extra admin
fi

pilot new frappe-bench --frappe-branch "$frappebranch" --database "$DB" --admin-password 'PilotAdmin123!'
bench_toml="$HOME/pilot/benches/frappe-bench/bench.toml"
sed -i "s|\"https://github.com/frappe/frappe\"|\"https://github.com/${frappeuser}/frappe\"|" "$bench_toml"
grep -qF "\"https://github.com/${frappeuser}/frappe\"" "$bench_toml"
pilot -b frappe-bench set-bench-config python "$(command -v python)"
pilot -b frappe-bench set-bench-config admin_allow_site_to_pilot_communication false
pilot -b frappe-bench set-bench-config watch_apps_js false
pilot -b frappe-bench set-bench-config "${DB}_existing" true
pilot -b frappe-bench set-bench-config "${DB}_host" 127.0.0.1
if [ "$DB" = postgres ]; then
    pilot -b frappe-bench set-bench-config postgres_port 5432
    pilot -b frappe-bench set-bench-config postgres_admin_user postgres
    pilot -b frappe-bench set-bench-config postgres_password travis
else
    pilot -b frappe-bench set-bench-config mariadb_port 3306
    pilot -b frappe-bench set-bench-config mariadb_admin_user root
    pilot -b frappe-bench set-bench-config mariadb_password root
fi
pilot -b frappe-bench init --skip-frontend ${frappecommit:+--commit "$frappecommit"}
if [ "$DB" = postgres ]; then
    if ! command -v wkhtmltopdf >/dev/null; then
        wget -qO /tmp/wkhtmltox.deb https://github.com/wkhtmltopdf/packaging/releases/download/0.12.6.1-2/wkhtmltox_0.12.6.1-2.jammy_amd64.deb
        sudo apt-get install -y -qq /tmp/wkhtmltox.deb
    fi
fi
if [ "$DB" = postgres ] || "$mariadb_server"; then
    pilot -b frappe-bench frappe setup-chrome
fi

printf '[client]\nskip-ssl\n' > "$HOME/.my.cnf"
cd "$HOME/pilot/benches/frappe-bench"

git config --global --add safe.directory "$GITHUB_WORKSPACE"
git config --global --add safe.directory "$GITHUB_WORKSPACE/.git"

# By commit: a pull_request checkout is a detached merge commit with no branch to clone.
erpnext_commit=$(git -C "$GITHUB_WORKSPACE" rev-parse HEAD)
if [ "$DB" = postgres ] || "$mariadb_server"; then
    pilot get-app https://github.com/frappe/payments --branch develop --skip-assets
fi
pilot get-app "$GITHUB_WORKSPACE" --branch "$erpnext_commit" --skip-assets

if [ "$DB" = mariadb ] && ! "$mariadb_server"; then
    mkdir -p sites/test_site
    jq 'del(.install_apps)' "$GITHUB_WORKSPACE/.github/helper/site_config_mariadb.json" > sites/test_site/site_config.json
    printf 'frappe\nerpnext\n' > sites/apps.txt
    mariadb -h 127.0.0.1 -u root -proot <<'SQL'
SET GLOBAL character_set_server = 'utf8mb4', GLOBAL collation_server = 'utf8mb4_unicode_ci';
CREATE USER 'test_frappe'@'%' IDENTIFIED BY 'test_frappe';
CREATE DATABASE test_frappe;
GRANT ALL PRIVILEGES ON test_frappe.* TO 'test_frappe'@'%';
SQL
    exit 0
fi

if "$mariadb_server"; then
    pilot -b frappe-bench setup requirements
fi
uv pip install --python env/bin/python -e "apps/frappe[test]"

if "$mariadb_server"; then
    pilot_log=${RUNNER_TEMP:-/tmp}/pilot.log
    pilot -b frappe-bench start > "$pilot_log" 2>&1 &
    curl --fail --silent --show-error --retry 30 --retry-connrefused --retry-delay 1 \
        http://127.0.0.1:7000/api/v1/health || { cat "$pilot_log"; exit 1; }
else
    bash "$GITHUB_WORKSPACE/.github/helper/start-redis.sh"
fi

if [ ! -f sites/assets/assets.json ]; then
    mkdir -p sites/assets
    printf '{}\n' > sites/assets/assets.json
fi
pilot build --apps frappe payments erpnext
pilot new-site test_site --admin-password admin --apps frappe payments erpnext --skip-assets
# Pilot enables the scheduler on new sites; bench left it off.
pilot -b frappe-bench frappe --site test_site disable-scheduler

python - <<'PYTHON'
import json
import os
from pathlib import Path

defaults = Path(os.environ["GITHUB_WORKSPACE"]) / f".github/helper/site_config_{os.environ['DB']}.json"
site = Path("sites/test_site/site_config.json")
settings = json.loads(defaults.read_text())
for key in ("db_name", "db_password", "install_apps"):
    settings.pop(key)
settings.update(json.loads(site.read_text()))
settings["allow_tests"] = True
site.write_text(json.dumps(settings, indent=2) + "\n")
PYTHON
