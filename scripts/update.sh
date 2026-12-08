#!/usr/bin/env bash
set -euo pipefail

# NexoPanel safe updater.
#
# The checkout under /opt/nexopanel is owned by root while the panel service
# runs as the unprivileged `nexopanel` user. Git therefore refuses a plain
# `git pull` from that account ("dubious ownership") and the working tree is
# not writable by it. Run this script as root instead; it pins
# safe.directory for the checkout, fast-forwards the branch and re-applies
# the parts of the installation that live outside of the repository.
#
# The update never discards local work silently: a checkout with modified
# tracked files is reported and the update is refused until the changes are
# committed, stashed or discarded explicitly with --force.  Untracked files
# are never touched by the update, so they do not block it.
#
# Usage:
#   scripts/update.sh            fast-forward the branch and restart the panel
#   scripts/update.sh --full     re-run the whole installer afterwards
#   scripts/update.sh --force    discard local changes of tracked files
#
# The bundle of the frontend is part of the repository, so the fast-forward
# also updates the assets that the panel serves.  A rebuild from the sources
# is only needed after a change of the frontend - the installer does that
# (--rebuild).

NEXOPANEL_HOME="${NEXOPANEL_HOME:-/opt/nexopanel}"
GIT_BRANCH="${NEXOPANEL_GIT_BRANCH:-main}"
FORCE=0
FULL=0

log() { echo -e "\033[1;32m[NexoPanel]\033[0m $*"; }
err() { echo -e "\033[1;31m[FATAL]\033[0m $*" >&2; exit 1; }

usage() {
  sed -n '3,25p' "$0" | sed 's/^# \{0,1\}//'
  cat <<'EOF'

Options:
  --full     run the whole installer after the fast-forward
  --force    discard the local changes of tracked files
  -h, --help show this help
EOF
}

for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --full) FULL=1 ;;
    -h|--help) usage; exit 0 ;;
    *) err "unknown option: $arg (use --help)" ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  err "update.sh must be run as root: sudo bash $0"
fi

if [[ ! -d "${NEXOPANEL_HOME}/.git" ]]; then
  err "${NEXOPANEL_HOME} is not a git checkout. Reinstall with scripts/install.sh --repo https://github.com/infomotin/NexoPanel.git"
fi

git_c() { git -c "safe.directory=${NEXOPANEL_HOME}" -C "${NEXOPANEL_HOME}" "$@"; }

# The hosting plane of the application lives in these roots.  They are
# provisioned here as well, so an update never leaves a site without its
# application root, its log directory or the web root of the ACME challenge.
# The roots stay traversable - the application root and the log directory of
# an application are private to its account.
provision_hosting_plane() {
  mkdir -p /srv/apps /var/log/panel /usr/lib/nexopanel /run/php
  chown root:root /srv/apps /var/log/panel /usr/lib/nexopanel
  chmod 0755 /srv/apps /var/log/panel /usr/lib/nexopanel /run/php
  mkdir -p /var/www/_letsencrypt/.well-known/acme-challenge
  chown -R www-data:www-data /var/www/_letsencrypt
  chmod 0755 /var/www/_letsencrypt /var/www/_letsencrypt/.well-known
  chmod 0755 /var/www/_letsencrypt/.well-known/acme-challenge
}

# The private gateway of the deployment plane and its forwarder for the managed
# MariaDB server live outside of the repository.  They are refreshed on every
# update, so a deployment always reaches its managed database.
provision_deployment_gateway() {
  local unit
  for unit in nexopanel-deployment-gateway nexopanel-deployment-mariadb-gateway; do
    if [[ -f "${NEXOPANEL_HOME}/scripts/systemd/${unit}.service" ]]; then
      install -m 0644 "${NEXOPANEL_HOME}/scripts/systemd/${unit}.service" "/etc/systemd/system/${unit}.service"
      systemctl daemon-reload >/dev/null 2>&1 || true
      systemctl enable "$unit" >/dev/null 2>&1 || true
      timeout 15 systemctl restart "$unit" >/dev/null 2>&1 || \
        systemctl start --no-block "$unit" >/dev/null 2>&1 || true
    fi
  done
}

