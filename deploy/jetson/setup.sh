#!/usr/bin/env bash
# =====================================================================
# Noesis — one-shot setup for NVIDIA Jetson Orin (Nano / NX / AGX)
# =====================================================================
#   ./setup.sh                      # native Ollama (recommended)
#   ./setup.sh --container-ollama   # Ollama in a jetson-containers image
#   ./setup.sh --max-performance    # also set MAXN power mode + jetson_clocks
#   CHAT_MODEL=qwen2.5-coder:7b ./setup.sh   # override the model choice
#   NOESIS_SKIP_BUILD=1 ./setup.sh           # use images loaded with `docker load`
# =====================================================================
set -euo pipefail
cd "$(dirname "$0")"

MODE=native
MAXPERF=0
for arg in "$@"; do
  case "$arg" in
    --container-ollama) MODE=container ;;
    --max-performance) MAXPERF=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

say() { printf '\033[1;34m[noesis]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[noesis]\033[0m %s\n' "$*" >&2; exit 1; }

# --- 1. Platform checks ----------------------------------------------
[ "$(uname -m)" = "aarch64" ] || die "This script is for Jetson (aarch64). On other machines use the root docker-compose.yml."
L4T=""
if [ -f /etc/nv_tegra_release ]; then
  L4T=$(sed -n 's/^# R\([0-9]*\).*/\1/p' /etc/nv_tegra_release)
  say "Jetson Linux R${L4T} detected ($(head -n1 /etc/nv_tegra_release | cut -c1-60))"
else
  say "warning: /etc/nv_tegra_release not found — continuing, but GPU acceleration may be unavailable"
fi
command -v docker >/dev/null || die "Docker is required (it ships with JetPack; otherwise: sudo apt install docker.io)."
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is required: sudo apt install docker-compose-plugin"
# Check daemon access now, not after the model downloads: on a fresh JetPack
# install the user is usually not in the docker group yet.
if ! DOCKER_ERR=$(docker info 2>&1 >/dev/null); then
  case "$DOCKER_ERR" in
    *"permission denied"*) die "Your user cannot use Docker yet. Run: sudo usermod -aG docker \$USER && newgrp docker   (or log out and back in), then re-run this script." ;;
    *) die "Docker is not running. Start it with: sudo systemctl enable --now docker   (error: ${DOCKER_ERR%%$'\n'*})" ;;
  esac
fi

MEM_GB=$(awk '/MemTotal/ {printf "%d", $2/1024/1024 + 0.5}' /proc/meminfo)
SWAP_GB=$(awk '/SwapTotal/ {printf "%d", $2/1024/1024}' /proc/meminfo)
say "Memory: ${MEM_GB} GB RAM, ${SWAP_GB} GB swap"

# --- 2. Model choice by memory ---------------------------------------
if [ -z "${CHAT_MODEL:-}" ]; then
  if [ "$MEM_GB" -le 9 ]; then CHAT_MODEL="qwen2.5-coder:3b"      # Orin Nano 8 GB
  elif [ "$MEM_GB" -le 17 ]; then CHAT_MODEL="qwen2.5-coder:7b"   # Orin NX 16 GB
  else CHAT_MODEL="qwen2.5-coder:14b"; fi                         # AGX Orin 32/64 GB
fi
EMBED_MODEL="${EMBED_MODEL:-nomic-embed-text}"
say "Chat model: ${CHAT_MODEL} · embedding model: ${EMBED_MODEL}"

if [ "$SWAP_GB" -lt 4 ] && [ "$MEM_GB" -le 9 ]; then
  say "tip: building the images on an 8 GB board is much more reliable with swap:"
  say "     sudo fallocate -l 8G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile"
fi

# --- 3. Power mode (optional) ----------------------------------------
if [ "$MAXPERF" = 1 ]; then
  say "Setting maximum performance (nvpmodel -m 0, jetson_clocks)"
  sudo nvpmodel -m 0 || true
  sudo jetson_clocks || true
fi

# --- 4. .env ----------------------------------------------------------
if [ ! -f .env ]; then
  SECRET=$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
  cat > .env <<ENV
SECRET_KEY=${SECRET}
CHAT_MODEL=${CHAT_MODEL}
EMBED_MODEL=${EMBED_MODEL}
AUTH_MODE=required
ALLOW_REGISTRATION=false
# Ports on the board (host networking). Change them if another service
# already listens on 8000 / 3000, then re-run ./setup.sh.
API_PORT=8000
WEB_PORT=3000
# Optional: create the first account unattended (otherwise the first browser visit creates it):
ADMIN_EMAIL=
ADMIN_PASSWORD=
ENV
  chmod 600 .env
  say "Wrote .env (keep it private: it holds SECRET_KEY)"
