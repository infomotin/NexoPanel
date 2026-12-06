#!/usr/bin/env bash
set -euo pipefail

# Installs the NexoPanel OpenCode agent: the OpenCode CLI running as an
# unprivileged systemd service on the loopback interface. The agent is the
# "full agentic mode" of the AI section: it owns its own sessions, tools
# (read, edit, shell, grep, web fetch) and skills.
#
#   sudo ./scripts/install-agent.sh              # install it, stopped
#   sudo ./scripts/install-agent.sh --start      # install it and start it
#   sudo ./scripts/install-agent.sh --enable     # install it and start it at boot
#   sudo ./scripts/install-agent.sh --version v2.4.5
#   sudo ./scripts/install-agent.sh --port 4097 --workspace /var/www
#
# The agent is stopped by default: the panel starts it when a request needs
# it and stops it again when it was idle.  Use --enable for a host that
# should always run the agent.
#
# The agent talks to the local llama.cpp engine; run scripts/install-llm.sh
# first (or use "scripts/install.sh --with-llm --with-agent").

AGENT_HOME="/var/lib/nexopanel/agent"
AGENT_BIN="/opt/opencode/bin"
AGENT_BINARY="${AGENT_BIN}/opencode"
AGENT_ENV_FILE="/etc/nexopanel/agent.env"
AGENT_UNIT="/etc/systemd/system/nexopanel-opencode.service"
AGENT_WORKSPACE="/var/lib/nexopanel/workspace"
# The source trees of the deployed applications. The coding agent may edit
# them, so a redeployment ships the changes it made.
DEPLOYMENT_WORKSPACE="${NEXOPANEL_DEPLOYMENT_WORKSPACE_DIR:-/var/lib/nexopanel/deployments}"
# The application roots managed by the hosting plane. They are listed as
# writable sandbox paths so an operator can attach a hosted application to
# the coding agent. The privileged daemon grants a narrow POSIX ACL only for
# the application source that the operator selected.
HOSTING_APP_ROOT="${NEXOPANEL_HOSTING_APP_ROOT:-/srv/apps}"
WEB_ROOT_BASE="${NEXOPANEL_WEB_ROOT_BASE:-/var/www}"

OPENCODE_VERSION="${OPENCODE_VERSION:-v2.4.5}"
OPENCODE_ARCHIVE="opencode-linux-x64.tar.gz"
OPENCODE_URL="https://github.com/anomalyco/opencode/releases/download/${OPENCODE_VERSION}/${OPENCODE_ARCHIVE}"

OPENCODE_HOST="127.0.0.1"
OPENCODE_PORT="4097"

START_NOW=0
ENABLE_AT_BOOT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      OPENCODE_VERSION="$2"
      shift 2
      ;;
    --port)
      OPENCODE_PORT="$2"
      shift 2
      ;;
    --workspace)
      AGENT_WORKSPACE="$2"
      shift 2
      ;;
    --start)
      START_NOW=1
      shift
      ;;
    --enable)
      ENABLE_AT_BOOT=1
      START_NOW=1
      shift
      ;;
    *)
      shift
      ;;
  esac
done

