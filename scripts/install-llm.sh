#!/usr/bin/env bash
set -euo pipefail

# Installs the NexoPanel local LLM engine: llama.cpp plus a lightweight GGUF
# model from Hugging Face, running as an unprivileged systemd service on the
# loopback interface.
#
#   sudo ./scripts/install-llm.sh
#   sudo ./scripts/install-llm.sh --model <huggingface-url-to.gguf>
#   sudo ./scripts/install-llm.sh --model-dir /var/lib/nexopanel/llm/models
#
# The engine is registered with the panel as the provider "Local llama.cpp"
# and is used as the default AI engine (Lightweight AI Mode).

LLAMA_HOME="/opt/llama.cpp"
LLAMA_BIN="${LLAMA_HOME}/bin"
LLM_DATA="/var/lib/nexopanel/llm"
LLM_MODELS="${LLM_DATA}/models"
LLM_ENV_FILE="/etc/nexopanel/llm.env"
LLM_UNIT="/etc/systemd/system/nexopanel-llm.service"

LLAMA_BUILD="${LLAMA_BUILD:-b13002}"
LLAMA_RELEASE_URL="https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_BUILD}"
LLAMA_ARCHIVE="llama-${LLAMA_BUILD}-bin-ubuntu-x64.tar.gz"
LLAMA_URL="${LLAMA_RELEASE_URL}/${LLAMA_ARCHIVE}"

# The default model: Qwen2.5 1.5B Instruct, Q4_K_M (~1.0 GB). It is small
# enough to run on a 2-4 core CPU while still supporting tool calls.
MODEL_REPO="Qwen/Qwen2.5-1.5B-Instruct-GGUF"
MODEL_FILE="qwen2.5-1.5b-instruct-q4_k_m.gguf"
MODEL_URL="https://huggingface.co/${MODEL_REPO}/resolve/main/${MODEL_FILE}?download=true"
MODEL_ALIAS="nexopanel-local"

LLM_HOST="127.0.0.1"
LLM_PORT="8091"
LLM_CTX_SIZE="4096"
LLM_PARALLEL="1"
LLM_THREADS="$(nproc 2>/dev/null || echo 4)"
LLM_GPU_LAYERS="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model)
      MODEL_URL="$2"
      MODEL_FILE="${2##*/}"
      MODEL_FILE="${MODEL_FILE%%\?*}"
      shift 2
      ;;
    --model-dir)
      LLM_MODELS="$2"
      shift 2
      ;;
    --port)
      LLM_PORT="$2"
      shift 2
      ;;
    --ctx-size)
      LLM_CTX_SIZE="$2"
      shift 2
      ;;
    --alias)
      MODEL_ALIAS="$2"
      shift 2
      ;;
    *)
      shift
      ;;
  esac
done