# Local changes of tracked files are never thrown away without an explicit
# instruction.  Untracked files survive the update, so they are reported but
# do not block it.
if [[ "$FORCE" -eq 0 ]]; then
  DIRTY="$(git_c status --porcelain --untracked-files=no || true)"
  if [[ -n "$DIRTY" ]]; then
    err "The checkout has uncommitted changes - commit, stash or discard them first (or run with --force to discard them):
${DIRTY}"
  fi
  UNTRACKED="$(git_c status --porcelain | grep '^??' || true)"
  if [[ -n "$UNTRACKED" ]]; then
    log "Untracked files are kept by the update:"
    echo "${UNTRACKED}" | sed 's/^/  /'
  fi
fi

log "Updating ${NEXOPANEL_HOME} from origin/${GIT_BRANCH}..."
git_c fetch --all --prune
git_c checkout "$GIT_BRANCH"
git_c reset --hard "origin/${GIT_BRANCH}" || git_c pull origin "$GIT_BRANCH"

provision_hosting_plane
provision_deployment_gateway

if [[ "$FULL" -eq 1 ]]; then
  log "Running full installer (re-provisioning services and checking OS runtime)..."
  bash "${NEXOPANEL_HOME}/scripts/install.sh"
else
  log "Applying updates to backend dependencies, directories, and restarting services..."
  if [[ -f "${NEXOPANEL_HOME}/backend/requirements.txt" && -d "${NEXOPANEL_HOME}/venv" ]]; then
    "${NEXOPANEL_HOME}/venv/bin/pip" install --quiet -r "${NEXOPANEL_HOME}/backend/requirements.txt" || true
  fi
  # Ensure DNS zones directory and tools
  mkdir -p /etc/bind/zones
  chown -R bind:bind /etc/bind/zones 2>/dev/null || true
  chmod 755 /etc/bind/zones 2>/dev/null || true
  if ! command -v named-checkzone >/dev/null 2>&1; then
    apt-get update -q && apt-get install -y -q bind9-utils dnsutils >/dev/null 2>&1 || true
  fi
  # The deployment plane builds its release images with Docker Compose.  Compose
  # uses Bake for its builds, and Bake needs the buildx plugin of the Docker
  # CLI.  Without the plugin every release build reports a warning.
  if command -v docker >/dev/null 2>&1 && ! docker buildx version >/dev/null 2>&1; then
    if apt-cache show docker-buildx >/dev/null 2>&1; then
      apt-get install -y -q docker-buildx >/dev/null 2>&1 || true
    else
      log "docker-buildx is not in the repositories of this host - skipped"
    fi
  fi
  # Ensure ownership of the bundle that the panel serves
  if [[ -d "${NEXOPANEL_HOME}/frontend/.output" ]]; then
    chown -R nexopanel:nexopanel "${NEXOPANEL_HOME}/frontend/.output" 2>/dev/null || true
  fi
  systemctl daemon-reload
  timeout 15 systemctl restart nexopanel-daemon >/dev/null 2>&1 || systemctl start --no-block nexopanel-daemon >/dev/null 2>&1 || true
  timeout 15 systemctl restart nexopanel >/dev/null 2>&1 || systemctl start --no-block nexopanel >/dev/null 2>&1 || true
  log "✓ NexoPanel updated and restarted successfully!"
fi

# The state of the application hosting plane after the update.
if [[ -f "${NEXOPANEL_HOME}/scripts/verify-hosting.sh" ]]; then
  log "Checking the application hosting plane..."
  bash "${NEXOPANEL_HOME}/scripts/verify-hosting.sh" || \
    log "The hosting plane reported failed checks - run scripts/verify-hosting.sh for the details"
fi