else
  say "Using existing .env"
fi
# Values from .env win over the auto-detected ones.
set -a; . ./.env; set +a
API_PORT=${API_PORT:-8000}
WEB_PORT=${WEB_PORT:-3000}

# Host networking shares the board's ports: make sure nothing else holds
# them before downloading anything. Our own containers are stopped first so
# a re-run does not trip over the previous one.
docker compose --env-file .env stop backend frontend >/dev/null 2>&1 || true
# A successful TCP connect means something listens there (bash built-in,
# no extra tools needed).
port_busy() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
for pv in "API_PORT:${API_PORT}" "WEB_PORT:${WEB_PORT}"; do
  var=${pv%%:*}; port=${pv#*:}
  if port_busy "$port"; then
    die "Port ${port} is already in use by another program (find it with: sudo ss -ltnp 'sport = :${port}'). Stop it, or set ${var}=<free port> in deploy/jetson/.env and re-run ./setup.sh."
  fi
done

# --- 5. Model server --------------------------------------------------
PROFILE=()
if [ "$MODE" = native ]; then
  if ! command -v ollama >/dev/null; then
    say "Installing Ollama (official installer; supports JetPack 5 and 6)"
    curl -fsSL https://ollama.com/install.sh | sh
  fi
  OVERRIDE=/etc/systemd/system/ollama.service.d/noesis.conf
  if [ ! -f "$OVERRIDE" ]; then
    say "Configuring Ollama to keep models loaded (keep-alive 24h, 2 models: chat + embeddings)"
    sudo mkdir -p "$(dirname "$OVERRIDE")"
    printf '[Service]\nEnvironment="OLLAMA_KEEP_ALIVE=24h"\nEnvironment="OLLAMA_MAX_LOADED_MODELS=2"\nEnvironment="OLLAMA_NUM_PARALLEL=1"\n' | sudo tee "$OVERRIDE" >/dev/null
    sudo systemctl daemon-reload
    sudo systemctl restart ollama >/dev/null 2>&1 || true
  fi
  sudo systemctl enable --now ollama >/dev/null 2>&1 || true
  for i in $(seq 1 30); do curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break; sleep 2; done
  curl -fsS http://127.0.0.1:11434/api/tags >/dev/null || die "Ollama is not answering on 127.0.0.1:11434"
  say "Pulling ${CHAT_MODEL} and ${EMBED_MODEL} (first time takes a while)"
  ollama pull "${CHAT_MODEL}"
  ollama pull "${EMBED_MODEL}"
else
  if [ -z "${OLLAMA_IMAGE:-}" ]; then
    case "$L4T" in
      35) export OLLAMA_IMAGE="dustynv/ollama:r35.4.1" ;;
      *) export OLLAMA_IMAGE="dustynv/ollama:r36.4.0" ;;
    esac
  fi
  say "Using containerised Ollama: ${OLLAMA_IMAGE}"
  PROFILE=(--profile container-ollama)
  docker compose --env-file .env "${PROFILE[@]}" up -d ollama
  for i in $(seq 1 60); do curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1 && break; sleep 2; done
  docker compose --env-file .env "${PROFILE[@]}" exec -T ollama ollama pull "${CHAT_MODEL}"
  docker compose --env-file .env "${PROFILE[@]}" exec -T ollama ollama pull "${EMBED_MODEL}"
fi

# --- 6. Noesis --------------------------------------------------------
if [ "${NOESIS_SKIP_BUILD:-0}" = 1 ]; then
  say "Starting Noesis from pre-loaded images (NOESIS_SKIP_BUILD=1)"
  docker compose --env-file .env "${PROFILE[@]}" up -d --no-build backend frontend
else
  say "Building and starting Noesis (first build on the device can take 10-20 minutes)"
  docker compose --env-file .env "${PROFILE[@]}" up -d --build backend frontend
fi
API=http://127.0.0.1:${API_PORT}
for i in $(seq 1 90); do curl -fsS "${API}/health/livez" >/dev/null 2>&1 && break; sleep 2; done
curl -fsS "${API}/health/livez" >/dev/null || die "Backend did not become healthy on port ${API_PORT}: docker compose logs backend"
MODEL_STATE=$(curl -fsS "${API}/v1/health/readyz" | grep -o '"llm":{[^}]*}' || true)
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
say "Noesis is up:  http://${IP:-localhost}:${WEB_PORT}   (API health: http://${IP:-localhost}:${API_PORT}/health/readyz)"
say "Model status: ${MODEL_STATE:-see Settings page}"
say "Logs: docker compose logs -f backend   ·   Stop: docker compose down"