log() { echo -e "\033[1;32m[NexoPanel LLM]\033[0m $*"; }
err() { echo -e "\033[1;31m[FATAL]\033[0m $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || err "install-llm.sh must be executed as root."

command -v curl >/dev/null 2>&1 || err "curl is required."
command -v systemctl >/dev/null 2>&1 || err "systemctl is required."

# The llama.cpp release archives are built for x86_64.
[[ "$(uname -m)" == "x86_64" ]] || err "The prebuilt llama.cpp binaries are x86_64 only; build from source on other architectures."

# 1. Runtime directories
log "Preparing ${LLM_DATA}..."
mkdir -p "${LLM_MODELS}" "${LLM_DATA}"
id -u nexopanel >/dev/null 2>&1 || err "The nexopanel user does not exist. Install NexoPanel first."
chown -R nexopanel:nexopanel "${LLM_DATA}"
chmod 0755 "${LLM_DATA}" "${LLM_MODELS}"

# 2. llama.cpp binaries
if [[ -x "${LLAMA_BIN}/llama-server" ]]; then
  log "llama.cpp is already installed at ${LLAMA_BIN}."
else
  log "Downloading llama.cpp (${LLAMA_BUILD})..."
  TMP="$(mktemp -d)"
  trap 'rm -rf "${TMP}"' EXIT
  curl -fL --retry 3 -o "${TMP}/${LLAMA_ARCHIVE}" "${LLAMA_URL}" \
    || err "Could not download ${LLAMA_URL}"
  mkdir -p "${LLAMA_BIN}"
  tar -xzf "${TMP}/${LLAMA_ARCHIVE}" -C "${TMP}"
  cp -a "${TMP}"/llama-*/. "${LLAMA_BIN}/"
  chmod 0755 "${LLAMA_BIN}"/*.so* "${LLAMA_BIN}/llama-"* 2>/dev/null || true
  rm -rf "${TMP}"
  trap - EXIT
  log "llama.cpp installed: $("${LLAMA_BIN}/llama-server" --version 2>&1 | head -1)"
fi

# 3. The model
if [[ -f "${LLM_MODELS}/${MODEL_FILE}" ]]; then
  log "The model ${MODEL_FILE} is already present."
else
  log "Downloading the model from Hugging Face (${MODEL_FILE})..."
  curl -fL --retry 3 -o "${LLM_MODELS}/${MODEL_FILE}.part" "${MODEL_URL}" \
    || err "Could not download ${MODEL_URL}"
  mv "${LLM_MODELS}/${MODEL_FILE}.part" "${LLM_MODELS}/${MODEL_FILE}"
  chown nexopanel:nexopanel "${LLM_MODELS}/${MODEL_FILE}"
fi

# 4. Configuration
log "Writing ${LLM_ENV_FILE}..."
mkdir -p /etc/nexopanel
LLM_API_KEY_VALUE=""
if [[ -f "${LLM_ENV_FILE}" ]]; then
  LLM_API_KEY_VALUE="$(grep -E '^LLM_API_KEY=' "${LLM_ENV_FILE}" | head -1 | cut -d= -f2-)"
fi
if [[ -z "${LLM_API_KEY_VALUE}" ]]; then
  LLM_API_KEY_VALUE="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
fi

cat > "${LLM_ENV_FILE}" <<EOF
# NexoPanel local LLM engine (llama.cpp)
#
# The API key authenticates the panel -> local engine hop. The engine only
# listens on the loopback interface, so this key protects against a local
# process reaching the model, not against remote access.
#
# Regenerate with: openssl rand -hex 32

LLM_MODEL=${LLM_MODELS}/${MODEL_FILE}
LLM_ALIAS=${MODEL_ALIAS}
LLM_HOST=${LLM_HOST}
LLM_PORT=${LLM_PORT}
LLM_CTX_SIZE=${LLM_CTX_SIZE}
LLM_PARALLEL=${LLM_PARALLEL}
LLM_THREADS=${LLM_THREADS}
LLM_GPU_LAYERS=${LLM_GPU_LAYERS}
LLM_API_KEY=${LLM_API_KEY_VALUE}
EOF
chown root:nexopanel "${LLM_ENV_FILE}"
chmod 0640 "${LLM_ENV_FILE}"

# 5. systemd unit
log "Installing ${LLM_UNIT}..."
cat > "${LLM_UNIT}" <<'UNIT'
[Unit]
Description=NexoPanel Local LLM Engine (llama.cpp)
Documentation=https://github.com/ggml-org/llama.cpp
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=nexopanel
Group=nexopanel
WorkingDirectory=/var/lib/nexopanel/llm
Environment=LD_LIBRARY_PATH=/opt/llama.cpp/bin
Environment=LLAMA_ARG_NO_WEBUI=1
EnvironmentFile=-/etc/nexopanel/llm.env
ExecStart=/opt/llama.cpp/bin/llama-server \
  --model ${LLM_MODEL} \
  --alias ${LLM_ALIAS} \
  --host ${LLM_HOST} \
  --port ${LLM_PORT} \
  --ctx-size ${LLM_CTX_SIZE} \
  --parallel ${LLM_PARALLEL} \
  --threads ${LLM_THREADS} \
  --n-gpu-layers ${LLM_GPU_LAYERS} \
  --jinja \
  --no-webui \
  --api-key ${LLM_API_KEY}
Restart=always
RestartSec=5
# The model is mmap'ed; keep the engine away from OOM but never let it take
# the whole host down.
MemoryMax=3G
LimitNOFILE=65536

# Hardening: the engine only needs to read its model and talk to localhost.
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/nexopanel/llm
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
log "Enabling and starting nexopanel-llm..."
systemctl enable nexopanel-llm.service >/dev/null 2>&1 || true
systemctl restart nexopanel-llm.service

log "Waiting for the model to load..."
for _ in $(seq 1 60); do
  if curl -fsS --max-time 2 "http://${LLM_HOST}:${LLM_PORT}/health" >/dev/null 2>&1; then
    log "The local engine is up on http://${LLM_HOST}:${LLM_PORT} (alias: ${MODEL_ALIAS})."
    break
  fi
  sleep 2
done

log "Done. Open the AI section in the panel -> Settings to see the engine status."
log "Lightweight AI Mode is enabled by default: the assistant answers from this local model."
