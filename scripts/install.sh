#!/usr/bin/env bash
set -euo pipefail

# NexoPanel Idempotent One-Line Installer (Git Repo & Release Package Ready)
# Supported Targets: Ubuntu 22.04 LTS, Ubuntu 24.04 LTS, Ubuntu 26.04 LTS, Debian 12 (Bookworm) [x86_64, aarch64]

NEXOPANEL_HOME="/opt/nexopanel"
NEXOPANEL_DATA="/var/lib/nexopanel"
NEXOPANEL_ETC="/etc/nexopanel"
NEXOPANEL_RUN="/run/nexopanel"
NEXOPANEL_LOG="/var/log/nexopanel"
NEXOPANEL_BACKUP="/var/backups/nexopanel"
MIN_RAM_MB=1024
MIN_DISK_GB=10

GIT_REPO="${NEXOPANEL_GIT_REPO:-}"
GIT_BRANCH="${NEXOPANEL_GIT_BRANCH:-main}"
REBUILD_FRONTEND=0
INSTALL_LLM=0
INSTALL_AGENT=0

# The versions of PHP the hosting plane may offer.  The panel only offers a
# version that is really installed, so every version that should be
# selectable has to be provisioned here.  A version that the archive of the
# host does not carry is taken from the repository of Ondřej Surý, which
# publishes one suite per release of the distribution.
PHP_VERSIONS="${NEXOPANEL_PHP_VERSIONS:-}"
PHP_REPO_KEY_FINGERPRINT="B8DC7E53946656EFBCE4C1DD71DAEAAB4AD4CAB6"
PHP_REPO_DEBIAN_FINGERPRINT="15058500A0235D97F5D10063B188E2B695BD4743"
PHP_REPO_KEY_PATH="/etc/apt/trusted.gpg.d/nexopanel-php.asc"
PHP_REPO_DEBIAN_KEY_PATH="/etc/apt/trusted.gpg.d/nexopanel-php.gpg"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      GIT_REPO="$2"
      shift 2
      ;;
    --branch)
      GIT_BRANCH="$2"
      shift 2
      ;;
    --rebuild|--rebuild-frontend)
      REBUILD_FRONTEND=1
      shift
      ;;
    --with-llm|--llm)
      INSTALL_LLM=1
      shift
      ;;
    --with-agent|--agent)
      INSTALL_AGENT=1
      shift
      ;;
    *)
      shift
      ;;
  esac
done

log() { echo -e "\033[1;32m[NexoPanel]\033[0m $*"; }
err() { echo -e "\033[1;31m[FATAL]\033[0m $*" >&2; exit 1; }

# 1. Root, Architecture, OS & Hardware Validation
if [[ $EUID -ne 0 ]]; then
  err "install.sh must be executed as root."
fi

ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|aarch64) ;;
  *) err "Unsupported architecture: $ARCH (supported: x86_64, aarch64)" ;;
esac

if [[ ! -f /etc/os-release ]]; then
  err "/etc/os-release not found."
fi
# shellcheck disable=SC1091
source /etc/os-release
OS_ID="${ID,,}"
OS_VER="${VERSION_ID:-}"

case "${OS_ID}:${OS_VER}" in
  ubuntu:22.04|ubuntu:24.04|ubuntu:26.04|debian:12)
    log "Verified supported OS: ${PRETTY_NAME} (${ARCH})"
    ;;
  *)
    err "Unsupported OS: ${PRETTY_NAME:-unknown} (ID=${OS_ID}, VERSION_ID=${OS_VER}). Supported: Ubuntu 22.04/24.04/26.04 LTS, Debian 12."
    ;;
esac

TOTAL_RAM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if (( TOTAL_RAM_MB < MIN_RAM_MB )); then
  err "Insufficient RAM (${TOTAL_RAM_MB} MB). Minimum required: ${MIN_RAM_MB} MB."
fi

AVAIL_DISK_GB=$(df -BG / | awk 'NR==2 {gsub("G",""); print int($4)}')
if (( AVAIL_DISK_GB < MIN_DISK_GB )); then
  err "Insufficient free disk space (${AVAIL_DISK_GB} GB). Minimum required: ${MIN_DISK_GB} GB."
fi