log() { echo -e "\033[1;32m[NexoPanel Agent]\033[0m $*"; }
err() { echo -e "\033[1;31m[FATAL]\033[0m $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || err "install-agent.sh must be executed as root."
command -v curl >/dev/null 2>&1 || err "curl is required."
command -v systemctl >/dev/null 2>&1 || err "systemctl is required."
command -v setfacl >/dev/null 2>&1 || err "setfacl is required (install the acl package)."
[[ "$(uname -m)" == "x86_64" ]] || err "The prebuilt OpenCode binaries are x86_64 only."

id -u nexopanel >/dev/null 2>&1 || err "The nexopanel user does not exist. Install NexoPanel first."

# 1. Runtime directories
log "Preparing ${AGENT_HOME}..."
mkdir -p "${AGENT_HOME}/.config/opencode" "${AGENT_HOME}/.local/share" "${AGENT_HOME}/.cache" "${AGENT_WORKSPACE}"
chown -R nexopanel:nexopanel "${AGENT_HOME}" "${AGENT_WORKSPACE}"
chmod 0755 "${AGENT_HOME}" "${AGENT_WORKSPACE}"

# The deployment workspace holds the source tree of every deployed
# application. The coding agent works on that code, so the agent service
# needs write access to it.
mkdir -p "${DEPLOYMENT_WORKSPACE}"
chown -R nexopanel:nexopanel "${DEPLOYMENT_WORKSPACE}"
chmod 0700 "${DEPLOYMENT_WORKSPACE}"

# 2. The OpenCode binary
if [[ -x "${AGENT_BINARY}" ]]; then
  log "OpenCode is already installed at ${AGENT_BINARY}."
else
  log "Downloading OpenCode (${OPENCODE_VERSION})..."
  TMP="$(mktemp -d)"
  trap 'rm -rf "${TMP}"' EXIT
  curl -fL --retry 3 -o "${TMP}/${OPENCODE_ARCHIVE}" "${OPENCODE_URL}" \
    || err "Could not download ${OPENCODE_URL}"
  mkdir -p "${AGENT_BIN}"
  tar -xzf "${TMP}/${OPENCODE_ARCHIVE}" -C "${TMP}"
  cp -a "${TMP}/opencode" "${AGENT_BINARY}"
  chmod 0755 "${AGENT_BINARY}"
  rm -rf "${TMP}"
  trap - EXIT
  log "OpenCode installed: $("${AGENT_BINARY}" --version 2>&1 | head -1)"
fi

# 3. Configuration
log "Writing ${AGENT_ENV_FILE}..."
mkdir -p /etc/nexopanel
OPENCODE_PASSWORD_VALUE=""
PROVIDER_ENV_LINES=()
if [[ -f "${AGENT_ENV_FILE}" ]]; then
  OPENCODE_PASSWORD_VALUE="$(grep -E '^OPENCODE_SERVER_PASSWORD=' "${AGENT_ENV_FILE}" | head -1 | cut -d= -f2-)"
  # Reinstalling the agent must not erase the API keys of gateways that are
  # already connected to OpenCode.
  mapfile -t PROVIDER_ENV_LINES < <(
    grep -E '^NEXOPANEL_AGENT_PROVIDER_[A-Z0-9_]{1,48}=' "${AGENT_ENV_FILE}" || true
  )
fi
if [[ -z "${OPENCODE_PASSWORD_VALUE}" ]]; then
  OPENCODE_PASSWORD_VALUE="$(openssl rand -hex 24 2>/dev/null || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
fi

cat > "${AGENT_ENV_FILE}" <<EOF
# NexoPanel OpenCode agent (OpenCode CLI)
#
# The password authenticates the panel -> agent hop. The agent only listens on
# the loopback interface, so this key protects against a local process
# reaching the agent, not against remote access.
#
# Regenerate with: openssl rand -hex 24

OPENCODE_SERVER_PASSWORD=${OPENCODE_PASSWORD_VALUE}
OPENCODE_HOST=${OPENCODE_HOST}
OPENCODE_PORT=${OPENCODE_PORT}
EOF
if (( ${#PROVIDER_ENV_LINES[@]} > 0 )); then
  printf '%s\n' "${PROVIDER_ENV_LINES[@]}" >> "${AGENT_ENV_FILE}"
fi
chown root:nexopanel "${AGENT_ENV_FILE}"
chmod 0640 "${AGENT_ENV_FILE}"

# 4. The systemd unit
log "Installing ${AGENT_UNIT}..."
cat > "${AGENT_UNIT}" <<UNIT
[Unit]
Description=NexoPanel OpenCode Agent (OpenCode CLI)
Documentation=https://opencode.ai/docs/
After=network-online.target nexopanel-llm.service
Wants=network-online.target

[Service]
Type=simple
User=nexopanel
Group=nexopanel
WorkingDirectory=${AGENT_WORKSPACE}
Environment=HOME=${AGENT_HOME}
Environment=XDG_DATA_HOME=${AGENT_HOME}/.local/share
Environment=XDG_CONFIG_HOME=${AGENT_HOME}/.config
Environment=XDG_CACHE_HOME=${AGENT_HOME}/.cache
EnvironmentFile=-/etc/nexopanel/agent.env
EnvironmentFile=-/etc/nexopanel/llm.env
ExecStart=${AGENT_BINARY} serve --hostname \${OPENCODE_HOST} --port \${OPENCODE_PORT}
# The agent runs on demand: a crash is repaired, but a deliberate stop stays
# stopped.  The panel starts the service when a request needs it.
Restart=on-failure
RestartSec=5
# A stop sends SIGTERM: the agent ends with the status 143, which is a
# successful stop and not a failure of the unit.
SuccessExitStatus=143
TimeoutStopSec=20
LimitNOFILE=65536

# Hardening: the agent needs its own home and the working directory it may
# edit. Everything else on the host stays read-only. The deployment
# workspace is writable as well, so the agent can work on the code of a
# deployed application. Managed application roots are writable in the
# sandbox; Unix permissions and the narrow ACL of the selected source limit
# which files the agent can actually change.
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=${AGENT_HOME} ${AGENT_WORKSPACE} ${DEPLOYMENT_WORKSPACE} -${HOSTING_APP_ROOT} -${WEB_ROOT_BASE}
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
RestrictRealtime=true
LockPersonality=true
MemoryDenyWriteExecute=false
SystemCallArchitectures=native
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload

# The panel and the privileged daemon resolve the same paths. Keep them in
# service drop-ins so a custom workspace or application root cannot leave the
# UI, the agent and the ACL grant on different directories.
if systemctl cat nexopanel.service >/dev/null 2>&1; then
  PANEL_DROPIN_DIR="/etc/systemd/system/nexopanel.service.d"
  PANEL_DROPIN="${PANEL_DROPIN_DIR}/opencode-agent.conf"
  mkdir -p "${PANEL_DROPIN_DIR}"
  cat > "${PANEL_DROPIN}" <<PANEL_ENV
[Service]
Environment=NEXOPANEL_AGENT_WORKSPACE=${AGENT_WORKSPACE}
Environment=NEXOPANEL_DEPLOYMENT_WORKSPACE_DIR=${DEPLOYMENT_WORKSPACE}
Environment=NEXOPANEL_HOSTING_APP_ROOT=${HOSTING_APP_ROOT}
Environment=NEXOPANEL_WEB_ROOT_BASE=${WEB_ROOT_BASE}
PANEL_ENV
  chmod 0644 "${PANEL_DROPIN}"
fi
if systemctl cat nexopanel-daemon.service >/dev/null 2>&1; then
  DAEMON_DROPIN_DIR="/etc/systemd/system/nexopanel-daemon.service.d"
  DAEMON_DROPIN="${DAEMON_DROPIN_DIR}/opencode-agent.conf"
  mkdir -p "${DAEMON_DROPIN_DIR}"
  cat > "${DAEMON_DROPIN}" <<DAEMON_ENV
[Service]
Environment=NEXOPANEL_HOSTING_APP_ROOT=${HOSTING_APP_ROOT}
Environment=NEXOPANEL_WEB_ROOT_BASE=${WEB_ROOT_BASE}
DAEMON_ENV
  chmod 0644 "${DAEMON_DROPIN}"
fi
systemctl daemon-reload
# The panel requires the daemon. Restarting the daemon stops the panel, so the
# panel is started again explicitly instead of only being restarted when it
# happens to be active. A failed restart is reported instead of being hidden:
# an installation that ends with a stopped panel is not usable.
if systemctl cat nexopanel-daemon.service >/dev/null 2>&1; then
  if ! systemctl restart nexopanel-daemon.service >/dev/null 2>&1; then
    err "The privileged daemon could not be restarted."
  fi
fi
if systemctl cat nexopanel.service >/dev/null 2>&1; then
  if ! systemctl restart nexopanel.service >/dev/null 2>&1; then
    err "The panel service could not be restarted."
  fi
fi

if [[ "$ENABLE_AT_BOOT" -eq 1 ]]; then
  log "Enabling nexopanel-opencode (the agent starts with the host)..."
  systemctl enable nexopanel-opencode.service >/dev/null 2>&1 || true
else
  # The agent is started by the panel when a request needs it, so the unit
  # must not come up with the host.
  systemctl disable nexopanel-opencode.service >/dev/null 2>&1 || true
fi

if [[ "$START_NOW" -eq 1 ]]; then
  log "Starting nexopanel-opencode..."
  systemctl restart nexopanel-opencode.service

  log "Waiting for the agent to come up..."
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 2 -u "opencode:${OPENCODE_PASSWORD_VALUE}" \
      "http://${OPENCODE_HOST}:${OPENCODE_PORT}/api/info" >/dev/null 2>&1; then
      log "The agent is up on http://${OPENCODE_HOST}:${OPENCODE_PORT}."
      break
    fi
    sleep 2
  done
else
  # The agent stays stopped until the panel needs it.
  systemctl stop nexopanel-opencode.service >/dev/null 2>&1 || true
  log "The agent is installed and stopped - the panel starts it when a request needs it."
  log "Use 'systemctl start nexopanel-opencode' (or --start) to run it permanently."
fi

log "Done. Open the AI section in the panel -> Settings to enable Full Agentic Mode."