# 2. Non-interactive Package Installation (Minimized Ubuntu/Debian safe)
export DEBIAN_FRONTEND=noninteractive
log "Updating apt package index..."
apt-get update -qq

echo "postfix postfix/mailname string $(hostname -f)" | debconf-set-selections
echo "postfix postfix/main_mailer_type string 'Internet Site'" | debconf-set-selections

log "Installing delegated OS services & runtime dependencies..."
apt-get install -y -q \
  acl ca-certificates curl git tar unzip gnupg lsb-release \
  nginx php-fpm \
  postfix postfix-pcre dovecot-core dovecot-imapd dovecot-pop3d dovecot-lmtpd opendkim opendkim-tools \
  bind9 bind9-utils dnsutils \
  mariadb-server postgresql \
  pure-ftpd \
  socat \
  ufw fail2ban \
  certbot python3 python3-venv python3-pip

# The deployment plane builds the release images with Docker Compose.  Compose
# uses Bake for its builds, and Bake needs the buildx plugin of the Docker CLI.
# Without the plugin Compose falls back to its internal builder and reports a
# warning for every release build.
if command -v docker >/dev/null 2>&1; then
  if ! docker buildx version >/dev/null 2>&1; then
    if apt-cache show docker-buildx >/dev/null 2>&1; then
      log "Installing docker-buildx..."
      apt-get install -y -q docker-buildx || log "docker-buildx could not be installed"
    else
      log "docker-buildx is not in the repositories of this host - skipped"
    fi
  fi
fi

# The additional PHP versions of the hosting plane.  A version that the
# archive of the host does not carry comes from the repository of Ondřej
# Surý.  The repository publishes one suite per release of the distribution,
# so the panel installs such a version from the newest release that
# publishes it and pins that suite below the packages of the host.
php_repository_uri() {
  if [[ "${OS_ID}" == "debian" ]]; then
    echo "https://packages.sury.org/php"
  else
    echo "https://ppa.launchpadcontent.net/ondrej/php/ubuntu"
  fi
}

php_repository_key_url() {
  if [[ "${OS_ID}" == "debian" ]]; then
    echo "https://packages.sury.org/php/apt.gpg"
  else
    echo "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x${PHP_REPO_KEY_FINGERPRINT}"
  fi
}

php_repository_key_fingerprint() {
  if [[ "${OS_ID}" == "debian" ]]; then
    echo "${PHP_REPO_DEBIAN_FINGERPRINT}"
  else
    echo "${PHP_REPO_KEY_FINGERPRINT}"
  fi
}

php_repository_key_path() {
  if [[ "${OS_ID}" == "debian" ]]; then
    echo "${PHP_REPO_DEBIAN_KEY_PATH}"
  else
    echo "${PHP_REPO_KEY_PATH}"
  fi
}

# The suites the panel may take a PHP version from: the release of the host
# first, then the releases that are older than it.
php_repository_suites() {
  local suites=("${VERSION_CODENAME:-}")
  case "${OS_ID}:${OS_VER}" in
    ubuntu:26.04) suites+=("noble" "jammy" "focal") ;;
    ubuntu:24.04) suites+=("jammy" "focal") ;;
    ubuntu:22.04) suites+=("focal") ;;
  esac
  printf '%s\n' "${suites[@]}"
}

ensure_php_repository() {
  # Enable the suite of a release of the distribution and refresh the index.
  local suite="$1"
  local key_path fingerprint
  key_path="$(php_repository_key_path)"
  fingerprint="$(php_repository_key_fingerprint)"

  if [[ ! -f "${key_path}" ]]; then
    if ! curl -fsSL "$(php_repository_key_url)" -o "${key_path}"; then
      rm -f "${key_path}"
      return 1
    fi
    chmod 0644 "${key_path}"
    # The key is only trusted when its fingerprint is the expected one.
    if ! gpg --show-keys --with-colons "${key_path}" 2>/dev/null | grep -q "^fpr:::::::::${fingerprint}:"; then
      rm -f "${key_path}"
      return 1
    fi
  fi

  {
    echo "Types: deb"
    echo "URIs: $(php_repository_uri)"
    echo "Suites: ${suite}"
    echo "Components: main"
    echo "Signed-By: ${key_path}"
    if [[ "${OS_ID}" != "debian" ]]; then
      # The archive of the release carries the runtime libraries that the
      # release of the host no longer ships (the PCRE library of PHP 7.0).
      echo ""
      echo "Types: deb"
      echo "URIs: http://archive.ubuntu.com/ubuntu"
      echo "Suites: ${suite}"
      echo "Components: main universe"
      echo "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg"
    fi
  } > "/etc/apt/sources.list.d/nexopanel-php-${suite}.sources"

  # Every package of the suite stays below the packages of the host, but the
  # shared package of PHP moves above them: the package of the distribution
  # breaks the shared files of every other PHP version, the package of the
  # repository supports all of them.
  cat > "/etc/apt/preferences.d/nexopanel-php-${suite}.pref" <<EOF
Package: *
Pin: release n=${suite}
Pin-Priority: 100

Package: php-common
Pin: release n=${suite}
Pin-Priority: 600
EOF

  apt-get update -qq || return 1
}

if [[ -n "$PHP_VERSIONS" ]]; then
  for version in ${PHP_VERSIONS//,/ }; do
    [[ "$version" =~ ^[0-9]+\.[0-9]+$ ]] || continue
    if dpkg-query -W -f='${Status}' "php${version}-fpm" 2>/dev/null | grep -q "ok installed"; then
      log "PHP ${version}-fpm is already installed"
      continue
    fi
    if ! apt-cache show "php${version}-fpm" >/dev/null 2>&1; then
      # The archive of the host does not carry the version: the repository of
      # the maintainer publishes it for one of the releases of the host.
      found=""
      for suite in $(php_repository_suites); do
        [[ -n "${suite}" ]] || continue
        if ensure_php_repository "${suite}"; then
          if apt-cache show "php${version}-fpm" >/dev/null 2>&1; then
            found="${suite}"
            log "PHP ${version} comes from the repository of Ondřej Surý (${suite})"
            break
          fi
        fi
      done
      if [[ -z "${found}" ]]; then
        log "php${version}-fpm is not published for this host - skipped"
        continue
      fi
    fi
    PACKAGES=("php${version}-fpm" "php${version}-cli" "php${version}-common")
    for extension in mysql curl mbstring xml zip gd; do
      if apt-cache show "php${version}-${extension}" >/dev/null 2>&1; then
        PACKAGES+=("php${version}-${extension}")
      fi
    done
    log "Installing ${PACKAGES[*]}..."
    apt-get install -y -q --no-install-recommends "${PACKAGES[@]}" || log "php${version}-fpm could not be installed"
  done
fi

# 3. Create unprivileged system user & directories
if ! id -u nexopanel >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin nexopanel
fi

# Dedicated unprivileged identity for virtual mailbox storage. Postfix and
# Dovecot use this account to read/write Maildir trees without granting the
# panel or mail daemons access to unrelated host files.
if ! getent group vmail >/dev/null 2>&1; then
  groupadd --system vmail
fi
if ! id -u vmail >/dev/null 2>&1; then
  useradd --system --gid vmail --home-dir /var/mail/vhosts --no-create-home --shell /usr/sbin/nologin vmail
fi

mkdir -p "$NEXOPANEL_HOME" "$NEXOPANEL_DATA" "$NEXOPANEL_DATA/cron/scripts" "$NEXOPANEL_ETC" "$NEXOPANEL_RUN" "$NEXOPANEL_LOG" "$NEXOPANEL_BACKUP" /var/www/acme-challenge/.well-known/acme-challenge /var/mail/vhosts
chown -R nexopanel:nexopanel "$NEXOPANEL_DATA" "$NEXOPANEL_LOG" "$NEXOPANEL_BACKUP" "$NEXOPANEL_RUN"
# Scheduled task scripts are executed by other accounts (www-data), so the
# directory must be traversable and the scripts themselves readable.
chmod 0755 "$NEXOPANEL_DATA/cron" "$NEXOPANEL_DATA/cron/scripts"
chown vmail:vmail /var/mail/vhosts
chmod 0750 /var/mail/vhosts
chown root:nexopanel "$NEXOPANEL_ETC"
chmod 750 "$NEXOPANEL_ETC"

# The roots of the application hosting plane.  The applications live in their
# own root with their own Linux account, the logs of every application are
# collected per application and the runner of the Python units is installed
# by the privileged daemon into /usr/lib/nexopanel.  The roots themselves stay
# traversable - the application root and the log directory of an application
# are private to its account.
mkdir -p /srv/apps /var/log/panel /usr/lib/nexopanel /run/php
chown root:root /srv/apps /var/log/panel /usr/lib/nexopanel
chmod 0755 /srv/apps /var/log/panel /usr/lib/nexopanel /run/php

# The staging directory of the site sources.  A release of an application, a
# clone of a repository and a backup archive are prepared here before they
# are published into the root of their site.  The directory lives on the disk
# of the host, because a release may be larger than the memory of a tmpfs.
mkdir -p /var/lib/nexopanel/site-staging
chown nexopanel:nexopanel /var/lib/nexopanel/site-staging
chmod 0700 /var/lib/nexopanel/site-staging

# The web root of the ACME HTTP-01 challenge.  Every vhost of the hosting
# plane publishes this directory, so a single site answers the validation
# request of every domain of the host.
mkdir -p /var/www/_letsencrypt/.well-known/acme-challenge
chown -R www-data:www-data /var/www/_letsencrypt
chmod 0755 /var/www/_letsencrypt /var/www/_letsencrypt/.well-known
chmod 0755 /var/www/_letsencrypt/.well-known/acme-challenge

if [[ ! -f "${NEXOPANEL_ETC}/master.key" ]]; then
  python3 -c 'import secrets, base64; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())' > "${NEXOPANEL_ETC}/master.key"
fi
chmod 0640 "${NEXOPANEL_ETC}/master.key"
chown root:nexopanel "${NEXOPANEL_ETC}/master.key"

# 4. Acquire NexoPanel Source (Git Repo OR Local/Release Package)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$NEXOPANEL_HOME" || cd /tmp

if [[ -n "$GIT_REPO" ]]; then
  log "Cloning/updating NexoPanel from Git repository: ${GIT_REPO} (${GIT_BRANCH})..."
  if [[ -d "${NEXOPANEL_HOME}/.git" ]]; then
    git -c "safe.directory=${NEXOPANEL_HOME}" -C "$NEXOPANEL_HOME" fetch --all --prune
    git -c "safe.directory=${NEXOPANEL_HOME}" -C "$NEXOPANEL_HOME" checkout "$GIT_BRANCH"
    git -c "safe.directory=${NEXOPANEL_HOME}" -C "$NEXOPANEL_HOME" pull --ff-only origin "$GIT_BRANCH"
  else
    rm -rf "${NEXOPANEL_HOME:?}/backend" "${NEXOPANEL_HOME:?}/frontend"
    git clone --branch "$GIT_BRANCH" --depth 1 "$GIT_REPO" "$NEXOPANEL_HOME"
  fi
  REBUILD_FRONTEND=1
elif [[ "$REPO_ROOT" == "$NEXOPANEL_HOME" ]]; then
  # Running the installer from the installed checkout itself (e.g. after a
  # `git pull`). Copying the tree onto itself would delete backend/ before it
  # could be read, so use the in-place sources and just rebuild the frontend.
  log "Using in-place sources from ${NEXOPANEL_HOME}..."
  [[ -d "${NEXOPANEL_HOME}/.git" ]] && REBUILD_FRONTEND=1
elif [[ -d "${REPO_ROOT}/backend" ]]; then
  log "Installing/updating NexoPanel from local source (${REPO_ROOT})..."
  rm -rf "${NEXOPANEL_HOME}/backend"
  cp -r "${REPO_ROOT}/backend" "${NEXOPANEL_HOME}/"
  if [[ -d "${REPO_ROOT}/frontend" ]]; then
    mkdir -p "${NEXOPANEL_HOME}/frontend"
    if [[ -d "${REPO_ROOT}/.git" ]]; then
      REBUILD_FRONTEND=1
      tar -C "${REPO_ROOT}/frontend" --exclude='node_modules' --exclude='.nuxt' --exclude='.output' --exclude='dist' -cf - . | tar -C "${NEXOPANEL_HOME}/frontend" -xf -
    else
      tar -C "${REPO_ROOT}/frontend" --exclude='node_modules' -cf - . | tar -C "${NEXOPANEL_HOME}/frontend" -xf -
    fi
  fi
else
  GIT_REPO="https://github.com/infomotin/NexoPanel.git"
  log "No local backend directory found; cloning from ${GIT_REPO} (${GIT_BRANCH})..."
  rm -rf "${NEXOPANEL_HOME:?}/backend" "${NEXOPANEL_HOME:?}/frontend"
  git clone --branch "$GIT_BRANCH" --depth 1 "$GIT_REPO" "$NEXOPANEL_HOME"
  REBUILD_FRONTEND=1
fi

# 5. Build Frontend Static Bundle if not pre-packaged or source updated
if [[ -d "${NEXOPANEL_HOME}/frontend" ]] && { [[ "$REBUILD_FRONTEND" -eq 1 ]] || [[ ! -f "${NEXOPANEL_HOME}/frontend/.output/public/index.html" ]]; }; then
  if ! command -v node >/dev/null 2>&1 || (( $(node -v | sed 's/v\([0-9]*\).*/\1/') < 20 )); then
    log "Installing Node.js 22 LTS for frontend build..."
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt-get install -y -q nodejs
  fi
  log "Building Nuxt 3 static frontend bundle..."
  SERVER_IP="$(hostname -I | awk '{print $1}')"
  export NUXT_PUBLIC_API_BASE="/api/v1"
  export NUXT_PUBLIC_WS_BASE="ws://${SERVER_IP}:8443/api/v1"
  rm -rf "${NEXOPANEL_HOME}/frontend/.output" "${NEXOPANEL_HOME}/frontend/.nuxt"
  if [[ -d "${NEXOPANEL_HOME}/frontend/node_modules" && ! -x "${NEXOPANEL_HOME}/frontend/node_modules/.bin/nuxt" ]]; then
    rm -rf "${NEXOPANEL_HOME}/frontend/node_modules"
  fi
  (
    cd "${NEXOPANEL_HOME}/frontend"
    npm install --no-audit --no-fund --ignore-scripts
    chmod -R a+rX "${NEXOPANEL_HOME}/frontend/node_modules" 2>/dev/null || true
    find "${NEXOPANEL_HOME}/frontend/node_modules" -type f \( -path "*/.bin/*" -o -path "*/bin/*" -o -name "esbuild" \) -exec chmod +x {} + 2>/dev/null || true
    node ./node_modules/nuxt/bin/nuxt.mjs prepare
    node ./node_modules/nuxt/bin/nuxt.mjs generate
  )
fi

# 6. Python Virtual Environment & Backend Dependencies
if [[ ! -d "${NEXOPANEL_HOME}/venv" ]]; then
  python3 -m venv "${NEXOPANEL_HOME}/venv"
fi
"${NEXOPANEL_HOME}/venv/bin/pip" install --quiet --upgrade pip
"${NEXOPANEL_HOME}/venv/bin/pip" install --quiet -r "${NEXOPANEL_HOME}/backend/requirements.txt"

# 7. Bootstrap SQLite WAL Schema & Initial Admin Credentials
INIT_ADMIN_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
CREATED_PW=$(PYTHONPATH="${NEXOPANEL_HOME}/backend" \
NEXOPANEL_DATABASE_PATH="${NEXOPANEL_DATA}/panel.db" \
NEXOPANEL_MASTER_KEY_PATH="${NEXOPANEL_ETC}/master.key" \
"${NEXOPANEL_HOME}/venv/bin/python" - <<PYEOF
import asyncio
from app.db.bootstrap import init_db_schema, seed_defaults
from app.db.session import AsyncSessionLocal

async def main():
    await init_db_schema()
    async with AsyncSessionLocal() as db:
        pw = await seed_defaults(db, initial_admin_password="${INIT_ADMIN_PASS}")
        if pw:
            print(pw)

asyncio.run(main())
PYEOF
)
chown nexopanel:nexopanel "${NEXOPANEL_DATA}/panel.db"*

# 8. Install systemd units (nexopanel-daemon.service & nexopanel.service)
# The private gateway of the deployment plane and its forwarder for the
# managed MariaDB server live outside of the repository as well, so an update
# never leaves a deployment without a reachable database.
for unit in nexopanel-deployment-gateway nexopanel-deployment-mariadb-gateway; do
  if [[ -f "${NEXOPANEL_HOME}/scripts/systemd/${unit}.service" ]]; then
    install -m 0644 "${NEXOPANEL_HOME}/scripts/systemd/${unit}.service" "/etc/systemd/system/${unit}.service"
  fi
done

cat > /etc/systemd/system/nexopanel-daemon.service <<EOF
[Unit]
Description=NexoPanel Privileged Root Execution Daemon
After=network.target

[Service]
Type=simple
User=root
ExecStart=${NEXOPANEL_HOME}/venv/bin/python ${NEXOPANEL_HOME}/backend/daemon/nexopanel_daemon.py
Restart=always
RestartSec=3
# The daemon scans application sources for the coding agent. The scan keeps
# only the descriptors of the current path open, but a higher limit keeps the
# service comfortable on hosts with many managed applications.
LimitNOFILE=8192

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/nexopanel.service <<EOF
[Unit]
Description=NexoPanel Control Plane API & UI
After=network.target nexopanel-daemon.service
Requires=nexopanel-daemon.service

[Service]
Type=simple
User=nexopanel
Group=nexopanel
WorkingDirectory=${NEXOPANEL_HOME}/backend
Environment=NEXOPANEL_DATABASE_PATH=${NEXOPANEL_DATA}/panel.db
Environment=NEXOPANEL_MASTER_KEY_PATH=${NEXOPANEL_ETC}/master.key
ExecStart=${NEXOPANEL_HOME}/venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8443
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# Pre-configure services to prevent startup hangs (Ubuntu 22.04/24.04 & Debian 12 compatibility)
log "Configuring service runtime environments..."
mkdir -p /var/run/fail2ban /run/fail2ban /var/log /etc/fail2ban/jail.d
rm -f /var/run/fail2ban/fail2ban.sock /run/fail2ban/fail2ban.sock /var/run/fail2ban/fail2ban.pid /run/fail2ban/fail2ban.pid
touch /var/log/auth.log 2>/dev/null || true

# Disable DNS resolution in fail2ban to avoid reverse-DNS startup hangs
cat > /etc/fail2ban/jail.d/00-nexopanel.conf <<'F2BEOF'
[DEFAULT]
usedns = no
F2BEOF

# Ensure Pure-FTPd runs in standalone mode rather than inetd
if [[ -f /etc/default/pure-ftpd-common ]]; then
  sed -i 's/STANDALONE_OR_INETD=.*/STANDALONE_OR_INETD=standalone/' /etc/default/pure-ftpd-common 2>/dev/null || true
fi
rm -f /var/run/pure-ftpd.pid /run/pure-ftpd.pid 2>/dev/null || true

# The PAM configuration of Pure-FTPd only accepts an account whose shell is
# listed in /etc/shells.  The FTP accounts of the panel carry the shell that
# refuses every login, so the shell has to be listed there.
if [[ ! -f /etc/shells ]]; then
  : > /etc/shells
fi
if ! grep -qx '/usr/sbin/nologin' /etc/shells 2>/dev/null; then
  echo '/usr/sbin/nologin' >> /etc/shells
fi

# The options of Pure-FTPd live in one file per option: the wrapper of the
# daemon reads /etc/pure-ftpd/conf/<Option>.  The panel manages the passive
# port range, because the data connection of a transfer uses a port of it.
FTP_PASSIVE_MIN="${NEXOPANEL_FTP_PASSIVE_MIN:-39000}"
FTP_PASSIVE_MAX="${NEXOPANEL_FTP_PASSIVE_MAX:-40000}"
mkdir -p /etc/pure-ftpd/conf
printf '%s %s\n' "$FTP_PASSIVE_MIN" "$FTP_PASSIVE_MAX" > /etc/pure-ftpd/conf/PassivePortRange
printf 'yes\n' > /etc/pure-ftpd/conf/NoAnonymous

log "Reloading systemd daemon..."
systemctl daemon-reload

log "Enabling system services (non-blocking)..."
SERVICES=(nginx mariadb postgresql postfix dovecot named bind9 fail2ban pure-ftpd nexopanel-daemon nexopanel nexopanel-deployment-gateway nexopanel-deployment-mariadb-gateway)
for svc in "${SERVICES[@]}"; do
  timeout 5 systemctl enable "$svc" < /dev/null >/dev/null 2>&1 || true
done

log "Starting delegating system services with timeout guards..."
START_SERVICES=(nginx mariadb postgresql postfix dovecot named fail2ban pure-ftpd)
for svc in "${START_SERVICES[@]}"; do
  log " - Starting ${svc}..."
  if ! timeout 15 systemctl restart "$svc" >/dev/null 2>&1; then
    # Fallback to non-blocking start if synchronous restart timed out
    systemctl start --no-block "$svc" >/dev/null 2>&1 || true
  fi
done

log "Starting NexoPanel core services..."
timeout 15 systemctl restart nexopanel-deployment-gateway >/dev/null 2>&1 || systemctl start --no-block nexopanel-deployment-gateway >/dev/null 2>&1 || true
timeout 15 systemctl restart nexopanel-deployment-mariadb-gateway >/dev/null 2>&1 || systemctl start --no-block nexopanel-deployment-mariadb-gateway >/dev/null 2>&1 || true
timeout 15 systemctl restart nexopanel-daemon >/dev/null 2>&1 || systemctl start --no-block nexopanel-daemon >/dev/null 2>&1 || true
sleep 1
timeout 15 systemctl restart nexopanel >/dev/null 2>&1 || systemctl start --no-block nexopanel >/dev/null 2>&1 || true

# Open panel port in UFW if active (guarded with timeout)
if command -v ufw >/dev/null 2>&1; then
  if timeout 5 ufw status 2>/dev/null | grep -q "Status: active"; then
    timeout 5 ufw allow 8443/tcp >/dev/null 2>&1 || true
    # The FTP daemon and its passive ports: without them a client connects
    # and every transfer fails.
    timeout 5 ufw allow 21/tcp >/dev/null 2>&1 || true
    timeout 5 ufw allow "${FTP_PASSIVE_MIN}:${FTP_PASSIVE_MAX}/tcp" >/dev/null 2>&1 || true
  fi
fi

# 10. Optional: the built-in local LLM engine (llama.cpp + a lightweight
#     GGUF model from Hugging Face). It runs on the loopback interface and
#     becomes the panel's default AI engine.
if [[ "$INSTALL_LLM" == "1" ]]; then
  log "Installing the local LLM engine (llama.cpp)..."
  if [[ -x "${NEXOPANEL_HOME}/scripts/install-llm.sh" ]]; then
    "${NEXOPANEL_HOME}/scripts/install-llm.sh" || err "The local LLM engine could not be installed."
  else
    err "scripts/install-llm.sh is missing from ${NEXOPANEL_HOME}/scripts."
  fi
fi

# 11. Optional: the OpenCode CLI agent (full agentic mode). It runs on the
#     loopback interface and drives the local model with its own tools. The
#     agent is installed stopped: the panel starts it when a request needs it
#     and stops it again when it was idle.
if [[ "$INSTALL_AGENT" == "1" ]]; then
  log "Installing the OpenCode agent..."
  if [[ -x "${NEXOPANEL_HOME}/scripts/install-agent.sh" ]]; then
    "${NEXOPANEL_HOME}/scripts/install-agent.sh" || err "The OpenCode agent could not be installed."
    log "The agent runs on demand - AI -> Settings -> 'Agentic Engine' starts and stops it."
  else
    err "scripts/install-agent.sh is missing from ${NEXOPANEL_HOME}/scripts."
  fi
fi

# 12. Report the state of the application hosting plane.  The script only
#     reports - it never changes the host.
if [[ -f "${NEXOPANEL_HOME}/scripts/verify-hosting.sh" ]]; then
  log "Checking the application hosting plane..."
  bash "${NEXOPANEL_HOME}/scripts/verify-hosting.sh" || \
    log "The hosting plane reported failed checks - run scripts/verify-hosting.sh for the details"
fi

SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
[[ -z "$SERVER_IP" ]] && SERVER_IP="127.0.0.1"
echo ""
log "========================================================"
log " NexoPanel Installation / Upgrade Complete!"
log " Panel URL:        http://${SERVER_IP}:8443"
log " Initial Username: admin"
if [[ -n "$CREATED_PW" ]]; then
  log " Initial Password: ${CREATED_PW}"
else
  log " Initial Password: (preserved existing admin password)"
fi
log "========================================================"
