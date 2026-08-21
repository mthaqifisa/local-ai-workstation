#!/usr/bin/env bash
# =============================================================================
#  mlx-setup.sh — Local MLX AI Workstation (Apple Silicon, macOS)
#
#  Provisions a fully local, zero-API-cost AI platform on an M-series Mac:
#
#    HOST (native, Metal GPU, via uv venv + launchd)
#      • mlx-openai-server   :8000  one server → LM + vision + embeddings
#      • LiteLLM gateway      :4000  OpenAI-compatible router (role aliases)
#      • Control dashboard    :8800  live status + demo view + documentation
#      • mflux (image gen)           isolated CLI tool
#
#    DOCKER (via Colima; reaches host through host.docker.internal)
#      • Open WebUI           :3001  web chat, pick any model, private
#      • SearXNG              :8888  private web search for RAG
#      • Langfuse (optional)  :3000  tracing/observability
#
#  Why this split: Docker on macOS runs a Linux VM with NO Metal access, so all
#  MLX inference MUST run natively on the host. Stateless UIs live in Docker.
#
#  Models are served from ONE mlx-openai-server YAML with on-demand loading, so
#  only the model in use sits in RAM — the right pattern for 64 GB.
#
#  Control:  --bootstrap | --start | --stop | --restart | --status
#            --pull-models | --image "<prompt>" | --help
# =============================================================================
set -uo pipefail
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi

# ─────────────────────────────── CONFIGURATION ────────────────────────────────
SCRIPT_PATH="$(cd "$(dirname "$0")" >/dev/null 2>&1 && pwd)/$(basename "$0")"
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"    # directory containing setup.sh + co-located sources
WORKDIR="${HOME}/.mlx-ai-workstation"
ENV_FILE="$WORKDIR/.env"
VENV="$WORKDIR/.venv"
MODELS_REGISTRY="$WORKDIR/models.custom.tsv"   # role \t repo \t type \t tool_parser \t reasoning_parser
LAUNCH_DIR="$HOME/Library/LaunchAgents"

DOCS_WORKSPACE="${HOME}/MLX-AI/documents"
CODE_WORKSPACE="${HOME}/MLX-AI/source"

PYTHON_VERSION="3.12"                    # 3.12 = safest for the MLX stack in 2026

PORT_MLX=8000; PORT_GATEWAY=4000; PORT_DASHBOARD=8800
PORT_OPENWEBUI=3001; PORT_SEARXNG=8888; PORT_LANGFUSE=3000
PORT_VISION=8081
VISION_MODEL="${MLX_VISION_MODEL:-mlx-community/Qwen3-VL-8B-Instruct-4bit}"

COLIMA_CPU="${COLIMA_CPU:-6}"; COLIMA_MEM="${COLIMA_MEM:-8}"; COLIMA_DISK="${COLIMA_DISK:-80}"

# Bind host: services listen on 0.0.0.0 by DEFAULT so any device on your LAN can
# reach the dashboard, web chat, and gateway by the Mac's IP (good for demos).
# Set LOCAL_ONLY=1 to bind everything to 127.0.0.1 instead (private/single-machine).
# WARNING: 0.0.0.0 has no TLS and the dashboard/gateway have no login — only run it
# on a network you trust. Example lockdown:  LOCAL_ONLY=1 ./mlx-setup.sh --bootstrap
LOCAL_ONLY="${LOCAL_ONLY:-0}"
if [ "$LOCAL_ONLY" = "1" ]; then BIND_HOST="127.0.0.1"; else BIND_HOST="0.0.0.0"; fi

INSTALL_LANGFUSE="${INSTALL_LANGFUSE:-0}"   # set 1 to add Langfuse tracing (heavy)

# ── Models ────────────────────────────────────────────────────────────────────
# Best-per-task lineup for M5 Pro 64 GB (mid-2026). All verified on HF.
# Everything is on_demand — only the active model occupies RAM.
# Format: "hf_repo|role_label|CORE|approx_disk"
CORE_MODELS=(
  "unsloth/Qwen3.6-35B-A3B-UD-MLX-4bit|orchestrator + researcher + BA (MoE 3B active)|CORE|~20 GB"
  "mlx-community/Qwen3.8-27B-4bit|writer + QA — Qwen3.8 dense 4-bit (262K ctx, coexists w/ 35B)|CORE|~16 GB"
  "mlx-community/DeepSeek-R1-Distill-Qwen-32B-4bit|fast reasoner (32B, MIT, <think> CoT)|CORE|~18 GB"
  "mlx-community/Qwen3-Embedding-8B-4bit-DWQ|RAG embeddings|CORE|~5 GB"
)
# HEAVY: already-downloaded on this machine. Enabled in config by default.
# Both are on_demand so they only use RAM when called — never both at once.
HEAVY_MODELS=(
  "mlx-community/Qwen3-Coder-Next-4bit|best coder (80B MoE, SWE-Bench #1, tool-calling)|HEAVY|~42 GB"
  "mlx-community/DeepSeek-R1-Distill-Llama-70B-4bit|deep reasoner (70B, MIT, <think> CoT)|HEAVY|~37 GB"
)
# VISION: Qwen3-VL-8B is small and works well for OCR/screenshots.
# Gemma-4-12B also downloaded for design analysis.
VISION_MODELS=(
  "mlx-community/Qwen3-VL-8B-Instruct-4bit|vision/OCR (SOTA small VLM, ~5 GB)|OPT|~6 GB"
  "mlx-community/gemma-4-12B-4bit|design analysis + vision (Gemma 4, ~10 GB)|OPT|~10 GB"
)
OPTIONAL_MODELS=(
  "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit|lighter coding model (30B MoE, ~15 GB)|OPT|~15 GB"
  "mlx-community/Devstral-Small-2-4bit|alt coder (Mistral 24B, 256K ctx)|OPT|~14 GB"
  "richardyoung/Kimi-K2-Instruct-0905-MLX-4bit|Kimi K2.6 alternate coder (1T params/32B active, SWE-Bench top, 262K ctx)|OPT|~42 GB"
)

# ───────────────────────────────── LOGGING ────────────────────────────────────
c_reset=$'\033[0m'; c_blue=$'\033[1;34m'; c_grn=$'\033[1;32m'
c_yel=$'\033[1;33m'; c_red=$'\033[1;31m'; c_cyn=$'\033[1;36m'
log()  { printf "\n%s==>%s %s\n" "$c_blue" "$c_reset" "$*"; }
ok()   { printf "%s  ok%s  %s\n" "$c_grn" "$c_reset" "$*"; }
warn() { printf "%s   !%s  %s\n" "$c_yel" "$c_reset" "$*"; }
err()  { printf "%s   x%s  %s\n" "$c_red" "$c_reset" "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }
opt()  { "$@" || warn "non-fatal: $*"; }
hr()   { printf "%s%s%s\n" "$c_cyn" "────────────────────────────────────────────────────" "$c_reset"; }

# ─────────────────────────────── .env HELPERS ─────────────────────────────────
ensure_env_file() { mkdir -p "$WORKDIR"; [ -f "$ENV_FILE" ] || : > "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
get_env() { ensure_env_file; sed -n "s/^$1=//p" "$ENV_FILE" | head -n1; }
set_env() {
    ensure_env_file; local key="$1" val="$2" tmp; tmp="$(mktemp)"
    grep -v "^${key}=" "$ENV_FILE" > "$tmp" 2>/dev/null || true
    printf '%s=%s\n' "$key" "$val" >> "$tmp"; mv "$tmp" "$ENV_FILE"; chmod 600 "$ENV_FILE"
}
HF() { "$VENV/bin/hf" "$@"; }             # always use the venv's Hugging Face CLI

# ─────────────────────────────── HEALTH PROBES ────────────────────────────────
http_ok() { have curl && curl -fsS -m 4 "$1" >/dev/null 2>&1; }
docker_up() { have docker && docker info >/dev/null 2>&1; }
dc() { if docker compose version >/dev/null 2>&1; then docker compose "$@"; else docker-compose "$@"; fi; }
mlx_ok()      { http_ok "http://127.0.0.1:$PORT_MLX/v1/models"; }
gateway_ok()  { http_ok "http://127.0.0.1:$PORT_GATEWAY/health/liveliness"; }
dashboard_ok(){ http_ok "http://127.0.0.1:$PORT_DASHBOARD/"; }

# =============================================================================
#  PHASE 0 — PREFLIGHT
# =============================================================================
preflight() {
    log "Preflight"
    [ "$(uname -s)" = "Darwin" ] || { err "macOS only."; exit 1; }
    [ "$(uname -m)" = "arm64" ]  || { err "Apple Silicon (arm64) required for MLX/Metal."; exit 1; }
    ok "macOS $(sw_vers -productVersion 2>/dev/null) on $(uname -m)"

    local ram_gb; ram_gb=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1073741824 ))
    [ "$ram_gb" -ge 60 ] && ok "RAM: ${ram_gb} GB" \
        || warn "RAM: ${ram_gb} GB — the 27B/80B models expect ~64 GB; use smaller quants if low."
    local free_gb; free_gb=$(df -g "$HOME" 2>/dev/null | awk 'NR==2{print $4}' || echo 999)
    [ "$free_gb" -lt 120 ] && warn "Disk: ${free_gb} GB free (models need ~60-120 GB)" \
                           || ok "Disk: ${free_gb} GB free"

    cat <<BANNER

${c_yel}This installs a fully local AI platform in: ${WORKDIR}${c_reset}
  Inference stays on-device (Metal). No API keys, no per-token cost, no data egress.
BANNER
    printf "Proceed? [y/N] "; read -r r; case "$r" in y|Y|yes|YES) ;; *) echo "Cancelled."; exit 0 ;; esac
}

# =============================================================================
#  PHASE 1 — SYSTEM TOOLS
# =============================================================================
setup_xcode_clt() {
    log "Xcode Command Line Tools"
    if xcode-select -p >/dev/null 2>&1; then ok "already installed"; return; fi
    warn "An installer popup will appear — click Install and wait."
    xcode-select --install >/dev/null 2>&1 || true
    printf "Waiting"; while ! xcode-select -p >/dev/null 2>&1; do printf "."; sleep 5; done
    printf "\n"; ok "Xcode CLT ready"
}

setup_homebrew() {
    log "Homebrew"
    if ! have brew; then
        NONINTERACTIVE=1 /bin/bash -c \
            "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
            || { err "Homebrew install failed."; exit 1; }
    fi
    [ -x /opt/homebrew/bin/brew ] && eval "$(/opt/homebrew/bin/brew shellenv)"
    grep -q 'brew shellenv' "$HOME/.zprofile" 2>/dev/null || \
        echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> "$HOME/.zprofile"
    ok "$(brew --version | head -n1)"
}

setup_core_tools() {
    log "System packages"
    # uv drives all Python work; ffmpeg is for media in content pipelines; colima+docker for UIs.
    for p in uv git jq wget ffmpeg colima docker docker-compose node; do
        if brew list "$p" >/dev/null 2>&1; then ok "$p present"
        else log "installing $p"; opt brew install "$p"; fi
    done
    have uv && ok "uv $(uv --version 2>/dev/null)"
}

# =============================================================================
#  PHASE 2 — PYTHON ENV (uv, native host)  — the flawless-Python part
# =============================================================================
venv_ok() {
    # litellm is intentionally NOT here — it runs as an isolated uv tool (see below).
    [ -x "$VENV/bin/python" ] && [ -x "$VENV/bin/mlx-openai-server" ] \
    && "$VENV/bin/python" -c "import mlx, mlx_lm, mlx_vlm, flask, psutil, yaml, requests" >/dev/null 2>&1
}
setup_python() {
    log "Python environment (uv, Python ${PYTHON_VERSION})"
    mkdir -p "$WORKDIR"                         # <-- ensure work dir exists before any venv work
    if venv_ok; then ok "virtualenv verified"; return; fi
    # Build a fresh interpreter only if none exists; otherwise keep it and just
    # (re)install packages — a failed verification must never trigger a multi-GB rebuild.
    if [ ! -x "$VENV/bin/python" ]; then
        [ -d "$VENV" ] && { warn "incomplete venv — rebuilding"; rm -rf "$VENV"; }
        uv venv --python "$PYTHON_VERSION" "$VENV" || { err "uv venv failed"; exit 1; }
    else
        warn "venv exists; re-installing packages and re-verifying (no rebuild)"
    fi

    # Install mlx-openai-server 1.8+ and let it pin the MLX stack (mlx, mlx-lm,
    # mlx-vlm, mlx-embeddings, fastapi, pyyaml, rich are all its dependencies).
    #
    # VERSION LOCK (learned the hard way): the multi-model `--config` YAML mode only
    # exists in mlx-openai-server >=1.6 (we require >=1.8). Those builds depend on
    # mlx-lm >=0.31.3, which requires transformers >=5.0.0. So we must be on the
    # MODERN set. The earlier '__module__' crash was a transformers 5.0.0 *release
    # candidate* paired with an unready mlx-lm; stable 5.x + mlx-lm 0.31.3 are a
    # matched pair and import cleanly. Pinning transformers <5 silently drags the
    # server back to 1.3.12 (single-model, no --config) — which is the bug we hit.
    log "installing MLX + serving stack (this pulls a lot on first run)..."
    uv pip install --python "$VENV/bin/python" \
        "mlx-openai-server>=1.8.1" \
        "transformers>=5.0.0" \
        "mlx-vlm>=0.5.0" \
        "huggingface_hub" \
        "flask" "psutil" "requests" "python-dotenv" "python-docx" \
        || { err "pip install failed"; exit 1; }
    # mlx-vlm>=0.5 carries the 'gemma4_unified' module (added after 0.4.4) plus the
    # qwen3_vl / gemma3 archs, so the vision models in VISION_MODELS can at least LOAD.
    # (Generation through the multimodal path is a separate probe — see docs/Guide.)

    # Isolated CLI tools moved to setup_cli_tools() so they run even when the venv
    # already verifies on a re-run (this function returns early in that case).

    if venv_ok; then
        uv pip freeze --python "$VENV/bin/python" > "$WORKDIR/requirements.lock" 2>/dev/null || true
        ok "virtualenv ready; pinned versions saved to requirements.lock"
    else
        err "venv verification failed. The actual cause is printed below:"
        echo "  --- import check ---"
        "$VENV/bin/python" -c "import mlx, mlx_lm, mlx_vlm, mlx_embeddings, flask, psutil, yaml, requests; print('  all imports OK -> a required binary is what is missing')" 2>&1 | sed 's/^/  /'
        echo "  --- key binaries in .venv/bin ---"
        ls -1 "$VENV/bin" 2>/dev/null | grep -Ei 'mlx-openai|^hf$' | sed 's/^/  /' || echo "  (none matched)"
        err "Paste the block above and we'll fix the specific package."
        exit 1
    fi
}

# Isolated gateway + image tools — kept OUT of the venv to avoid dependency
# conflicts, and idempotent so re-runs always ensure they're present.
setup_cli_tools() {
    log "Isolated CLI tools (LiteLLM gateway + mflux)"
    if uv tool list 2>/dev/null | grep -q '^litellm'; then ok "litellm present"
    else
        uv tool install --force "litellm[proxy]" >/dev/null 2>&1 && ok "litellm installed" \
            || { err "litellm tool install failed — retry: uv tool install \"litellm[proxy]\""; exit 1; }
    fi
    if uv tool list 2>/dev/null | grep -q '^mflux'; then ok "mflux present"
    else
        uv tool install --force mflux >/dev/null 2>&1 && ok "mflux installed" \
            || warn "mflux skipped (image gen optional) — 'uv tool install mflux' to retry"
    fi
}

# =============================================================================
#  PHASE 2b — OPENCODE (Xcode 27 ACP coding agent + local model provider)
# =============================================================================
setup_opencode() {
    log "opencode (Xcode 27 ACP agent + local model config)"

    # Install via the official tap — it tracks releases faster than homebrew-core.
    if have opencode && opencode --version >/dev/null 2>&1; then
        ok "opencode $(opencode --version 2>/dev/null) already installed"
    else
        if brew tap anomalyco/tap >/dev/null 2>&1; then
            brew install anomalyco/tap/opencode >/dev/null 2>&1 \
                && ok "opencode installed (anomalyco/tap)" \
                || { warn "brew install anomalyco/tap/opencode failed — falling back to npm"
                     npm install -g opencode-ai >/dev/null 2>&1 \
                         && ok "opencode installed (npm)" \
                         || { err "opencode install failed — skipping"; return; }; }
        else
            npm install -g opencode-ai >/dev/null 2>&1 \
                && ok "opencode installed (npm)" \
                || { err "opencode install failed — skipping"; return; }
        fi
    fi

    # Global config: point opencode at the local MLX inference server.
    # Uses @ai-sdk/openai-compatible so any OpenAI-compatible endpoint works.
    local CFG_DIR="$HOME/.config/opencode"
    mkdir -p "$CFG_DIR"
    cat > "$CFG_DIR/config.json" <<OCEOF
{
  "\$schema": "https://opencode.ai/config.json",
  "provider": {
    "mlx-local": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Local MLX",
      "options": {
        "baseURL": "http://127.0.0.1:${PORT_MLX}/v1",
        "apiKey": "not-needed"
      },
      "models": {
        "qwen3-coder-next": {
          "name": "Qwen3-Coder-Next 80B (SWE-Bench #1)",
          "limit": {
            "context": 32768,
            "output": 4096
          }
        }
      }
    }
  },
  "model": "mlx-local/qwen3-coder-next"
}
OCEOF
    ok "opencode config → $CFG_DIR/config.json  (model: mlx-local/qwen3-coder-next)"

    # Print Xcode 27 registration steps (can't automate the GUI).
    local oc_bin; oc_bin="$(command -v opencode || echo '/opt/homebrew/bin/opencode')"
    cat <<XCODE

  ${c_cyn}Xcode 27 — register opencode as an ACP Agent (one-time, manual):${c_reset}
    1. Xcode → Settings → Intelligence → "Add an Agent…"
    2. Set executable path: ${oc_bin}
    3. Xcode launches opencode and connects via ACP for full agentic coding.

  ${c_cyn}Xcode 27 — add local model as Model Provider (for inline completions):${c_reset}
    1. Xcode → Settings → Intelligence → "Add Model Provider"
    2. Toggle: Locally Hosted
    3. Base URL:  http://127.0.0.1:${PORT_MLX}/v1
    4. Model:     qwen3-coder-next
XCODE
}

# =============================================================================
#  PHASE 3 — HUGGING FACE AUTH + MODEL DOWNLOADS  (uses new `hf` CLI)
# =============================================================================
#  SECRETS — prompt once, store in .env (chmod 600), re-use silently. Re-run any
#  time with `--configure`. Visible input (per user preference) so pastes are easy
#  to eyeball; nothing is echoed to shell history.
# =============================================================================
_mask() {   # show a short masked preview of a secret, e.g. hf_ab…9c2
    local v="$1"; local n=${#v}
    if [ "$n" -le 8 ]; then printf '••••'; else printf '%s…%s' "${v:0:4}" "${v: -3}"; fi
}

# prompt_secret KEY "Label" REQUIRED("yes"/"no") HINT
prompt_secret() {
    local key="$1" label="$2" required="$3" hint="$4" cur; cur="$(get_env "$key")"
    if [ "${MLX_NONINTERACTIVE:-0}" = "1" ]; then     # wizard/CI: never prompt, use .env as-is
        [ -n "$cur" ] && ok "$label present" || { [ "$required" = yes ] && warn "$label missing (required)"; }
        return 0
    fi
    if [ -n "$cur" ]; then
        printf "  %s%s%s is set [%s]. Replace? [y/N] " "$c_cyn" "$label" "$c_reset" "$(_mask "$cur")"
        read -r ans; case "$ans" in y|Y|yes|YES) ;; *) ok "$label kept"; return 0 ;; esac
    fi
    [ -n "$hint" ] && printf "  %s%s%s\n" "$c_yel" "$hint" "$c_reset"
    while :; do
        printf "  paste %s%s%s%s: " "$c_cyn" "$label" "$c_reset" "$([ "$required" = yes ] && echo ' (required)' || echo ' (Enter to skip)')"
        read -r val
        if [ -z "$val" ]; then
            if [ "$required" = yes ]; then err "$label is required — get one and paste it, or Ctrl-C to abort."; continue; fi
            warn "$label skipped — the feature that needs it stays off until you run --configure"; return 0
        fi
        set_env "$key" "$val"; ok "$label saved to .env"; return 0
    done
}

configure_secrets() {
    log "Secrets (stored in $ENV_FILE, chmod 600 — never in shell history or the repo)"
    # 1) Hugging Face token — REQUIRED (model downloads). Free token, 1 minute to make.
    prompt_secret HF_TOKEN "Hugging Face token" yes \
        "Create a free READ token at https://huggingface.co/settings/tokens (also needed to accept Gemma's license)."
    local tok; tok="$(get_env HF_TOKEN)"
    if [ -n "$tok" ]; then
        HF auth login --token "$tok" >/dev/null 2>&1 && ok "Hugging Face: logged in" \
            || warn "HF login didn't verify — public repos still work; gated (Gemma) may 403"
    fi
    # 2) Telegram — OPTIONAL (Layer 4 bridge). Bot obeys only your numeric ID.
    prompt_secret TELEGRAM_BOT_TOKEN "Telegram bot token" no \
        "From @BotFather: send /newbot, follow prompts, copy the token it gives you."
    prompt_secret TELEGRAM_USER_ID "Telegram user ID" no \
        "Your numeric ID from @userinfobot — the bridge will accept commands only from this ID."
    # 3) Dashboard admin password — OPTIONAL, only matters when the control UI is
    #    exposed beyond localhost (BIND_HOST=0.0.0.0). Localhost stays password-free.
    prompt_secret DASHBOARD_PASSWORD "Dashboard admin password" no \
        "Only needed if you reach the :$PORT_DASHBOARD control panel from other machines (LAN). Protects persona/model/service controls."
}

# Verify a repo landed in the HF cache. The `hf` CLI in current huggingface_hub
# raises its success exit (code 0) as an *uncaught* exception, so the process exit
# code is unreliable — we judge success by whether the snapshot actually exists.
hf_cache_dir() { printf '%s/models--%s' "${HF_HOME:-$HOME/.cache/huggingface}/hub" "$(printf '%s' "$1" | sed 's#/#--#g')"; }
hf_download_verify() {   # $1 = repo id → 0 if present in cache after the attempt
    local repo="$1" dir; dir="$(hf_cache_dir "$repo")"
    HF download "$repo" || true          # ignore the CLI's Exit(0)-as-traceback quirk
    [ -d "$dir/snapshots" ] && [ -n "$(ls -A "$dir/snapshots" 2>/dev/null)" ]
}

download_one() {   # $1 = repo id
    local repo="$1"
    case "$repo" in
        *gemma*) if [ "$(get_env HF_SKIP_GEMMA)" = "1" ]; then warn "skip $repo (no HF login)"; return; fi ;;
    esac
    printf "  ↓ downloading %s ...\n" "$repo"   # hf shows its own progress bars below
    if hf_download_verify "$repo"; then ok "downloaded $repo"
    else warn "download failed: $repo (check the repo id / HF login / disk)"; fi
}

download_core_models() {
    log "Downloading CORE models via 'hf download' (resumable; cached in ~/.cache/huggingface)"
    for entry in "${CORE_MODELS[@]}"; do
        local repo="${entry%%|*}" rest="${entry#*|}" role="${rest%%|*}"
        printf "  • %-45s %s\n" "$repo" "$role"
        download_one "$repo"
    done
}

pull_optional_models() {
    log "Optional models"
    local i=1
    for entry in "${OPTIONAL_MODELS[@]}"; do
        local repo="${entry%%|*}" rest="${entry#*|}" role="${rest%%|*}" sz="${entry##*|}"
        printf "  %d) %-45s %s (%s)\n" "$i" "$repo" "$role" "$sz"; i=$((i+1))
    done
    [ "$i" = "1" ] && { ok "none configured"; return; }
    printf "Enter numbers to download (space-separated), 'all', or Enter to skip: "; read -r picks
    [ -z "$picks" ] && { ok "no optional models pulled"; return; }
    local idx=1
    for entry in "${OPTIONAL_MODELS[@]}"; do
        local repo="${entry%%|*}" want=0
        case "$picks" in all|ALL) want=1 ;; *) for n in $picks; do [ "$n" = "$idx" ] && want=1; done ;; esac
        [ "$want" = "1" ] && download_one "$repo"
        idx=$((idx+1))
    done
}

pull_heavy_models() {
    log "Heavy models (large; on-demand). These enable best-in-class coding + a 70B."
    for entry in "${HEAVY_MODELS[@]}"; do
        local repo="${entry%%|*}" rest="${entry#*|}" role="${rest%%|*}" sz="${entry##*|}"
        printf "  • %-46s %s (%s)\n" "$repo" "$role" "$sz"
        download_one "$repo"
    done
    ok "heavy models downloaded — uncomment their blocks in mlx-server.config.yaml (or use --add-model) and load-probe"
}

pull_vision_models() {
    log "Vision models (PROBE-FIRST). Need mlx-vlm>=0.5 + the multimodal generation probe."
    for entry in "${VISION_MODELS[@]}"; do
        local repo="${entry%%|*}" rest="${entry#*|}" role="${rest%%|*}" sz="${entry##*|}"
        printf "  • %-46s %s (%s)\n" "$repo" "$role" "$sz"
        download_one "$repo"
    done
    ok "vision models downloaded — uncomment ONE at a time in the config, restart, and probe with a real image"
}


# =============================================================================
#  PHASE 4 — mlx-openai-server CONFIG (one server, many models, on-demand)
# =============================================================================
write_mlx_config() {
    log "mlx-openai-server config"
    local CFG="$WORKDIR/mlx-server.config.yaml"
    cat > "$CFG" <<YAMLEOF
server:
  host: "${BIND_HOST}"
  port: ${PORT_MLX}
  log_level: INFO
  log_file: "${WORKDIR}/logs/mlx-inference.log"

models:
  # All models on_demand:true — only the active model occupies RAM. 64 GB supports
  # one large model at a time (40 GB coder OR 37 GB 70B, not both). Sequential
  # subagent dispatch keeps them from loading simultaneously.

  # ── Orchestrator / Researcher / BA (Qwen3.6-35B MoE, ~20 GB, 3.3B active) ──
  - model_path: unsloth/Qwen3.6-35B-A3B-UD-MLX-4bit
    served_model_name: qwen36-35b
    model_type: lm
    enable_auto_tool_choice: true
    tool_call_parser: qwen3_coder
    reasoning_parser: qwen3
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 2
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 4096
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 600

  # ── Writer / QA (Qwen3.8-27B dense 4-bit, ~16 GB — coexists with 35B MoE) ──
  - model_path: mlx-community/Qwen3.8-27B-4bit
    served_model_name: qwen38-27b
    model_type: lm
    enable_auto_tool_choice: true
    tool_call_parser: qwen3_coder
    reasoning_parser: qwen3
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 2
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 4096
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 600

  # ── Fast Reasoner (DeepSeek-R1-Distill-Qwen-32B, ~18 GB) ──
  - model_path: mlx-community/DeepSeek-R1-Distill-Qwen-32B-4bit
    served_model_name: deepseek-r1-32b
    model_type: lm
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 2
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 8192
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 600

  # ── Deep Reasoner (DeepSeek-R1-Distill-Llama-70B, ~37 GB) ──
  - model_path: mlx-community/DeepSeek-R1-Distill-Llama-70B-4bit
    served_model_name: deepseek-r1-70b
    model_type: lm
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 1
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 8192
    queue_timeout: 1200
    on_demand: true
    on_demand_idle_timeout: 300

  # ── Best Coder (Qwen3-Coder-Next 80B MoE, ~42 GB, SWE-Bench #1) ──
  - model_path: mlx-community/Qwen3-Coder-Next-4bit
    served_model_name: qwen3-coder-next
    model_type: lm
    enable_auto_tool_choice: true
    tool_call_parser: qwen3_coder
    reasoning_parser: qwen3
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 1
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 4096
    queue_timeout: 1200
    on_demand: true
    on_demand_idle_timeout: 300

  # ── Fast Coder (Qwen3-Coder-30B-A3B MoE, ~17 GB, fits alongside other models) ──
  - model_path: mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit
    served_model_name: qwen3-coder-30b
    model_type: lm
    enable_auto_tool_choice: true
    tool_call_parser: qwen3_coder
    reasoning_parser: qwen3
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 1
    prompt_cache_max_bytes: 2147483648
    default_max_tokens: 4096
    queue_timeout: 600
    on_demand: true
    on_demand_idle_timeout: 300

  # ── RAG Embeddings ──
  - model_path: mlx-community/Qwen3-Embedding-8B-4bit-DWQ
    served_model_name: qwen3-embed
    model_type: embeddings
    on_demand: true
    on_demand_idle_timeout: 900

  # ── Vision / OCR (Qwen3-VL-8B, ~5.4 GB) ──
  - model_path: mlx-community/Qwen3-VL-8B-Instruct-4bit
    served_model_name: qwen3-vl-8b
    model_type: multimodal
    context_length: 16384
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    default_max_tokens: 2048
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 300

  # ── Design / Vision Analysis (Gemma-4-12B, ~10 GB) — multimodal: gemma4_unified arch ──
  - model_path: mlx-community/gemma-4-12B-4bit
    served_model_name: gemma4-12b
    model_type: multimodal
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 1
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 2048
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 300

  # ── Gemma-4-31B (large general-purpose, ~18 GB) — multimodal: gemma4_unified arch ──
  - model_path: mlx-community/gemma-4-31B-4bit
    served_model_name: gemma4-31b
    model_type: multimodal
    context_length: 32768
    kv_bits: 8
    kv_group_size: 64
    batch_completion_size: 2
    batch_prefill_size: 1
    prompt_cache_size: 1
    prompt_cache_max_bytes: 4294967296
    default_max_tokens: 2048
    queue_timeout: 900
    on_demand: true
    on_demand_idle_timeout: 300
YAMLEOF
    ok "wrote $CFG"
    append_custom_mlx_models "$CFG"
}

# Append every registered custom model to the mlx-openai-server config's models: list.
append_custom_mlx_models() {
    [ -f "$MODELS_REGISTRY" ] || return 0
    local role repo mtype tparse rparse
    while IFS=$'\t' read -r role repo mtype tparse rparse; do
        [ -z "$role" ] && continue
        case "$role" in \#*) continue ;; esac
        {
            printf '\n  # ── custom: %s ──\n' "$role"
            printf '  - model_path: %s\n'          "$repo"
            printf '    served_model_name: %s\n'    "$role"
            printf '    model_type: %s\n'           "${mtype:-lm}"
            if [ -n "$tparse" ] && [ "$tparse" != "-" ]; then
                printf '    enable_auto_tool_choice: true\n'
                printf '    tool_call_parser: %s\n' "$tparse"
            fi
            [ -n "$rparse" ] && [ "$rparse" != "-" ] && printf '    reasoning_parser: %s\n' "$rparse"
            case "${mtype:-lm}" in
              lm|multimodal)
                # Conservative ceiling: registry models can be 40 GB+ (coder-next, 70B), so
                # keep context modest and KV quantized so a big model + big context still fits 64 GB.
                printf '    context_length: 32768\n'
                printf '    kv_bits: 8\n'
                printf '    kv_group_size: 64\n'
                printf '    batch_completion_size: 2\n'
                printf '    batch_prefill_size: 1\n'
                printf '    prompt_cache_size: 1\n'
                printf '    prompt_cache_max_bytes: 4294967296\n'   # 4 GB KV cap
                ;;
            esac
            printf '    on_demand: true\n'
            printf '    on_demand_idle_timeout: 600\n'
        } >> "$1"
        ok "  + custom model: $role → $repo"
    done < "$MODELS_REGISTRY"
}
write_litellm_config() {
    log "LiteLLM gateway config"
    local CFG="$WORKDIR/litellm.config.yaml"
    cat > "$CFG" <<YAMLEOF
model_list:
  # ── Specialty aliases (role:model — clusters by role in OWUI dropdown) ──
  - model_name: "orchestrator:qwen3.6-35b"
    litellm_params: { model: "openai/qwen36-35b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "researcher:qwen3.6-35b"
    litellm_params: { model: "openai/qwen36-35b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "ba:qwen3.6-35b"
    litellm_params: { model: "openai/qwen36-35b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "coder:qwen3-coder-next"
    litellm_params: { model: "openai/qwen3-coder-next", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "dev:qwen3-coder-next"
    litellm_params: { model: "openai/qwen3-coder-next", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "coder:qwen3-coder-30b"
    litellm_params: { model: "openai/qwen3-coder-30b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "dev:qwen3-coder-30b"
    litellm_params: { model: "openai/qwen3-coder-30b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "coder:qwen3.8-27b"
    litellm_params: { model: "openai/qwen38-27b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "writer:qwen3.8-27b"
    litellm_params: { model: "openai/qwen38-27b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qa:qwen3.8-27b"
    litellm_params: { model: "openai/qwen38-27b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "reasoner:deepseek-r1-32b"
    litellm_params: { model: "openai/deepseek-r1-32b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "reasoner:deepseek-r1-70b"
    litellm_params: { model: "openai/deepseek-r1-70b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "deep-reasoner:deepseek-r1-70b"
    litellm_params: { model: "openai/deepseek-r1-70b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "vision:qwen3-vl-8b"
    litellm_params: { model: "openai/qwen3-vl-8b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "designer:gemma4-12b"
    litellm_params: { model: "openai/gemma4-12b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "designer:gemma4-31b"
    litellm_params: { model: "openai/gemma4-31b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "embed:qwen3-8b"
    litellm_params: { model: "openai/qwen3-embed", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  # ── Bare names (backward compat — direct model access by name) ──
  - model_name: "qwen36-35b"
    litellm_params: { model: "openai/qwen36-35b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qwen38-27b"
    litellm_params: { model: "openai/qwen38-27b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "deepseek-r1-32b"
    litellm_params: { model: "openai/deepseek-r1-32b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "deepseek-r1-70b"
    litellm_params: { model: "openai/deepseek-r1-70b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qwen3-coder-next"
    litellm_params: { model: "openai/qwen3-coder-next", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qwen3-coder-30b"
    litellm_params: { model: "openai/qwen3-coder-30b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qwen3-embed"
    litellm_params: { model: "openai/qwen3-embed", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "qwen3-vl-8b"
    litellm_params: { model: "openai/qwen3-vl-8b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "gemma4-12b"
    litellm_params: { model: "openai/gemma4-12b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
  - model_name: "gemma4-31b"
    litellm_params: { model: "openai/gemma4-31b", api_base: "http://127.0.0.1:${PORT_MLX}/v1", api_key: "not-needed" }
YAMLEOF
    append_custom_litellm_models "$CFG"
    cat >> "$CFG" <<YAMLEOF

litellm_settings:
  drop_params: true
  request_timeout: 1200

router_settings:
  enable_pre_call_checks: false

general_settings:
  health_check_interval: 86400
YAMLEOF
    ok "wrote $CFG"
}

# Append every registered custom model as a LiteLLM role alias → mlx-openai-server.
append_custom_litellm_models() {
    [ -f "$MODELS_REGISTRY" ] || return 0
    local role repo mtype tparse rparse
    while IFS=$'\t' read -r role repo mtype tparse rparse; do
        [ -z "$role" ] && continue
        case "$role" in \#*) continue ;; esac
        printf '  - model_name: %s\n    litellm_params: { model: openai/%s, api_base: http://127.0.0.1:%s/v1, api_key: not-needed }\n' \
            "$role" "$role" "$PORT_MLX" >> "$1"
    done < "$MODELS_REGISTRY"
}

# =============================================================================
#  PHASE 6 — START SCRIPTS + SELF-HEAL
# =============================================================================
write_launchers() {
    log "Service launchers"
    mkdir -p "$WORKDIR/logs"

    cat > "$WORKDIR/repair_venv.sh" <<REPAIREOF
#!/usr/bin/env bash
VENV="$VENV"
"\$VENV/bin/python" -c "import mlx, mlx_lm, mlx_vlm, flask, psutil, yaml, requests" >/dev/null 2>&1 && exit 0
echo "[repair] venv unhealthy — rerun: ./mlx-setup.sh --bootstrap" >&2
exit 1
REPAIREOF
    chmod +x "$WORKDIR/repair_venv.sh"

    cat > "$WORKDIR/start_mlx.sh" <<SHEOF
#!/usr/bin/env bash
set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
exec "$VENV/bin/mlx-openai-server" launch --config "$WORKDIR/mlx-server.config.yaml"
SHEOF

    cat > "$WORKDIR/start_gateway.sh" <<SHEOF
#!/usr/bin/env bash
set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
# litellm runs as an isolated uv tool (installed to ~/.local/bin). Prefer it on PATH,
# and fall back to 'uv tool run' so the gateway self-heals even if the shim moved.
LITELLM="\$(command -v litellm || echo "$HOME/.local/bin/litellm")"
if [ -x "\$LITELLM" ]; then
    exec "\$LITELLM" --config "$WORKDIR/litellm.config.yaml" --host 0.0.0.0 --port ${PORT_GATEWAY}
else
    exec uv tool run --from "litellm[proxy]" litellm --config "$WORKDIR/litellm.config.yaml" --host 0.0.0.0 --port ${PORT_GATEWAY}
fi
SHEOF

    cat > "$WORKDIR/start_dashboard.sh" <<SHEOF
#!/usr/bin/env bash
bash "$WORKDIR/repair_venv.sh" || { sleep 30; exit 1; }
set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
export MLX_WORKDIR="$WORKDIR"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
exec "$VENV/bin/python" "$WORKDIR/dashboard/app.py"
SHEOF

    # Resident vision server (mlx_vlm.server). Launched WITHOUT --model so it costs no
    # memory until the first image request, then keeps that model warm — fast repeat
    # calls, and it sidesteps mlx-openai-server's multimodal hang entirely.
    cat > "$WORKDIR/start_vision.sh" <<SHEOF
#!/usr/bin/env bash
bash "$WORKDIR/repair_venv.sh" || { sleep 30; exit 1; }
set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
if [ -x "$VENV/bin/mlx_vlm.server" ]; then
    exec "$VENV/bin/mlx_vlm.server" --port ${PORT_VISION}
else
    exec "$VENV/bin/python" -m mlx_vlm.server --port ${PORT_VISION}
fi
SHEOF
    chmod +x "$WORKDIR"/start_*.sh
    ok "launchers created"
}

# =============================================================================
#  PHASE 7 — DOCKER UIs (Open WebUI + SearXNG, optional Langfuse)
# =============================================================================
setup_colima() {
    log "Colima (Docker engine)"
    if docker_up; then ok "Docker already running"; return; fi
    opt colima start --cpu "$COLIMA_CPU" --memory "$COLIMA_MEM" --disk "$COLIMA_DISK"
    for _ in $(seq 1 30); do docker_up && break; sleep 1; done
    docker_up && ok "Docker active via Colima" || warn "Docker startup timed out"
}

# Start Colima automatically on login so the Docker-based UIs (Open WebUI, SearXNG)
# — which use --restart unless-stopped — come back after a reboot with no manual step.
# One-shot at login (not KeepAlive: `colima start` returns once the VM is up).
setup_colima_autostart() {
    log "Colima login autostart"
    local label="com.mlxstack.colima" plist="$HOME/Library/LaunchAgents/com.mlxstack.colima.plist"
    local runner="$WORKDIR/run_colima.sh" cbin; cbin="$(command -v colima || echo /opt/homebrew/bin/colima)"
    mkdir -p "$HOME/Library/LaunchAgents" "$WORKDIR/logs"
    # Write run_colima.sh with absolute binary path — also restarts Docker containers
    # force-stop first to clear stale Lima sockets left from sleep/resume
    cat > "$runner" <<SHEOF
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$PATH"
CBIN="${cbin}"
\$CBIN stop --force 2>/dev/null || true
sleep 2
\$CBIN start --cpu ${COLIMA_CPU} --memory ${COLIMA_MEM} --disk ${COLIMA_DISK}
# Wait for Docker daemon then restart UI containers
for i in \$(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 1; done
for c in open-webui searxng portainer; do docker start "\$c" >/dev/null 2>&1 || true; done
SHEOF
    chmod +x "$runner"
    # Plist uses /bin/bash -c with inlined command so it works even if runner is regenerated
    cat > "$plist" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string>
    <string>-c</string>
    <string>export PATH=/opt/homebrew/bin:/usr/local/bin:\$PATH; ${cbin} stop --force 2&gt;/dev/null || true; sleep 2; ${cbin} start --cpu ${COLIMA_CPU} --memory ${COLIMA_MEM} --disk ${COLIMA_DISK}; for i in \$(seq 1 30); do docker info &gt;/dev/null 2&gt;&amp;1 &amp;&amp; break; sleep 1; done; for c in open-webui searxng portainer; do docker start \"\$c\" &gt;/dev/null 2&gt;&amp;1 || true; done</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$WORKDIR/logs/com.mlxstack.colima.log</string>
  <key>StandardErrorPath</key><string>$WORKDIR/logs/com.mlxstack.colima.err</string>
</dict></plist>
PLISTEOF
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist" 2>/dev/null || launchctl load "$plist" 2>/dev/null || true
    ok "Colima will start on login → Docker UIs (Open WebUI :3001, SearXNG :8888, Portainer :9000) auto-recover after reboot"
}

setup_openwebui() {
    log "Open WebUI (web chat)"
    docker_up || { warn "Docker not active; skipping"; return; }
    docker rm -f open-webui >/dev/null 2>&1 || true
    opt docker volume create open-webui
    # Published on $BIND_HOST (0.0.0.0 by default); reaches LiteLLM via host.docker.internal.
    docker run -d --name open-webui --restart unless-stopped \
        -p "$BIND_HOST:$PORT_OPENWEBUI:8080" \
        -e OPENAI_API_BASE_URL="http://host.docker.internal:$PORT_GATEWAY/v1" \
        -e OPENAI_API_KEY="not-needed" \
        -e WEBUI_AUTH="True" \
        --add-host=host.docker.internal:host-gateway \
        -v open-webui:/app/backend/data \
        ghcr.io/open-webui/open-webui:main \
        && ok "Open WebUI up on port $PORT_OPENWEBUI (see summary for URL)" \
        || warn "Open WebUI failed to start"
}

setup_searxng() {
    log "SearXNG (private search for RAG)"
    docker_up || { warn "Docker not active; skipping"; return; }
    local SX="$WORKDIR/searxng"; mkdir -p "$SX"
    if [ ! -f "$SX/settings.yml" ]; then
        local secret; secret="$(openssl rand -hex 24)"
        cat > "$SX/settings.yml" <<SXEOF
use_default_settings: true
server:
  secret_key: "$secret"
  bind_address: "0.0.0.0"
  limiter: false
search:
  formats: [html, json]
SXEOF
    fi
    docker rm -f searxng >/dev/null 2>&1 || true
    docker run -d --name searxng --restart unless-stopped \
        -p "$BIND_HOST:$PORT_SEARXNG:8080" \
        -v "$SX:/etc/searxng" \
        searxng/searxng:latest \
        && ok "SearXNG up on port $PORT_SEARXNG" \
        || warn "SearXNG failed to start"
}

setup_langfuse() {
    [ "$INSTALL_LANGFUSE" = "1" ] || { ok "Langfuse skipped (set INSTALL_LANGFUSE=1 to enable)"; return; }
    log "Langfuse (tracing)"
    docker_up || { warn "Docker not active; skipping"; return; }
    local LF="$WORKDIR/langfuse"
    [ -d "$LF/.git" ] || opt git clone --depth=1 https://github.com/langfuse/langfuse.git "$LF"
    ( cd "$LF" && opt dc up -d ) && ok "Langfuse starting on port $PORT_LANGFUSE" \
        || warn "Langfuse compose failed"
}

setup_portainer() {
    log "Portainer (Docker UI)"
    docker_up || { warn "Docker not active; skipping"; return; }

    # Colima's socket lives on the macOS host side, not inside the VM.
    # Bridge it to TCP 2375 via socat so Portainer (inside the VM) can reach it.
    local SOCK="$HOME/.colima/default/docker.sock"
    [ -S "$SOCK" ] || SOCK="/var/run/docker.sock"

    have socat || { warn "socat not found — brew install socat"; return; }

    # Persist the bridge via launchd
    local BRIDGE_PLIST="$HOME/Library/LaunchAgents/com.mlxstack.docker-bridge.plist"
    cat > "$BRIDGE_PLIST" << PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.mlxstack.docker-bridge</string>
  <key>ProgramArguments</key><array>
    <string>$(which socat)</string>
    <string>TCP-LISTEN:2375,fork,reuseaddr</string>
    <string>UNIX-CONNECT:${SOCK}</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$WORKDIR/logs/docker-bridge.log</string>
  <key>StandardErrorPath</key><string>$WORKDIR/logs/docker-bridge.log</string>
</dict></plist>
PLIST
    launchctl bootout "gui/$(id -u)/com.mlxstack.docker-bridge" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$BRIDGE_PLIST" >/dev/null 2>&1 || \
        launchctl load "$BRIDGE_PLIST" >/dev/null 2>&1 || true
    sleep 1

    docker rm -f portainer >/dev/null 2>&1 || true
    opt docker volume create portainer_data
    docker run -d --name portainer --restart unless-stopped \
        -p 9000:9000 -p 9443:9443 \
        -v portainer_data:/data \
        --add-host=host.docker.internal:host-gateway \
        portainer/portainer-ce:latest \
        --host tcp://host.docker.internal:2375 \
      && ok "Portainer → http://localhost:9000" || warn "Portainer failed to start"
}

setup_acestep() {
    log "ACE-Step 1.5 (AI music generation, Apple Silicon port)"
    local ACE_DIR="$HOME/ace-step"
    local PLIST="$HOME/Library/LaunchAgents/com.mlxstack.acestep.plist"
    local UVB; UVB=$(command -v uv || echo "/opt/homebrew/bin/uv")

    # 1 — clone
    if [ ! -d "$ACE_DIR/.git" ]; then
        log "Cloning ACE-Step Apple Silicon fork…"
        opt git clone --depth=1 https://github.com/clockworksquirrel/ace-step-apple-silicon.git "$ACE_DIR" \
            || { warn "ACE-Step clone failed — music studio unavailable"; return; }
    else
        ok "~/ace-step already present — skipping clone"
    fi

    # 2 — install deps (uv handles Python 3.11 automatically)
    log "Installing ACE-Step dependencies (uv sync, Python 3.11)…"
    ( cd "$ACE_DIR" && opt "$UVB" sync --no-dev ) || { warn "uv sync failed — music studio unavailable"; return; }

    # 3 — launchd service (RunAtLoad=false: user starts on demand via Music Studio UI)
    cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.mlxstack.acestep</string>
  <key>ProgramArguments</key><array>
    <string>$UVB</string>
    <string>run</string>
    <string>acestep</string>
    <string>--server-name</string><string>0.0.0.0</string>
    <string>--port</string><string>7860</string>
    <string>--enable-api</string>
  </array>
  <key>WorkingDirectory</key><string>$ACE_DIR</string>
  <key>RunAtLoad</key><false/>
  <key>KeepAlive</key><false/>
  <key>StandardOutPath</key><string>$WORKDIR/logs/com.mlxstack.acestep.log</string>
  <key>StandardErrorPath</key><string>$WORKDIR/logs/com.mlxstack.acestep.err</string>
</dict></plist>
PLISTEOF
    launchctl bootout "gui/$(id -u)/com.mlxstack.acestep" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || \
        launchctl load "$PLIST" 2>/dev/null || true
    ok "ACE-Step installed → start via Music Studio UI or: launchctl start com.mlxstack.acestep"
    ok "First launch downloads ~5 GB models. Gradio UI: http://localhost:7860 · AI DJ: http://localhost:7861"
}

setup_docker_services() {
    setup_colima
    docker_up || { warn "Docker did not start; UIs skipped"; return; }
    setup_openwebui
    setup_searxng
    setup_langfuse
    setup_portainer
}

# =============================================================================
#  FIRST-RUN WIZARD  (GUI installer — stdlib-only web wizard, runs pre-venv)
# =============================================================================
write_wizard() {
    log "First-run wizard"
    mkdir -p "$WORKDIR"
    cat > "$WORKDIR/wizard.py" <<'WIZEOF'
#!/usr/bin/env python3
"""First-run setup wizard for the MLX AI Workstation — a self-contained, stdlib-only
web GUI (no venv/Flask needed, so it runs before anything is installed). It checks
prerequisites, collects config, writes .env, then drives the TESTED installer
(mlx-setup.sh --bootstrap) with live progress. Thin orchestration over the engine."""
import http.server, socketserver, json, os, subprocess, threading, webbrowser, shutil, platform
from pathlib import Path

WORKDIR = Path(os.environ.get("MLX_WORKDIR", str(Path.home() / ".mlx-ai-workstation")))
ENV_FILE = WORKDIR / ".env"
SETUP = os.environ.get("MLX_SETUP_PATH", "")
PORT = int(os.environ.get("MLX_WIZARD_PORT", "8899"))

_INSTALL = {"running": False, "done": False, "ok": False, "log": []}
_LOCK = threading.Lock()

def _sh(cmd):
    try: return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception: return ""

def sys_check():
    chip = _sh("sysctl -n machdep.cpu.brand_string") or platform.processor() or "unknown"
    machine = platform.machine().lower()
    apple = ("arm" in machine) or ("apple" in chip.lower())
    mem = _sh("sysctl -n hw.memsize"); ram = round(int(mem) / 1e9) if mem.isdigit() else 0
    try: free = round(shutil.disk_usage(str(Path.home())).free / 1e9)
    except Exception: free = 0
    macos = _sh("sw_vers -productVersion")
    brew = bool(shutil.which("brew"))
    checks = [
        {"label": "macOS", "value": macos or "?", "ok": bool(macos)},
        {"label": "Apple Silicon", "value": chip, "ok": apple},
        {"label": "Memory", "value": f"{ram} GB", "ok": ram >= 16},
        {"label": "Free disk", "value": f"{free} GB", "ok": free >= 30},
        {"label": "Homebrew", "value": "installed" if brew else "will be installed", "ok": True},
    ]
    return {"checks": checks, "ok": apple and ram >= 16 and free >= 30, "setup_ok": bool(SETUP)}

def _read_env():
    env = {}
    if ENV_FILE.exists():
        for ln in ENV_FILE.read_text().splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1); env[k.strip()] = v.strip()
    return env

def write_env(cfg):
    WORKDIR.mkdir(parents=True, exist_ok=True)
    env = _read_env()
    for k in ("HF_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", "DASHBOARD_PASSWORD"):
        v = (cfg.get(k) or "").strip()
        if v: env[k] = v
    if SETUP: env["MLX_SETUP_PATH"] = SETUP
    ENV_FILE.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n")
    try: os.chmod(ENV_FILE, 0o600)
    except Exception: pass

def _log(line):
    with _LOCK: _INSTALL["log"].append(str(line)[:500])

def run_install(pull_vision, pull_heavy):
    with _LOCK: _INSTALL.update({"running": True, "done": False, "ok": False, "log": []})
    ok = True
    try:
        if not SETUP or not os.path.exists(SETUP):
            _log("ERROR: installer path unknown — set MLX_SETUP_PATH"); ok = False
        else:
            seq = [[SETUP, "--bootstrap"]]
            if pull_vision: seq.append([SETUP, "--pull-vision"])
            if pull_heavy: seq.append([SETUP, "--pull-heavy"])
            env = dict(os.environ, MLX_NONINTERACTIVE="1")
            for cmd in seq:
                _log(f"$ bash {' '.join(cmd)}")
                p = subprocess.Popen(["bash"] + cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, env=env)
                for line in p.stdout:
                    _log(line.rstrip())
                p.wait()
                if p.returncode != 0:
                    _log(f"[step exited {p.returncode}]"); ok = False; break
    except Exception as e:
        _log(f"error: {e}"); ok = False
    finally:
        with _LOCK: _INSTALL.update({"running": False, "done": True, "ok": ok})

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        try: self.wfile.write(b)
        except Exception: pass
    def do_GET(self):
        if self.path == "/":
            self._send(200, WIZARD_HTML, "text/html")
        elif self.path == "/api/check":
            self._send(200, json.dumps(sys_check()))
        elif self.path == "/api/log":
            with _LOCK: d = {"running": _INSTALL["running"], "done": _INSTALL["done"],
                             "ok": _INSTALL["ok"], "log": list(_INSTALL["log"])}
            self._send(200, json.dumps(d))
        else:
            self._send(404, "{}")
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n).decode() if n else "{}"
        try: d = json.loads(raw or "{}")
        except Exception: d = {}
        if self.path == "/api/config":
            has_token = bool((d.get("HF_TOKEN") or "").strip()) or ("HF_TOKEN" in _read_env())
            if not has_token:
                self._send(400, json.dumps({"error": "A Hugging Face token is required."})); return
            write_env(d); self._send(200, json.dumps({"ok": True}))
        elif self.path == "/api/install":
            with _LOCK:
                if _INSTALL["running"]:
                    self._send(409, json.dumps({"error": "install already running"})); return
            threading.Thread(target=run_install,
                             args=(bool(d.get("pull_vision")), bool(d.get("pull_heavy"))),
                             daemon=True).start()
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, "{}")

WIZARD_HTML = r"""<!doctype html><html><head><meta charset=utf-8><title>MLX AI Workstation · Setup</title>
<meta name=viewport content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{font:15px system-ui;background:#0b1020;color:#e6edf3;margin:0;min-height:100vh}
.wrap{max-width:720px;margin:0 auto;padding:32px 20px}
h1{font-size:24px;margin:0 0 4px}.sub{color:#8b98b8;margin-bottom:22px}
.steps{display:flex;gap:8px;margin-bottom:24px}
.steps div{flex:1;height:4px;border-radius:2px;background:#223052}.steps div.on{background:#3b82f6}
.card{background:#141b2e;border:1px solid #223052;border-radius:14px;padding:22px;margin-bottom:16px}
h2{font-size:17px;margin:0 0 14px}label{display:block;font-size:13px;margin:14px 0 5px;color:#b6c2da}
input{width:100%;padding:10px;border-radius:9px;border:1px solid #2a3550;background:#0b1020;color:#e6edf3;font:14px system-ui}
.hint{color:#8b98b8;font-size:12px;margin-top:4px}.hint a{color:#60a5fa}
button{border:0;border-radius:10px;padding:12px 20px;font-weight:600;cursor:pointer;background:#3b82f6;color:#fff;font-size:15px}
button.ghost{background:#334155}button:disabled{opacity:.5;cursor:default}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:22px}
.chk{display:flex;justify-content:space-between;padding:9px 0;border-bottom:1px solid #1c2740}
.chk:last-child{border:0}.ok{color:#22c55e}.bad{color:#f87171}
.opt{display:flex;gap:10px;align-items:flex-start;padding:12px;border:1px solid #2a3550;border-radius:10px;margin-top:10px;cursor:pointer}
.opt input{width:auto;margin-top:3px}.opt b{display:block}.opt span{color:#8b98b8;font-size:13px}
#log{font-family:ui-monospace,monospace;font-size:12px;background:#05070f;border:1px solid #223052;border-radius:10px;padding:12px;height:320px;overflow:auto;white-space:pre-wrap}
.done{text-align:center;padding:20px}.big{font-size:40px}
.warnbox{background:#3b1d1d;border:1px solid #7f1d1d;color:#fecaca;border-radius:10px;padding:10px 12px;font-size:13px;margin-top:10px;display:none}
</style></head><body><div class=wrap>
<h1>🚀 MLX AI Workstation</h1><div class=sub>Local, private AI on your Mac — set up in a few steps.</div>
<div class=steps><div id=s0 class=on></div><div id=s1></div><div id=s2></div><div id=s3></div></div>

<div class=card id=step0>
  <h2>Welcome</h2>
  <p>This installs a complete local AI platform — chat, agents, vision, and image generation — that runs entirely on this Mac. No cloud, no API costs, your data stays here.</p>
  <p class=hint>You'll need a free Hugging Face token (to download models). Telegram and a dashboard password are optional.</p>
  <div class=row><span></span><button onclick="go(1)">Get started →</button></div>
</div>

<div class=card id=step1 style=display:none>
  <h2>System check</h2>
  <div id=checks>checking…</div>
  <div class=warnbox id=syswarn>This Mac may not meet the recommended specs (Apple Silicon, 16GB+ RAM, 30GB+ free). You can continue, but large models may not run well.</div>
  <div class=row><button class=ghost onclick="go(0)">← Back</button><button id=c1 onclick="go(2)">Continue →</button></div>
</div>

<div class=card id=step2 style=display:none>
  <h2>Configure</h2>
  <label>Hugging Face token <span style="color:#f87171">*required</span></label>
  <input id=hf placeholder="hf_…" autocomplete=off>
  <div class=hint>Free, ~1 min: <a href="https://huggingface.co/settings/tokens" target=_blank>huggingface.co/settings/tokens</a> → create a READ token.</div>
  <label>Telegram bot token <span class=hint>(optional — control it from your phone)</span></label>
  <input id=tgtoken placeholder="from @BotFather" autocomplete=off>
  <label>Telegram user ID <span class=hint>(optional)</span></label>
  <input id=tgid placeholder="numeric id from @userinfobot" autocomplete=off>
  <label>Dashboard password <span class=hint>(optional — only if you'll open the dashboard from other devices)</span></label>
  <input id=pw type=password placeholder="leave blank for localhost-only" autocomplete=new-password>
  <label style="margin-top:18px">Models to download</label>
  <label class=opt><input type=radio name=preset value=core checked><span><b>Core</b><span>Orchestrator, coder, reasoner, embeddings — the essentials (~90GB).</span></span></label>
  <label class=opt><input type=radio name=preset value=vision><span><b>Core + Vision</b><span>Adds the vision model for image understanding (~6GB more).</span></span></label>
  <label class=opt><input type=radio name=preset value=all><span><b>Everything</b><span>Also the heavy 70B/80B specialists (~80GB more, slow first load).</span></span></label>
  <div class=warnbox id=cfgwarn></div>
  <div class=row><button class=ghost onclick="go(1)">← Back</button><button onclick="startInstall()">Install →</button></div>
</div>

<div class=card id=step3 style=display:none>
  <h2 id=insttitle>Installing…</h2>
  <p class=hint id=instnote>Downloading models can take a while on the first run — leave this open.</p>
  <div id=log></div>
  <div id=finish style=display:none>
    <div class=done><div class=big>✅</div><p><b>Your workstation is ready.</b></p>
      <button onclick="location.href='http://localhost:8800'">Open the dashboard →</button></div>
  </div>
</div>

<script>
function go(n){for(let i=0;i<4;i++){document.getElementById('step'+i).style.display=i==n?'block':'none';
  document.getElementById('s'+i).className=i<=n?'on':'';}
  if(n==1)check();window.scrollTo(0,0);}
async function check(){
  const d=await(await fetch('/api/check')).json();
  document.getElementById('checks').innerHTML=d.checks.map(c=>
    `<div class=chk><span>${c.label}</span><span class="${c.ok?'ok':'bad'}">${c.ok?'✓ ':'✕ '}${c.value}</span></div>`).join('');
  document.getElementById('syswarn').style.display=d.ok?'none':'block';
  if(!d.setup_ok){document.getElementById('syswarn').style.display='block';
    document.getElementById('syswarn').textContent='Installer path not found — launch this wizard via ./mlx-setup.sh --wizard.';}
}
async function startInstall(){
  const cfg={HF_TOKEN:hf.value.trim(),TELEGRAM_BOT_TOKEN:tgtoken.value.trim(),
    TELEGRAM_USER_ID:tgid.value.trim(),DASHBOARD_PASSWORD:pw.value};
  const w=document.getElementById('cfgwarn');
  const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)});
  if(!r.ok){const e=await r.json();w.style.display='block';w.textContent=e.error||'config error';return;}
  const preset=[...document.querySelectorAll('input[name=preset]')].find(x=>x.checked).value;
  await fetch('/api/install',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({pull_vision:preset!=='core',pull_heavy:preset==='all'})});
  go(3);poll();
}
async function poll(){
  const t=setInterval(async()=>{
    const d=await(await fetch('/api/log')).json();
    const el=document.getElementById('log');el.textContent=d.log.join('\n');el.scrollTop=el.scrollHeight;
    if(d.done){clearInterval(t);
      document.getElementById('insttitle').textContent=d.ok?'Done':'Install finished with errors';
      document.getElementById('instnote').textContent=d.ok?'':'Some steps failed — check the log above.';
      if(d.ok)document.getElementById('finish').style.display='block';}
  },1200);
}
</script></div></body></html>"""

def main():
    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    url = f"http://localhost:{PORT}"
    print(f"\n  Setup wizard running → open {url} in your browser\n")
    try: webbrowser.open(url)
    except Exception: pass
    try: srv.serve_forever()
    except KeyboardInterrupt: print("\nwizard stopped.")

if __name__ == "__main__":
    main()
WIZEOF
    ok "wrote wizard.py"
}

# Launch the browser-based setup wizard. Uses system python3 (stdlib only), so it
# works before Homebrew/venv exist. It writes .env from the GUI, then drives this
# same installer's --bootstrap non-interactively with live progress.
cmd_wizard() {
    if ! command -v python3 >/dev/null 2>&1; then
        err "python3 not found. Install Apple's Command Line Tools first:"
        printf "    xcode-select --install\n"
        printf "  then re-run:  ./mlx-setup.sh --wizard\n"
        exit 1
    fi
    mkdir -p "$WORKDIR"; ensure_env_file
    set_env MLX_SETUP_PATH "$SCRIPT_PATH"
    write_wizard
    export MLX_SETUP_PATH="$SCRIPT_PATH" MLX_WORKDIR="$WORKDIR" MLX_WIZARD_PORT="${MLX_WIZARD_PORT:-8899}"
    log "Opening the setup wizard in your browser (Ctrl-C here to stop it)…"
    exec python3 "$WORKDIR/wizard.py"
}

# =============================================================================
#  PHASE 8 — CONTROL DASHBOARD  (instrument-panel UI; also live documentation)
# =============================================================================
write_dashboard() {
    log "Control dashboard"
    local DD="$WORKDIR/dashboard"; mkdir -p "$DD"
    if [ -f "$SCRIPT_DIR/dashboard/app.py" ]; then
        cp "$SCRIPT_DIR/dashboard/app.py" "$DD/app.py"
        ok "dashboard copied from repo"
        return 0
    fi
    cat > "$DD/app.py" <<'PYEOF'
#!/usr/bin/env python3
"""MLX AI Workstation — control dashboard: live status, persona management, docs."""
import os, socket, datetime, secrets, hmac, re, sys, json, importlib.util, uuid as _uuid
import threading as _th, time as _time
import queue as _queue
from collections import deque
import requests, psutil
from functools import wraps
from pathlib import Path
from flask import Flask, jsonify, Response, request, session, redirect

P_MLX="8000"; P_GATEWAY="4000"; P_DASH="8800"
P_OWUI="3001"; P_SEARX="8888"; P_LF="3000"; P_PORTAINER="9000"

WORKDIR = Path(os.environ.get("MLX_WORKDIR", str(Path.home() / ".mlx-ai-workstation")))
ENV_FILE = WORKDIR / ".env"
AGENT_PATH = WORKDIR / "agent" / "mlx-agent.py"

def load_env():
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); env[k.strip()] = v.strip()
    return env
ENV = load_env()

# Reuse the TESTED agent data layer (personas + tool registry) — the UI never
# reimplements persona logic, it calls load_personas/save_personas/ALL_SCHEMAS.
try:
    _spec = importlib.util.spec_from_file_location("mlx_agent", str(AGENT_PATH))
    agent = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(agent)
except Exception as e:
    agent = None; print("dashboard: agent module not loaded yet:", e)

app = Flask(__name__)
app.secret_key = ENV.get("DASHBOARD_SECRET") or secrets.token_hex(16)

# Auth is enabled only when the dashboard is exposed beyond localhost (user's choice).
DASH_HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
_LOOPBACK = DASH_HOST in ("127.0.0.1", "localhost", "::1", "")
DASH_PASSWORD = ENV.get("DASHBOARD_PASSWORD", "")
if not _LOOPBACK and not DASH_PASSWORD:
    DASH_PASSWORD = secrets.token_urlsafe(10)
    print(f"dashboard: exposed on {DASH_HOST} with no DASHBOARD_PASSWORD set — "
          f"generated a temporary one: {DASH_PASSWORD}  (set a permanent one via ./mlx-setup.sh --configure)")
AUTH_ON = False

def require_auth(f):
    @wraps(f)
    def w(*a, **k):
        if AUTH_ON and not session.get("ok"):
            if request.path.startswith("/api/"): return jsonify({"error": "auth required"}), 401
            return redirect("/login")
        return f(*a, **k)
    return w

SERVICES = [
    ("Inference (MLX)",          f"http://127.0.0.1:{P_MLX}/v1/models",           P_MLX,     "Local models on Metal"),
    ("Gateway (LiteLLM)",        f"http://127.0.0.1:{P_GATEWAY}/health/liveliness", P_GATEWAY, "OpenAI-compatible router"),
    ("Web chat (Open WebUI)",    f"http://127.0.0.1:{P_OWUI}/",                   P_OWUI,    "Pick a model & chat"),
    ("Private search (SearXNG)", f"http://127.0.0.1:{P_SEARX}/",                  P_SEARX,   "Web results for RAG"),
    ("Tracing (Langfuse)",       f"http://127.0.0.1:{P_LF}/api/public/health",    P_LF,      "Optional observability"),
    ("Docker (Portainer)",       f"http://127.0.0.1:{P_PORTAINER}/api/status",    P_PORTAINER, "Docker image & container manager"),
    ("Music Studio (ACE-Step)",  "http://127.0.0.1:7860/",                        "7860",    "Text-to-music generation"),
    ("Dashboard",                f"http://127.0.0.1:{P_DASH}/",                   P_DASH,    "This page"),
]

# launchctl label or docker container name for each service restart
_SVC_RESTART = {
    "Inference (MLX)":          {"kind": "launchd",  "id": "com.mlxstack.inference"},
    "Gateway (LiteLLM)":        {"kind": "launchd",  "id": "com.mlxstack.gateway"},
    "Web chat (Open WebUI)":    {"kind": "docker",   "id": "open-webui"},
    "Private search (SearXNG)": {"kind": "docker",   "id": "searxng"},
    "Tracing (Langfuse)":       {"kind": "launchd",  "id": "com.mlxstack.langfuse"},
    "Docker (Portainer)":       {"kind": "docker",   "id": "portainer"},
    "Music Studio (ACE-Step)":  {"kind": "launchd",  "id": "com.mlxstack.acestep"},
    "Dashboard":                {"kind": "launchd",  "id": "com.mlxstack.dashboard"},
}

# Role → served model, for the demo model table.
ROLES = [
    ("Orchestrator", "qwen36-35b",   "Reads the task, routes work to the right sub-model."),
    ("Coder",        "qwen38-27b",   "Writes & edits code (dense 27B, 4-bit — coexists with 35B)."),
    ("Reasoner / QA","qwen38-27b",   "Plans, reviews, designs tests (thinking mode)."),
    ("Vision / OCR", "qwen38-27b",  "Reads images, PDFs, charts, screenshots (multimodal 27B)."),
    ("Embeddings",   "qwen3-embed",  "Turns documents into vectors for RAG."),
]

def probe(url):
    try: return requests.get(url, timeout=3).status_code < 500
    except Exception: return False

def loaded_models():
    try:
        r = requests.get(f"http://127.0.0.1:{P_MLX}/v1/models", timeout=3)
        return {m.get("id","") for m in r.json().get("data", [])}
    except Exception:
        return set()

def hardware():
    vm = psutil.virtual_memory()
    try: disk = psutil.disk_usage(os.path.expanduser("~"))
    except Exception: disk = None
    bat = {}
    try:
        b = psutil.sensors_battery()
        if b:
            secs = b.secsleft
            hrs = f"{int(secs//3600)}h{int((secs%3600)//60)}m" if secs and secs > 0 else ("charging" if b.power_plugged else "—")
            bat = {"pct": round(b.percent), "charging": b.power_plugged, "time_str": hrs}
    except Exception: pass
    return {
        "cpu": round(psutil.cpu_percent(interval=None)),
        "ram_pct": round(vm.percent), "ram_txt": f"{vm.used/1e9:.0f} / {vm.total/1e9:.0f} GB",
        "disk_pct": round(disk.percent) if disk else 0,
        "disk_txt": f"{disk.used/1e9:.0f} / {disk.total/1e9:.0f} GB" if disk else "?",
        "battery": bat,
    }

# ── rolling 5-minute metric history (Task-Manager-style graphs) ─────────────
_METRICS = deque(maxlen=100)
_SAMPLER_STARTED = False
_IO_BASE = {}

def _sample_loop():
    global _IO_BASE
    # seed baseline for rate calculation
    try:
        di = psutil.disk_io_counters(); ni = psutil.net_io_counters()
        _IO_BASE = {"ts": _time.time(), "dr": di.read_bytes, "dw": di.write_bytes,
                    "nr": ni.bytes_recv, "ns": ni.bytes_sent}
    except Exception:
        _IO_BASE = {"ts": _time.time(), "dr": 0, "dw": 0, "nr": 0, "ns": 0}
    while True:
        try:
            vm = psutil.virtual_memory()
            cpu = round(psutil.cpu_percent(interval=None))
            now = _time.time()
            dt = max(now - _IO_BASE.get("ts", now - 3), 0.001)
            disk_r = disk_w = net_r = net_s = 0.0
            try:
                di = psutil.disk_io_counters(); ni = psutil.net_io_counters()
                disk_r = max(0, (di.read_bytes - _IO_BASE["dr"]) / dt / 1e6)
                disk_w = max(0, (di.write_bytes - _IO_BASE["dw"]) / dt / 1e6)
                net_r = max(0, (ni.bytes_recv - _IO_BASE["nr"]) / dt / 1e6)
                net_s = max(0, (ni.bytes_sent - _IO_BASE["ns"]) / dt / 1e6)
                _IO_BASE.update({"ts": now, "dr": di.read_bytes, "dw": di.write_bytes,
                                 "nr": ni.bytes_recv, "ns": ni.bytes_sent})
            except Exception:
                _IO_BASE["ts"] = now
            bat_pct = -1
            try:
                b = psutil.sensors_battery()
                if b: bat_pct = round(b.percent)
            except Exception: pass
            _METRICS.append({"t": int(now), "cpu": cpu,
                             "ram": round(vm.percent), "ram_gb": round(vm.used / 1e9, 1),
                             "dr": round(disk_r, 2), "dw": round(disk_w, 2),
                             "nr": round(net_r, 2), "ns": round(net_s, 2),
                             "bat": bat_pct})
        except Exception: pass
        _time.sleep(3)

def _start_sampler():
    global _SAMPLER_STARTED
    if not _SAMPLER_STARTED:
        _SAMPLER_STARTED = True
        _th.Thread(target=_sample_loop, daemon=True).start()
_start_sampler()

@app.route("/api/metrics")
@require_auth
def api_metrics():
    data = list(_METRICS)
    vm = psutil.virtual_memory()
    bat = {"pct": -1, "charging": False, "time_str": "—"}
    try:
        b = psutil.sensors_battery()
        if b:
            secs = b.secsleft
            hrs = f"{int(secs//3600)}h{int((secs%3600)//60)}m" if secs and secs > 0 else ("charging" if b.power_plugged else "—")
            bat = {"pct": round(b.percent), "charging": b.power_plugged, "time_str": hrs}
    except Exception: pass
    def _col(key): return [d.get(key, 0) for d in data]
    try:
        _disk = psutil.disk_usage(os.path.expanduser("~"))
        disk_pct = round(_disk.percent)
        disk_used_gb = round(_disk.used / 1e9)
        disk_total_gb = round(_disk.total / 1e9)
    except Exception:
        disk_pct, disk_used_gb, disk_total_gb = 0, 0, 0
    return jsonify({
        "cpu": _col("cpu"), "ram": _col("ram"), "ram_gb": _col("ram_gb"),
        "disk_r": _col("dr"), "disk_w": _col("dw"),
        "net_r": _col("nr"), "net_s": _col("ns"),
        "bat": _col("bat"),
        "ram_total_gb": round(vm.total / 1e9),
        "disk_pct": disk_pct, "disk_used_gb": disk_used_gb, "disk_total_gb": disk_total_gb,
        "battery": bat, "window_sec": 300,
    })

ACTIVITY_DIR = WORKDIR / "activity"
SSE_EVENTS_FILE = WORKDIR / "activity" / "events.jsonl"

@app.route("/api/clear-cache", methods=["POST"])
@require_auth
def api_clear_cache():
    _METRICS.clear()
    try:
        if SSE_EVENTS_FILE.exists():
            SSE_EVENTS_FILE.write_text("")
    except Exception:
        pass
    return jsonify({"ok": True})

@app.route("/api/events/stream")
@require_auth
def events_stream():
    ef = SSE_EVENTS_FILE
    def gen():
        pos = ef.stat().st_size if ef.exists() else 0
        while True:
            if ef.exists():
                try:
                    size = ef.stat().st_size
                    if size < pos: pos = 0  # rotated
                    if size > pos:
                        with open(ef) as f:
                            f.seek(pos)
                            for line in f:
                                line = line.strip()
                                if line:
                                    yield f"data: {line}\n\n"
                            pos = f.tell()
                except Exception:
                    pass
            yield f"data: {{\"type\":\"heartbeat\",\"ts\":{int(_time.time())}}}\n\n"
            _time.sleep(2)
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})

@app.route("/api/activity")
@require_auth
def api_activity():
    out, now = [], _time.time()
    if ACTIVITY_DIR.exists():
        import json as _json
        for f in ACTIVITY_DIR.glob("*.json"):
            try:
                r = _json.loads(f.read_text())
            except Exception:
                continue
            age = now - r.get("last", 0)
            if age > 45:                      # no heartbeat in 45s → process likely gone; sweep it
                try: f.unlink()
                except Exception: pass
                continue
            out.append({"task": r.get("task", ""), "model": r.get("model", ""),
                        "persona": r.get("persona", ""), "current": r.get("current", ""),
                        "elapsed": int(now - r.get("started", now))})
    out.sort(key=lambda x: -x["elapsed"])
    return jsonify({"active": out})

@app.route("/api/status")
@require_auth
def api_status():
    served = loaded_models()
    svcs = [{"name": n, "port": int(p), "purpose": desc, "ok": probe(h),
             "restart_key": n}
            for (n, h, p, desc) in SERVICES]
    models = [{"role": r, "id": mid, "desc": d, "ready": (mid in served)} for (r, mid, d) in ROLES]
    return jsonify({"services": svcs, "models": models, "hardware": hardware(),
                    "updated": datetime.datetime.now().strftime("%H:%M:%S")})

@app.route("/api/service-restart", methods=["POST"])
@require_auth
def api_service_restart():
    import subprocess as _sp
    key = (request.get_json(force=True, silent=True) or {}).get("key", "")
    cfg = _SVC_RESTART.get(key)
    if not cfg:
        return jsonify({"error": f"unknown service: {key}"}), 400
    try:
        if cfg["kind"] == "launchd":
            label = cfg["id"]
            _sp.run(["launchctl", "stop", label], timeout=10)
            _time.sleep(1)
            r = _sp.run(["launchctl", "start", label], timeout=10, capture_output=True, text=True)
            if r.returncode != 0:
                return jsonify({"error": r.stderr or "launchctl start failed"}), 500
        elif cfg["kind"] == "docker":
            sock = str(Path.home() / ".colima" / "default" / "docker.sock")
            r = _sp.run(["docker", "-H", f"unix://{sock}", "restart", cfg["id"]],
                        timeout=30, capture_output=True, text=True)
            if r.returncode != 0:
                return jsonify({"error": r.stderr or "docker restart failed"}), 500
        return jsonify({"ok": True, "service": key})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/vision-models")
@require_auth
def api_vision_models():
    """Return curated list of available vision models for the dropdown."""
    return jsonify({"models": [
        {"id": "mlx-community/Qwen3-VL-8B-Instruct-4bit",  "label": "Qwen3-VL-8B — SOTA small VLM (~5.4 GB, fast)"},
        {"id": "mlx-community/gemma-4-12B-it-4bit",        "label": "Gemma-4-12B — Google Vision (~6.7 GB)"},
        {"id": "mlx-community/gemma-4-31B-4bit",            "label": "Gemma-4-31B — Google Vision, best (~28.8 GB)"},
    ]})

# ── shared site nav — injected into every sub-page template ──────────────────
NAV_CSS = (
    '<style>'
    ':root{--bg:#020817;--bdr:rgba(14,165,233,.13);--blue:#0ea5e9;'
    '--text:#e2e8f0;--muted:#94a3b8;--mono:\'JetBrains Mono\',ui-monospace,monospace;'
    '--sans:\'Space Grotesk\',system-ui,sans-serif;}'
    '.snav-hdr{display:flex;align-items:center;gap:0;padding:0 20px;height:56px;'
    'border-bottom:1px solid rgba(14,165,233,.13);background:rgba(2,8,23,.95);'
    'backdrop-filter:blur(14px);position:sticky;top:0;z-index:200;flex-shrink:0;'
    'font-family:\'Space Grotesk\',system-ui,sans-serif;}'
    '.snav-logo{display:flex;align-items:center;gap:10px;margin-right:28px;text-decoration:none}'
    '.snav-dot{width:9px;height:9px;border-radius:50%;background:#0ea5e9;'
    'box-shadow:0 0 10px #0ea5e9;animation:sndot 2s infinite}'
    '@keyframes sndot{0%,100%{opacity:1}50%{opacity:.4}}'
    '.snav-name{font-family:\'JetBrains Mono\',monospace;font-weight:600;font-size:14px;'
    'letter-spacing:.08em;color:#e2e8f0}'
    '.snav-links{display:flex;gap:2px;flex:1}'
    '.snav-link{font-size:13px;font-weight:500;padding:6px 12px;border-radius:6px;'
    'color:#94a3b8;transition:.15s;text-decoration:none}'
    '.snav-link:hover{color:#e2e8f0;background:rgba(14,165,233,.1)}'
    '.snav-link.active{color:#0ea5e9;background:rgba(14,165,233,.1)}'
    '.snav-burger{display:none;background:none;border:1px solid rgba(14,165,233,.2);'
    'border-radius:6px;color:#94a3b8;cursor:pointer;font-size:17px;padding:3px 10px;'
    'line-height:1;margin-left:auto}'
    '.snav-burger:hover{color:#e2e8f0;border-color:#0ea5e9}'
    '.snav-backdrop{display:none;position:fixed;inset:0;z-index:150;background:rgba(0,0,0,.5);'
    'backdrop-filter:blur(2px)}'
    '.snav-backdrop.open{display:block}'
    '@media(max-width:680px){'
    '.snav-burger{display:flex!important;align-items:center;justify-content:center}'
    '.snav-hdr{height:52px!important;padding:0 14px;flex-wrap:nowrap}'
    '.snav-links{display:none!important;position:fixed;top:52px;left:0;right:0;'
    'flex-direction:column;background:rgba(2,8,23,.97);'
    'border-bottom:1px solid rgba(14,165,233,.15);'
    'padding:8px;gap:2px;z-index:9999;box-shadow:0 8px 32px rgba(0,0,0,.6)}'
    '.snav-links.open{display:flex!important}'
    '.snav-link{padding:11px 14px;font-size:14px;width:100%;display:block;border-radius:8px}'
    '}'
    '</style>'
)


def _build_nav(active: str = "") -> str:
    """Return header HTML block for sub-pages (CSS is injected via NAV_CSS in <head>)."""
    links = [("/","Dashboard"),("/chat","Chat"),("/vision","Vision"),
             ("/imagine","Create"),("/video","Video"),("/audio","Audio"),
             ("/personas","Personas"),("/models","Models")]
    items = "".join(
        f'<a href="{h}" class="snav-link{" active" if active==lbl.lower() or (not active and h=="/") else ""}">{lbl}</a>'
        for h, lbl in links)
    return (
        '<div class="snav-backdrop" id="snavBd" onclick="closeSnav()"></div>'
        '<header class="snav-hdr">'
        '<a class="snav-logo" href="/"><div class="snav-dot"></div>'
        '<span class="snav-name">LAW</span></a>'
        f'<nav class="snav-links" id="snav">{items}</nav>'
        '<button class="snav-burger" id="snavBurger" onclick="toggleSnav()">&#9776;</button>'
        '</header>'
        '<script>'
        'function toggleSnav(){var n=document.getElementById("snav"),b=document.getElementById("snavBd");'
        'var open=n.classList.toggle("open");b.classList.toggle("open",open);}'
        'function closeSnav(){document.getElementById("snav").classList.remove("open");'
        'document.getElementById("snavBd").classList.remove("open");}'
        'document.querySelectorAll("#snav .snav-link").forEach(function(a){'
        'a.addEventListener("click",closeSnav);});'
        '</script>'
    )

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LAW — Local AI Workstation</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.85);--bdr:rgba(14,165,233,.13);--bdrbrt:rgba(14,165,233,.35);
--blue:#0ea5e9;--purple:#7c3aed;--green:#10b981;--amber:#f59e0b;--red:#ef4444;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',ui-monospace,monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);font-size:14px;min-height:100vh;
  background-image:radial-gradient(ellipse 80% 50% at 50% -20%,rgba(14,165,233,.07),transparent),
    radial-gradient(ellipse 40% 30% at 90% 0%,rgba(124,58,237,.06),transparent);}
a{color:var(--blue);text-decoration:none}a:hover{color:#38bdf8}
.site-header{display:flex;align-items:center;gap:0;padding:0 20px;height:56px;
  border-bottom:1px solid var(--bdr);background:rgba(2,8,23,.8);backdrop-filter:blur(12px);
  position:sticky;top:0;z-index:100;}
.logo{display:flex;align-items:center;gap:10px;margin-right:32px}
.logo-dot{width:10px;height:10px;border-radius:50%;background:var(--blue);
  box-shadow:0 0 10px var(--blue),0 0 20px rgba(14,165,233,.4);animation:pulse 2s infinite}
.logo-name{font-family:var(--mono);font-weight:600;font-size:15px;letter-spacing:.08em;color:var(--text)}
.logo-sub{font-family:var(--mono);font-size:10px;color:var(--muted);letter-spacing:.12em;margin-left:4px}
.nav{display:flex;gap:2px;flex:1}
.nav a{font-size:13px;font-weight:500;padding:6px 12px;border-radius:6px;color:var(--muted);transition:.15s}
.nav a:hover,.nav a.active{color:var(--text);background:rgba(14,165,233,.1)}
.nav a.active{color:var(--blue)}
.header-r{display:flex;align-items:center;gap:16px;margin-left:auto}
.status-pill{font-family:var(--mono);font-size:11px;padding:4px 10px;border-radius:20px;
  border:1px solid var(--green);color:var(--green);display:flex;align-items:center;gap:5px}
.status-pill .dot2{width:6px;height:6px;border-radius:50%;background:var(--green);animation:pulse 1.5s infinite}
.hclock{font-family:var(--mono);font-size:11px;color:var(--muted)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
@keyframes fadeInUp{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
@keyframes shimmer{0%{background-position:-200% 0}100%{background-position:200% 0}}
@keyframes borderGlow{0%,100%{border-color:rgba(14,165,233,.13)}50%{border-color:rgba(14,165,233,.4)}}
.main-grid{display:grid;grid-template-columns:260px 1fr 280px;gap:16px;padding:16px 20px;max-width:1400px;margin:0 auto}
@media(max-width:900px){.main-grid{grid-template-columns:1fr;}
  #pnl-sys{order:3}#pnl-neural{order:2}#pnl-cmd{order:1}}
.panel{background:var(--card);border:1px solid var(--bdr);border-radius:14px;backdrop-filter:blur(12px);
  padding:16px;display:flex;flex-direction:column;gap:12px;overflow:hidden;}
@media(max-width:900px){.panel{overflow:visible;}}
.panel:hover{border-color:var(--bdrbrt);transition:border-color .3s}
.ph{display:flex;align-items:center;gap:8px;padding-bottom:12px;border-bottom:1px solid var(--bdr)}
.ph-icon{width:20px;height:20px;border-radius:5px;background:rgba(14,165,233,.15);
  display:flex;align-items:center;justify-content:center;font-size:11px}
.ph-title{font-family:var(--mono);font-size:11px;letter-spacing:.1em;font-weight:600;color:var(--muted)}
.ph-badge{margin-left:auto;font-family:var(--mono);font-size:10px;color:var(--muted)}
.live-b{color:var(--green);animation:pulse 2s infinite}
.stat-block{display:flex;flex-direction:column;gap:6px}
.stat-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.1em;color:var(--muted)}
.stat-bar-wrap{height:6px;background:rgba(255,255,255,.06);border-radius:3px;overflow:hidden}
.stat-bar{height:100%;border-radius:3px;transition:width .6s ease;background:linear-gradient(90deg,var(--blue),#38bdf8)}
.stat-bar.cpu{background:linear-gradient(90deg,var(--purple),#a78bfa)}
.stat-bar.disk{background:linear-gradient(90deg,var(--amber),#fcd34d)}
.stat-nums{display:flex;align-items:baseline;gap:8px}
.stat-big{font-family:var(--mono);font-size:22px;font-weight:600;color:var(--text)}
.stat-det{font-family:var(--mono);font-size:11px;color:var(--muted)}
.svc-row{display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid rgba(255,255,255,.04)}
.svc-row:last-child{border:none}
.svc-dot{width:7px;height:7px;border-radius:50%;flex-shrink:0}
.svc-dot.on{background:var(--green);box-shadow:0 0 6px var(--green)}
.svc-dot.off{background:var(--red);box-shadow:0 0 6px var(--red)}
.svc-name{font-size:13px;flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.svc-port{font-family:var(--mono);font-size:10px;color:var(--muted)}
.svc-restart-btn{margin-left:4px;background:none;border:1px solid rgba(255,255,255,.12);color:var(--muted);font-size:11px;padding:1px 5px;border-radius:4px;cursor:pointer;line-height:1.4;flex-shrink:0}
.svc-restart-btn:hover{border-color:var(--blue);color:var(--blue)}
.svc-restart-btn:disabled{opacity:.4;cursor:not-allowed}
.feed{flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:6px;min-height:280px;max-height:420px;scrollbar-width:thin;scrollbar-color:rgba(14,165,233,.2) transparent}
.feed-item{padding:8px 10px;border-radius:8px;background:rgba(14,165,233,.05);border-left:2px solid var(--blue);font-size:12px;animation:fadeInUp .3s ease}
.feed-item.tool{border-color:var(--purple)}
.feed-item.error{border-color:var(--red);background:rgba(239,68,68,.05)}
.feed-item.complete{border-color:var(--green);background:rgba(16,185,129,.05)}
.feed-ts{font-family:var(--mono);font-size:10px;color:var(--muted)}
.feed-agent{font-family:var(--mono);font-size:10px;font-weight:600;padding:1px 6px;border-radius:3px;margin:0 4px}
.feed-idle{color:var(--muted);font-size:12px;padding:20px 0;text-align:center}
.agent-badge{display:inline-flex;align-items:center;gap:4px;font-family:var(--mono);font-size:11px;
  padding:3px 8px;border-radius:4px;margin-right:6px}
.ab-orch{background:rgba(14,165,233,.15);color:var(--blue)}
.ab-coder{background:rgba(124,58,237,.15);color:#a78bfa}
.ab-writer{background:rgba(16,185,129,.15);color:var(--green)}
.ab-reasoner{background:rgba(245,158,11,.15);color:var(--amber)}
.ab-other{background:rgba(148,163,184,.1);color:var(--muted)}
.active-agent-row{display:flex;align-items:flex-start;gap:10px;padding:8px 10px;
  border-radius:8px;border:1px solid var(--bdr);background:rgba(14,165,233,.04);margin-bottom:6px}
.active-agent-row .spinner{width:8px;height:8px;border-radius:50%;border:2px solid rgba(14,165,233,.2);
  border-top-color:var(--blue);animation:spin .8s linear infinite;flex-shrink:0;margin-top:3px}
@keyframes spin{to{transform:rotate(360deg)}}
.act-task{font-size:12px;color:var(--text);line-height:1.4}
.act-step{font-family:var(--mono);font-size:10px;color:var(--muted);margin-top:2px}
.act-elapsed{font-family:var(--mono);font-size:10px;color:var(--muted);margin-left:auto;flex-shrink:0}
.qchat-inp{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--bdr);
  background:rgba(10,22,40,.8);color:var(--text);font:14px var(--sans);resize:none;
  outline:none;transition:.2s}
.qchat-inp:focus{border-color:var(--blue);box-shadow:0 0 0 2px rgba(14,165,233,.12)}
.qchat-btn{width:100%;padding:9px;border:none;border-radius:8px;cursor:pointer;font:600 13px var(--sans);
  background:linear-gradient(135deg,var(--blue),var(--purple));color:#fff;transition:.2s;margin-top:6px}
.qchat-btn:hover{opacity:.9;transform:translateY(-1px)}
.qlinks{display:flex;gap:8px;flex-wrap:wrap;margin-top:4px}
.qlink{font-size:12px;padding:5px 10px;border-radius:6px;border:1px solid var(--bdr);color:var(--muted);transition:.15s}
.qlink:hover{border-color:var(--blue);color:var(--blue)}
.spark-wrap{display:flex;flex-direction:column;gap:8px}
.spark-row{display:flex;flex-direction:column;gap:3px}
.spark-hdr{display:flex;justify-content:space-between;align-items:baseline;gap:6px}
.spark-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.08em;color:var(--muted)}
.spark-val{font-family:var(--mono);font-size:11px;color:var(--text);text-align:right}
canvas.spark{width:100%;height:24px;border-radius:4px;background:rgba(255,255,255,.02)}
.model-row{display:flex;align-items:center;gap:8px;padding:7px 0;border-bottom:1px solid rgba(255,255,255,.04)}
.model-row:last-child{border:none}
.model-role{font-weight:600;font-size:13px}
.model-id{font-family:var(--mono);font-size:10px;color:var(--muted)}
.model-pill{font-family:var(--mono);font-size:10px;padding:2px 7px;border-radius:4px;margin-left:auto}
.model-pill.ready{background:rgba(16,185,129,.15);color:var(--green)}
.model-pill.idle{background:rgba(148,163,184,.08);color:var(--muted)}
.hw-info{font-family:var(--mono);font-size:10px;color:var(--muted);padding:4px 0 8px;letter-spacing:.06em}
.footer{font-family:var(--mono);font-size:10px;color:var(--muted);text-align:center;padding:12px 20px 20px;letter-spacing:.05em}
.burger{display:none;background:none;border:1px solid var(--bdr);border-radius:6px;
  color:var(--muted);cursor:pointer;font-size:18px;padding:4px 10px;line-height:1;margin-left:auto}
.burger:hover{color:var(--text);border-color:var(--blue)}
.nav-backdrop{display:none;position:fixed;inset:0;z-index:99;background:rgba(0,0,0,.5);backdrop-filter:blur(2px)}
.nav-backdrop.open{display:block}
@media(max-width:680px){
  .burger{display:flex;align-items:center;justify-content:center}
  .site-header{position:sticky;top:0;height:52px;flex-wrap:nowrap;padding:0 14px;z-index:200}
  .nav{display:none;position:fixed;top:52px;left:0;right:0;
    flex-direction:column;background:rgba(2,8,23,.97);
    border-bottom:1px solid rgba(14,165,233,.2);
    padding:8px;gap:2px;z-index:100;box-shadow:0 8px 32px rgba(0,0,0,.6)}
  .nav.open{display:flex}
  .nav a{padding:11px 14px;border-radius:8px;font-size:14px;display:block}
  .header-r{display:none}
  .main-grid{padding:10px 12px;gap:10px}
}
</style></head><body>
<div id="law-intro" style="position:fixed;inset:0;z-index:99999;background:#020817;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:0;font-family:'JetBrains Mono',monospace;overflow:hidden;transition:opacity .6s ease,transform .6s ease">
<style>
@keyframes lawGlow{0%{text-shadow:0 0 20px #0ea5e9,0 0 40px #0ea5e9;opacity:0;transform:scale(.85)}60%{opacity:1}100%{text-shadow:0 0 30px #0ea5e9,0 0 60px rgba(14,165,233,.6),0 0 100px rgba(14,165,233,.3);transform:scale(1)}}
@keyframes lawSub{0%{opacity:0;letter-spacing:.4em}100%{opacity:1;letter-spacing:.25em}}
@keyframes lawStatus{0%,49%{opacity:0}50%,100%{opacity:1}}
@keyframes lawScan{0%{top:-2px}100%{top:100%}}
@keyframes lawGrid{0%{opacity:0}100%{opacity:.04}}
#law-letters{font-size:clamp(72px,18vw,140px);font-weight:700;color:#e2e8f0;letter-spacing:.1em;animation:lawGlow 1s .3s both}
#law-sub-txt{font-size:clamp(9px,2.2vw,13px);color:#0ea5e9;letter-spacing:.25em;margin-top:10px;animation:lawSub .8s 1.1s both}
#law-status{font-size:11px;color:#10b981;margin-top:28px;animation:lawStatus .5s 1.9s infinite}
#law-scan-line{position:absolute;left:0;right:0;height:2px;background:linear-gradient(90deg,transparent,rgba(14,165,233,.6),transparent);animation:lawScan 1.5s .2s ease-in both}
#law-grid-bg{position:absolute;inset:0;background-image:linear-gradient(rgba(14,165,233,.1) 1px,transparent 1px),linear-gradient(90deg,rgba(14,165,233,.1) 1px,transparent 1px);background-size:60px 60px;animation:lawGrid 1s .1s both}
#law-corner{position:absolute;width:60px;height:60px;border-color:#0ea5e9;border-style:solid;border-width:0;opacity:.4}
#law-corner.tl{top:24px;left:24px;border-top-width:2px;border-left-width:2px}
#law-corner.tr{top:24px;right:24px;border-top-width:2px;border-right-width:2px}
#law-corner.bl{bottom:24px;left:24px;border-bottom-width:2px;border-left-width:2px}
#law-corner.br{bottom:24px;right:24px;border-bottom-width:2px;border-right-width:2px}
</style>
<div id="law-grid-bg"></div>
<div id="law-scan-line"></div>
<div id="law-corner" class="tl"></div>
<div id="law-corner" class="tr"></div>
<div id="law-corner" class="bl"></div>
<div id="law-corner" class="br"></div>
<div id="law-letters">LAW</div>
<div id="law-sub-txt">LOCAL AI WORKSTATION</div>
<div id="law-status">● SYSTEM ONLINE</div>
<script>
(function(){
  if(sessionStorage.getItem('law-intro-done')){
    document.getElementById('law-intro').style.display='none';
    return;
  }
  setTimeout(function(){
    var el=document.getElementById('law-intro');
    el.style.transition='opacity .7s ease, transform .7s ease';
    el.style.opacity='0';
    el.style.transform='translateY(-30px)';
    setTimeout(function(){el.style.display='none';},700);
    sessionStorage.setItem('law-intro-done','1');
  },3000);
})();
</script>
</div>
<div class="nav-backdrop" id="navBd" onclick="closeNav()"></div>
<header class="site-header">
  <div class="logo">
    <div class="logo-dot"></div>
    <span class="logo-name">LAW</span>
    <span class="logo-sub">LOCAL AI WORKSTATION</span>
  </div>
  <nav class="nav" id="mainNav">
    <a href="/">Dashboard</a>
    <a href="/chat">Chat</a>
    <a href="/vision">Vision</a>
    <a href="/imagine">Create</a>
    <a href="/video">Video</a>
    <a href="/audio">Audio</a>
    <a href="/personas">Personas</a>
    <a href="/models">Models</a>
  </nav>
  <div class="header-r">
    <div class="status-pill" id="statusPill"><div class="dot2"></div><span id="statusTxt">ONLINE</span></div>
    <div class="hclock" id="clock"></div>
  </div>
  <button class="burger" onclick="toggleNav()">&#9776;</button>
</header>

<div class="main-grid">
  <!-- LEFT: System Core -->
  <div class="panel" id="pnl-sys">
    <div class="ph"><div class="ph-icon">⬡</div><span class="ph-title">SYSTEM CORE</span><span class="ph-badge" id="sysTs">--:--</span></div>
    <div class="hw-info" id="hwInfo">M5 Pro · 64 GB · 1 TB</div>
    <div style="padding-top:8px;border-top:1px solid var(--bdr)">
      <div class="stat-lbl" style="margin-bottom:8px">SERVICES</div>
      <div id="svcs"></div>
    </div>
    <div style="padding-top:8px;border-top:1px solid var(--bdr)">
      <div class="stat-lbl" style="margin-bottom:8px">MODEL ROLES</div>
      <div id="modelRoles"></div>
    </div>
  </div>

  <!-- CENTER: Neural Activity Feed -->
  <div class="panel" id="pnl-neural">
    <div class="ph">
      <div class="ph-icon" style="background:rgba(16,185,129,.15)">◉</div>
      <span class="ph-title">NEURAL ACTIVITY</span>
      <span class="ph-badge live-b" id="feedStatus">● LIVE</span>
      <button onclick="clearAllCache()" title="Clear neural activity feed and chat history"
        style="margin-left:auto;padding:2px 9px;border-radius:5px;border:1px solid rgba(239,68,68,.3);
        background:rgba(239,68,68,.07);color:#ef4444;font-size:10px;cursor:pointer;font-family:var(--mono);
        transition:.15s" onmouseover="this.style.background='rgba(239,68,68,.18)'"
        onmouseout="this.style.background='rgba(239,68,68,.07)'">✕ CLEAR</button>
    </div>
    <div style="padding-bottom:8px;border-bottom:1px solid var(--bdr)">
      <div class="stat-lbl" style="margin-bottom:6px">ACTIVE AGENTS</div>
      <div id="activeAgents"><div class="feed-idle">No active agents — standing by</div></div>
    </div>
    <div class="feed" id="eventFeed">
      <div class="feed-idle">Waiting for agent events…</div>
    </div>
  </div>

  <!-- RIGHT: Command Panel -->
  <div class="panel" id="pnl-cmd">
    <div class="ph"><div class="ph-icon" style="background:rgba(124,58,237,.15)">◈</div><span class="ph-title">COMMAND</span></div>
    <textarea class="qchat-inp" id="quickIn" rows="3" placeholder="Quick message to orchestrator…"></textarea>
    <button class="qchat-btn" onclick="quickSend()">DISPATCH →</button>
    <div style="font-family:var(--mono);font-size:10px;color:var(--muted);padding:2px 0" id="qStatus"></div>
    <div class="qlinks">
      <a href="/chat" class="qlink">💬 Full Chat</a>
      <a href="/vision" class="qlink">👁 Vision</a>
      <a href="/imagine" class="qlink">🎨 Create</a>
      <a href="/personas" class="qlink">🎭 Personas</a>
    </div>
    <div style="padding-top:8px;border-top:1px solid var(--bdr)">
      <div class="stat-lbl" style="margin-bottom:8px">LIVE METRICS</div>
      <div class="spark-wrap">
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">CPU</span><span class="spark-val" id="sCpuV">--%</span></div>
          <canvas class="spark" id="sCpu"></canvas>
        </div>
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">MEMORY</span><span class="spark-val" id="sRamV">-- · --/-- GB</span></div>
          <canvas class="spark" id="sRam"></canvas>
        </div>
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">BATTERY</span><span class="spark-val" id="sBatV">-- · --</span></div>
          <canvas class="spark" id="sBat"></canvas>
        </div>
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">STORAGE</span><span class="spark-val" id="sStrV">-- · --/-- GB</span></div>
          <canvas class="spark" id="sStr"></canvas>
        </div>
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">DISK I/O</span><span class="spark-val" id="sDskV">0 MB/s</span></div>
          <canvas class="spark" id="sDsk"></canvas>
        </div>
        <div class="spark-row">
          <div class="spark-hdr"><span class="spark-lbl">NETWORK</span><span class="spark-val" id="sNetV">0 MB/s</span></div>
          <canvas class="spark" id="sNet"></canvas>
        </div>
      </div>
    </div>
  </div>
</div>

<div class="footer" id="foot">LAW · LOCAL AI WORKSTATION · 100% LOCAL · $0 API</div>

<script>
const HOST=window.location.hostname||'localhost';
// auto-set active nav link
document.querySelectorAll('.nav a').forEach(function(a){
  a.classList.toggle('active', a.getAttribute('href')===window.location.pathname);
});
// floating mobile nav
function toggleNav(){var n=document.getElementById('mainNav'),b=document.getElementById('navBd');var o=n.classList.toggle('open');b.classList.toggle('open',o);}
function closeNav(){document.getElementById('mainNav').classList.remove('open');document.getElementById('navBd').classList.remove('open');}
document.querySelectorAll('#mainNav a').forEach(function(a){a.addEventListener('click',closeNav);});
function su(port){return 'http://'+HOST+':'+port;}
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function ts(){const n=new Date();return n.toLocaleTimeString('en-GB',{hour12:false});}
setInterval(()=>{document.getElementById('clock').textContent=ts();},1000);
document.getElementById('clock').textContent=ts();

function agentBadge(name){
  const n=(name||'').toLowerCase();
  const cls=n.includes('orch')?'ab-orch':n.includes('cod')||n.includes('dev')?'ab-coder':
    n.includes('writ')||n.includes('doc')?'ab-writer':n.includes('reason')||n.includes('think')?'ab-reasoner':'ab-other';
  return '<span class="agent-badge '+cls+'">'+esc(name||'agent')+'</span>';
}

async function pollStatus(){
  try{
    const d=await(await fetch('/api/status')).json();
    const h=d.hardware;
    document.getElementById('sysTs').textContent=d.updated||'';
    // compact hw info line
    const ramTotalGB=Math.round((h.ram_txt||'').split('/').pop()||64);
    document.getElementById('hwInfo').textContent=
      'M5 Pro · '+(h.ram_txt||'').split('/').pop().trim()+' RAM · '+(h.disk_txt||'').split('/').pop().trim()+' disk';
    const up=d.services.filter(s=>s.ok).length;
    document.getElementById('svcs').innerHTML=d.services.map(s=>
      '<div class="svc-row" id="svcrow-'+s.port+'"><div class="svc-dot '+(s.ok?'on':'off')+'" id="svcdot-'+s.port+'"></div>'+
      '<a class="svc-name" href="'+su(s.port)+'" target="_blank">'+esc(s.name)+'</a>'+
      '<span class="svc-port">:'+s.port+'</span>'+
      '<button class="svc-restart-btn" title="Restart service" onclick="restartSvc(this,\''+esc(s.restart_key||s.name)+'\','+s.port+')">↺</button>'+
      '</div>').join('');
    document.getElementById('modelRoles').innerHTML=d.models.map(m=>
      '<div class="model-row"><div><div class="model-role">'+esc(m.role)+'</div><div class="model-id">'+esc(m.id)+'</div></div>'+
      '<span class="model-pill '+(m.ready?'ready':'idle')+'">'+(m.ready?'loaded':'on demand')+'</span></div>').join('');
    document.getElementById('foot').textContent='LAW · '+up+'/'+d.services.length+' services online · M5 Pro · 100% LOCAL';
    document.getElementById('statusPill').style.borderColor=up>0?'var(--green)':'var(--red)';
    document.getElementById('statusPill').querySelector('.dot2').style.background=up>0?'var(--green)':'var(--red)';
    document.getElementById('statusTxt').textContent=up>0?'ONLINE':'OFFLINE';
  }catch(e){document.getElementById('foot').textContent='Dashboard offline — check services';}
}
pollStatus();setInterval(pollStatus,5000);

async function restartSvc(btn,key,port){
  btn.disabled=true;btn.textContent='⏳';
  try{
    const r=await fetch('/api/service-restart',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({key})});
    const d=await r.json();
    if(r.ok){
      btn.textContent='✓';btn.style.color='var(--green)';
      setTimeout(()=>{btn.textContent='↺';btn.style.color='';btn.disabled=false;pollStatus();},3000);
    }else{
      btn.textContent='✗';btn.style.color='var(--red)';btn.title=d.error||'failed';
      setTimeout(()=>{btn.textContent='↺';btn.style.color='';btn.title='Restart service';btn.disabled=false;},4000);
    }
  }catch(e){btn.textContent='↺';btn.style.color='';btn.disabled=false;}
}

async function pollActivity(){
  try{
    const d=await(await fetch('/api/activity')).json();
    const el=document.getElementById('activeAgents');
    if(!d.active||!d.active.length){el.innerHTML='<div class="feed-idle">No active agents — standing by</div>';return;}
    el.innerHTML=d.active.map(t=>
      '<div class="active-agent-row"><div class="spinner"></div><div style="flex:1">'+
      agentBadge(t.persona||t.model)+
      '<span class="act-task">'+esc(t.task)+'</span>'+
      (t.current?'<div class="act-step">▸ '+esc(t.current)+'</div>':'')+
      '</div><span class="act-elapsed">'+t.elapsed+'s</span></div>').join('');
  }catch(e){}
}
pollActivity();setInterval(pollActivity,3000);

// SSE event feed
const MAX_FEED=80;
const feedEl=document.getElementById('eventFeed');
const FEED_KEY='law_feed_v1';
let feedItems=[];
try{const saved=JSON.parse(localStorage.getItem(FEED_KEY)||'[]');if(Array.isArray(saved)&&saved.length){feedItems=saved.slice(-MAX_FEED);feedEl.innerHTML=feedItems.join('');feedEl.scrollTop=feedEl.scrollHeight;document.getElementById('feedStatus').textContent='● RESTORED';setTimeout(()=>{document.getElementById('feedStatus').textContent='● LIVE';},2000);}}catch(e){}
function addFeedItem(ev){
  if(ev.type==='heartbeat')return;
  const ts2=ev.ts?new Date(ev.ts*1000).toLocaleTimeString('en-GB',{hour12:false}):ts();
  const cls=ev.type==='error'?'error':ev.type==='complete'?'complete':ev.type==='tool_use'?'tool':'';
  const html='<div class="feed-item '+cls+'">'+
    '<span class="feed-ts">'+ts2+'</span>'+
    agentBadge(ev.agent)+
    '<span>'+esc(ev.data||ev.type)+'</span></div>';
  feedItems.push(html);
  if(feedItems.length>MAX_FEED)feedItems.shift();
  try{localStorage.setItem(FEED_KEY,JSON.stringify(feedItems));}catch(e){}
  const paused=feedEl.scrollHeight-feedEl.scrollTop-feedEl.clientHeight>60;
  feedEl.innerHTML=feedItems.join('');
  if(!paused)feedEl.scrollTop=feedEl.scrollHeight;
}
function startSSE(){
  const es=new EventSource('/api/events/stream');
  es.onmessage=e=>{try{addFeedItem(JSON.parse(e.data));}catch(ex){}};
  es.onerror=()=>{
    document.getElementById('feedStatus').textContent='● RECONNECTING';
    setTimeout(startSSE,4000);es.close();
  };
}
startSSE();

async function clearAllCache(){
  if(!confirm('Clear all neural activity and chat history?'))return;
  try{await fetch('/api/clear-cache',{method:'POST'});}catch(e){}
  feedItems=[];
  feedEl.innerHTML='<div class="feed-idle">Cache cleared.</div>';
  try{localStorage.removeItem(FEED_KEY);}catch(e){}
  try{sessionStorage.removeItem('law_chat_v2');}catch(e){}
  const st=document.getElementById('feedStatus');
  st.textContent='● CLEARED';st.style.color='var(--red)';
  setTimeout(()=>{st.textContent='● LIVE';st.style.color='';},2500);
}

// Metrics + sparklines
function drawSpark(id,vals,color){
  const cv=document.getElementById(id);if(!cv)return;
  cv.width=cv.clientWidth||120;const h=cv.height=28,w=cv.width,ctx=cv.getContext('2d');
  ctx.clearRect(0,0,w,h);
  if(!vals.length)return;
  const xs=w/Math.max(vals.length-1,1);
  const yof=v=>h-(Math.min(100,Math.max(0,v))/100)*h;
  const grad=ctx.createLinearGradient(0,0,0,h);
  grad.addColorStop(0,color+'66');grad.addColorStop(1,color+'00');
  ctx.beginPath();vals.forEach((v,i)=>{const x=i*xs,y=yof(v);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});
  ctx.lineTo((vals.length-1)*xs,h);ctx.lineTo(0,h);ctx.closePath();
  ctx.fillStyle=grad;ctx.fill();
  ctx.beginPath();vals.forEach((v,i)=>{const x=i*xs,y=yof(v);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});
  ctx.strokeStyle=color;ctx.lineWidth=1.5;ctx.stroke();
}
async function pollMetrics(){
  try{
    const m=await(await fetch('/api/metrics')).json();
    const last=a=>a&&a.length?a[a.length-1]:0;
    const cpu=m.cpu||[],ram=m.ram||[],ramGb=m.ram_gb||[];
    const dr=m.disk_r||[],dw=m.disk_w||[];
    const nr=m.net_r||[],ns=m.net_s||[];
    const bat=m.bat||[];
    function merge(a,b){return a.map((v,i)=>v+(b[i]||0));}
    const diskIO=merge(dr,dw), net=merge(nr,ns);
    const batPct=last(bat);const batChg=m.battery&&m.battery.charging;
    const ramTot=m.ram_total_gb||64;
    const diskPct=m.disk_pct||0,diskUsed=m.disk_used_gb||0,diskTot=m.disk_total_gb||0;
    // Update value labels with pct + actual
    document.getElementById('sCpuV').textContent=last(cpu)+'%';
    document.getElementById('sRamV').textContent=last(ram)+'% · '+last(ramGb)+'/'+ramTot+' GB';
    if(batPct>=0){
      const batTime=m.battery&&m.battery.time_str?m.battery.time_str:'';
      document.getElementById('sBatV').textContent=batPct+'%'+(batChg?' ⚡ charging':batTime?' · '+batTime:'');
    }else{document.getElementById('sBatV').textContent='—';}
    document.getElementById('sStrV').textContent=diskPct+'% · '+diskUsed+'/'+diskTot+' GB';
    const dv=last(diskIO),nv=last(net);
    document.getElementById('sDskV').textContent=dv>1?dv.toFixed(0)+' MB/s':dv.toFixed(2)+' MB/s';
    document.getElementById('sNetV').textContent=nv>1?nv.toFixed(0)+' MB/s':nv.toFixed(2)+' MB/s';
    // Draw sparklines
    const normSpark=(vals)=>{const mx=Math.max(...vals,0.01);return vals.map(v=>v/mx*100);};
    // storage pct array: fill with constant current value (no history, but shows as flat line)
    const storArr=Array(20).fill(diskPct);
    drawSpark('sCpu',cpu.slice(-20),'#7c3aed');
    drawSpark('sRam',ram.slice(-20),'#0ea5e9');
    drawSpark('sBat',bat.slice(-20).map(v=>v>=0?v:0),batChg?'#10b981':'#f59e0b');
    drawSpark('sStr',storArr,'#94a3b8');
    drawSpark('sDsk',normSpark(diskIO.slice(-20)),'#f59e0b');
    drawSpark('sNet',normSpark(net.slice(-20)),'#10b981');
  }catch(e){}
}
pollMetrics();setInterval(pollMetrics,3000);

async function quickSend(){
  const inp=document.getElementById('quickIn');const txt=inp.value.trim();if(!txt)return;
  const st=document.getElementById('qStatus');
  st.textContent='Dispatching…';inp.disabled=true;
  try{
    const r=await fetch('/api/agent-chat',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({persona:'orchestrator',message:txt,history:[]})});
    if(r.status===429){st.textContent='Agent busy — try Full Chat';inp.disabled=false;return;}
    const reader=r.body.getReader();const dec=new TextDecoder();let buf='',ans='';
    while(true){const{done,value}=await reader.read();if(done)break;
      buf+=dec.decode(value,{stream:true});let i;
      while((i=buf.indexOf('\n'))>=0){const ln=buf.slice(0,i);buf=buf.slice(i+1);
        try{const o=JSON.parse(ln);if(o.type==='answer')ans=o.text;}catch(ex){}}}
    st.textContent=ans?'Done — see Full Chat for details':'Done';
    inp.value='';
  }catch(e){st.textContent='Error: '+e;}
  inp.disabled=false;
}
document.getElementById('quickIn').addEventListener('keydown',e=>{
  if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();quickSend();}});
</script></body></html>"""

LOGIN_HTML = """<!doctype html><html><head><meta charset=utf-8><title>LAW - Sign In</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;600&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Space Grotesk',system-ui,sans-serif;background:#020817;color:#e2e8f0;
  display:grid;place-items:center;height:100vh;
  background-image:radial-gradient(ellipse 80% 50% at 50% -20%,rgba(14,165,233,.08),transparent);}
.card{background:rgba(13,30,53,.9);border:1px solid rgba(14,165,233,.2);border-radius:16px;
  padding:36px;width:min(340px,92vw);backdrop-filter:blur(16px);
  box-shadow:0 0 60px rgba(14,165,233,.08),0 20px 60px #0008;}
.logo{display:flex;align-items:center;gap:10px;margin-bottom:28px}
.ldot{width:10px;height:10px;border-radius:50%;background:#0ea5e9;box-shadow:0 0 12px #0ea5e9;animation:p 2s infinite}
.lname{font-family:'JetBrains Mono',monospace;font-weight:600;font-size:16px;letter-spacing:.08em}
.lsub{font-family:'JetBrains Mono',monospace;font-size:10px;color:#94a3b8;letter-spacing:.1em}
@keyframes p{0%,100%{opacity:1}50%{opacity:.4}}
label{display:block;font-size:12px;color:#94a3b8;margin-bottom:6px;font-family:'JetBrains Mono',monospace;letter-spacing:.06em}
input{width:100%;padding:11px 14px;border-radius:8px;border:1px solid rgba(14,165,233,.2);
  background:rgba(2,8,23,.8);color:#e2e8f0;font:15px 'Space Grotesk',system-ui;outline:none;transition:.2s}
input:focus{border-color:#0ea5e9;box-shadow:0 0 0 3px rgba(14,165,233,.12)}
button{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;
  background:linear-gradient(135deg,#0ea5e9,#7c3aed);color:#fff;font:600 14px 'Space Grotesk',system-ui;cursor:pointer;transition:.2s}
button:hover{opacity:.9;transform:translateY(-1px)}
.err{color:#ef4444;font-size:12px;margin-top:10px;min-height:16px;font-family:'JetBrains Mono',monospace}
</style></head>
<body><div class=card><div class=logo><div class=ldot></div><div><div class=lname>LAW</div><div class=lsub>LOCAL AI WORKSTATION</div></div></div>
<label>ACCESS KEY</label>
<input type=password name=password placeholder="Enter password" autofocus form=f>
<div class=err><!--err--></div>
<form id=f method=post><button>AUTHENTICATE →</button><input type=hidden name=password></form>
<script>document.querySelector('input[type=password]').oninput=e=>document.querySelector('input[type=hidden]').value=e.target.value;</script>
</div></body></html>"""

@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_ON: return redirect("/")
    if request.method == "POST":
        if DASH_PASSWORD and hmac.compare_digest(request.form.get("password", ""), DASH_PASSWORD):
            session["ok"] = True; return redirect("/")
        return Response(LOGIN_HTML.replace("<!--err-->", "Wrong password"), mimetype="text/html")
    return Response(LOGIN_HTML, mimetype="text/html")

@app.route("/logout")
def logout():
    session.clear(); return redirect("/login" if AUTH_ON else "/")

# ── persona management (thin layer over the agent's tested data functions) ──
def _gateway_models():
    try:
        r = requests.get(f"http://127.0.0.1:{P_GATEWAY}/v1/models", timeout=3)
        return sorted(m.get("id", "") for m in r.json().get("data", []))
    except Exception:
        return []

def _tool_names():
    return sorted(agent.ALL_SCHEMAS.keys()) if agent else []

def _starters():
    return set(agent.DEFAULT_PERSONAS.keys()) if agent else set()

@app.route("/api/personas")
@require_auth
def api_personas():
    if not agent: return jsonify({"error": "agent module not loaded"}), 500
    p = agent.load_personas(); st = _starters()
    out = [{"name": n, "description": c.get("description", ""), "model": c.get("model", ""),
            "allowed_tools": c.get("allowed_tools", "all"), "approval": c.get("approval", "normal"),
            "system_prompt": c.get("system_prompt", ""), "starter": n in st}
           for n, c in p.items()]
    return jsonify({"personas": out, "models": _gateway_models(), "tools": _tool_names()})

@app.route("/api/personas/save", methods=["POST"])
@require_auth
def api_personas_save():
    if not agent: return jsonify({"error": "agent module not loaded"}), 500
    d = request.get_json(force=True, silent=True) or {}
    name = (d.get("name") or "").strip()
    if not re.match(r"^[a-zA-Z0-9_-]{1,32}$", name):
        return jsonify({"error": "name must be 1–32 chars: letters, digits, _ or -"}), 400
    model = (d.get("model") or "").strip()
    if not model:
        return jsonify({"error": "pick a model"}), 400
    tools = d.get("allowed_tools", "all")
    if isinstance(tools, list):
        tools = "all" if ("all" in tools or not tools) else [t for t in tools if t in agent.ALL_SCHEMAS]
    entry = {"description": (d.get("description") or "").strip(), "model": model,
             "allowed_tools": tools, "system_prompt": (d.get("system_prompt") or "").strip()}
    if d.get("approval") == "strict": entry["approval"] = "strict"
    p = agent.load_personas(); p[name] = entry; agent.save_personas(p)
    return jsonify({"ok": True})

@app.route("/api/personas/delete", methods=["POST"])
@require_auth
def api_personas_delete():
    if not agent: return jsonify({"error": "agent module not loaded"}), 500
    d = request.get_json(force=True, silent=True) or {}
    name = (d.get("name") or "").strip()
    if name in _starters():
        return jsonify({"error": "built-in starter — edit it instead of deleting"}), 400
    p = agent.load_personas()
    if name in p: del p[name]; agent.save_personas(p)
    return jsonify({"ok": True})

PERSONA_PAGE = r"""<!doctype html><html><head><meta charset=utf-8><title>Personas - MLX</title>
<meta name=viewport content="width=device-width,initial-scale=1"><!--NAV_CSS--><style>
*{box-sizing:border-box}body{font:15px system-ui;background:#0b1020;color:#e6edf3;margin:0;padding:0;overflow-y:auto}
a{color:#60a5fa;text-decoration:none}h1{font-size:20px;margin:0 0 4px}.sub{color:#8b98b8;font-size:13px;margin-bottom:20px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:14px}
.card{background:#141b2e;border:1px solid #223052;border-radius:12px;padding:14px}
.card h3{margin:0 0 4px;font-size:16px}.tag{display:inline-block;font-size:11px;padding:2px 7px;border-radius:20px;background:#1e293b;color:#93c5fd;margin-right:4px}
.strict{background:#3b1d1d;color:#fca5a5}.mono{font-family:ui-monospace,monospace;font-size:12px;color:#9fb3d1}
.desc{color:#b6c2da;font-size:13px;margin:6px 0}.row{margin-top:10px}
button{border:0;border-radius:8px;padding:7px 12px;font-weight:600;cursor:pointer;font-size:13px}
.edit{background:#334155;color:#e6edf3}.del{background:#7f1d1d;color:#fee2e2;margin-left:6px}.add{background:#3b82f6;color:#fff}
dialog{background:#141b2e;color:#e6edf3;border:1px solid #223052;border-radius:14px;
  padding:20px;width:min(560px,94vw);max-height:88vh;overflow-y:auto}
dialog[open]{display:flex;flex-direction:column;gap:0}
dialog::backdrop{background:rgba(0,0,0,.7);backdrop-filter:blur(4px)}
label{display:block;font-size:13px;margin:10px 0 4px;color:#b6c2da}
input,select,textarea{width:100%;padding:9px;border-radius:8px;border:1px solid #2a3550;background:#0b1020;color:#e6edf3;font:14px system-ui}
textarea{min-height:80px;max-height:240px;resize:vertical}
.tools{display:flex;flex-wrap:wrap;gap:8px;max-height:140px;overflow-y:auto;border:1px solid #2a3550;border-radius:8px;padding:8px}
.tools label{display:flex;align-items:center;gap:5px;margin:0;font-size:12px}.tools input{width:auto}
.err{color:#f87171;font-size:13px;min-height:16px;margin-top:8px}
.actions{margin-top:16px;display:flex;justify-content:flex-end;gap:8px;flex-shrink:0;position:sticky;bottom:0;background:#141b2e;padding:10px 0 0}
@media(max-width:600px){
  dialog{padding:14px;border-radius:10px;max-height:92vh}
  .grid{grid-template-columns:1fr}
  textarea{min-height:60px;max-height:160px}
  .tools{max-height:100px}
  input,select,textarea{font-size:16px}
}
</style></head><body>
<!--NAV-->
<div style="padding:16px 20px 24px">
<h1>🎭 Personas</h1><div class=sub>Each persona = a model + system prompt + tool permissions + approval level. Used by the agent & Telegram (not the web-chat dropdown).</div>
<p><button class=add onclick="openEdit()">+ New persona</button></p>
<div class=grid id=grid></div>
<dialog id=dlg><h3 id=dtitle>New persona</h3>
<label>Name (letters, digits, _ -)</label><input id=f_name>
<label>Description</label><input id=f_desc>
<label>Model</label><select id=f_model></select>
<label>Approval</label><select id=f_appr><option value=normal>normal (can allow-all per run)</option><option value=strict>strict (always ask)</option></select>
<label>Allowed tools</label>
<div><label style="display:inline-flex;gap:6px"><input type=checkbox id=f_all onchange="toggleAll()"> all tools</label></div>
<div class=tools id=f_tools></div>
<label>System prompt</label><textarea id=f_sys></textarea>
<div class=err id=err></div>
<div class=actions><button class=edit onclick="dlg.close()">Cancel</button><button class=add onclick="save()">Save</button></div>
</dialog>
<script>
let MODELS=[],TOOLS=[],editing=null;
async function load(){
  const r=await fetch('/api/personas'); if(r.status==401){location='/login';return;}
  const d=await r.json(); MODELS=d.models||[]; TOOLS=d.tools||[];
  const g=document.getElementById('grid'); g.innerHTML='';
  (d.personas||[]).forEach(p=>{
    const tools=Array.isArray(p.allowed_tools)?p.allowed_tools.join(', '):'all tools';
    const el=document.createElement('div'); el.className='card';
    el.innerHTML=`<h3>${p.name} ${p.starter?'<span class=tag>starter</span>':''} ${p.approval=='strict'?'<span class="tag strict">strict</span>':''}</h3>
      <div class=mono>${p.model||'—'}</div><div class=desc>${p.description||''}</div>
      <div class=mono>🔧 ${tools}</div>
      <div class=row><button class=edit>Edit</button>${p.starter?'':'<button class=del>Delete</button>'}</div>`;
    el.querySelector('.edit').onclick=()=>openEdit(p);
    const db=el.querySelector('.del'); if(db) db.onclick=()=>del(p.name);
    g.appendChild(el);
  });
}
function openEdit(p){
  editing=p||null; document.getElementById('err').textContent='';
  document.getElementById('dtitle').textContent=p?('Edit '+p.name):'New persona';
  const mSel=document.getElementById('f_model'); mSel.innerHTML=MODELS.map(m=>`<option>${m}</option>`).join('');
  const tw=document.getElementById('f_tools'); tw.innerHTML=TOOLS.map(t=>`<label><input type=checkbox value="${t}">${t}</label>`).join('');
  const isAll = !p || p.allowed_tools==='all' || !Array.isArray(p.allowed_tools);
  document.getElementById('f_all').checked=isAll; toggleAll();
  document.getElementById('f_name').value=p?p.name:''; document.getElementById('f_name').disabled=!!p;
  document.getElementById('f_desc').value=p?p.description:''; 
  if(p&&p.model)mSel.value=p.model;
  document.getElementById('f_appr').value=p?p.approval:'normal';
  document.getElementById('f_sys').value=p?p.system_prompt:'';
  if(p&&Array.isArray(p.allowed_tools))[...tw.querySelectorAll('input')].forEach(c=>c.checked=p.allowed_tools.includes(c.value));
  document.getElementById('dlg').showModal();
}
function toggleAll(){const on=document.getElementById('f_all').checked;document.getElementById('f_tools').style.opacity=on?0.4:1;
  [...document.querySelectorAll('#f_tools input')].forEach(c=>c.disabled=on);}
async function save(){
  const all=document.getElementById('f_all').checked;
  const tools=all?'all':[...document.querySelectorAll('#f_tools input:checked')].map(c=>c.value);
  const body={name:document.getElementById('f_name').value.trim(),description:document.getElementById('f_desc').value,
    model:document.getElementById('f_model').value,approval:document.getElementById('f_appr').value,
    allowed_tools:tools,system_prompt:document.getElementById('f_sys').value};
  const r=await fetch('/api/personas/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json(); if(!r.ok){document.getElementById('err').textContent=d.error||'error';return;}
  document.getElementById('dlg').close(); load();
}
async function del(name){ if(!confirm('Delete persona '+name+'?'))return;
  await fetch('/api/personas/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})}); load();}
load();
</script></div></body></html>"""

@app.route("/personas")
@require_auth
def personas_page():
    return Response(PERSONA_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('personas')), mimetype="text/html")

# ── model management (thin layer over the installer's tested commands) ──────
import subprocess, threading as _th, time as _time
SETUP = ENV.get("MLX_SETUP_PATH", "")            # recorded during --bootstrap
_JOBS = {}                                       # id -> {stage, log[], done, ok, repo}
_JOB_LOCK = _th.Lock()

def _registry_rows():
    reg = WORKDIR / "models.custom.tsv"; rows = []
    if reg.exists():
        for ln in reg.read_text().splitlines():
            parts = ln.split("\t")
            if len(parts) >= 3: rows.append({"role": parts[0], "repo": parts[1], "type": parts[2]})
    return rows

@app.route("/api/models")
@require_auth
def api_models():
    served = []
    try:
        r = requests.get(f"http://127.0.0.1:{P_MLX}/v1/models", timeout=3)
        served = [m.get("id", "") for m in r.json().get("data", [])]
    except Exception: pass
    return jsonify({"served": sorted(served), "custom": _registry_rows(),
                    "gateway": _gateway_models(), "setup_ok": bool(SETUP)})

def _cached_repos():
    # scan the HF hub cache for fully-downloaded repos → repo ids
    base = os.environ.get("HF_HUB_CACHE") or os.environ.get("HF_HOME")
    hub = Path(base) / "hub" if base and not base.rstrip("/").endswith("hub") else \
          (Path(base) if base else Path.home() / ".cache" / "huggingface" / "hub")
    if not hub.exists():
        hub = Path.home() / ".cache" / "huggingface" / "hub"
    out = []
    if hub.exists():
        for d in hub.iterdir():
            if d.is_dir() and d.name.startswith("models--"):
                snap = d / "snapshots"
                if snap.exists() and any(snap.iterdir()):
                    out.append(d.name[len("models--"):].replace("--", "/"))
    return sorted(out)

@app.route("/api/models/cached")
@require_auth
def api_models_cached():
    reg = {r["repo"] for r in _registry_rows()}
    return jsonify({"cached": [{"repo": r, "registered": (r in reg)} for r in _cached_repos()]})

@app.route("/api/models/search")
@require_auth
def api_models_search():
    q = (request.args.get("q") or "").strip()
    if not q: return jsonify({"results": []})
    try:  # Hugging Face public search API, filtered to MLX-format repos
        r = requests.get("https://huggingface.co/api/models",
                         params={"search": q, "filter": "mlx", "sort": "downloads",
                                 "direction": "-1", "limit": 25},
                         timeout=12)
        out = [{"id": m.get("id", ""), "downloads": m.get("downloads", 0), "likes": m.get("likes", 0)}
               for m in r.json()]
        return jsonify({"results": out})
    except Exception as e:
        return jsonify({"results": [], "error": str(e)}), 502

def _job_log(jid, line):
    with _JOB_LOCK:
        if jid in _JOBS: _JOBS[jid]["log"].append(line)

def _run_add_job(jid, repo, role, mtype, tparse, rparse):
    def stage(s):
        with _JOB_LOCK:
            if jid in _JOBS: _JOBS[jid]["stage"] = s
        _job_log(jid, f"— {s} —")
    try:
        if not SETUP or not os.path.exists(SETUP):
            _job_log(jid, "ERROR: installer path unknown (re-run --bootstrap)"); return _finish(jid, False)
        # 1) download (no register yet)
        stage("downloading")
        if _sh(jid, [SETUP, "--download-model", repo]) != 0:
            _job_log(jid, "download failed"); return _finish(jid, False)
        # 2) LOAD-PROBE before registering (searchable ≠ loadable)
        stage("probing (loading the model to confirm it runs)")
        rc = _sh(jid, [SETUP, "--probe-model", repo, mtype])
        if rc != 0:
            _job_log(jid, "✗ probe failed — NOT added to the dropdown (weights kept in cache)")
            return _finish(jid, False)
        # 3) only now register → dropdown
        stage("registering")
        args = [SETUP, "--add-model", repo, role, mtype, tparse, rparse]
        if _sh(jid, args) != 0:
            _job_log(jid, "register failed"); return _finish(jid, False)
        _job_log(jid, f"✓ '{role}' probed loadable and added to the dropdown")
        _finish(jid, True)
    except Exception as e:
        _job_log(jid, f"error: {e}"); _finish(jid, False)

def _sh(jid, args):
    try:
        p = subprocess.Popen(["bash"] + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            _job_log(jid, line.rstrip()[:400])
        p.wait(); return p.returncode
    except Exception as e:
        _job_log(jid, f"exec error: {e}"); return 1

def _finish(jid, ok):
    with _JOB_LOCK:
        if jid in _JOBS: _JOBS[jid]["done"] = True; _JOBS[jid]["ok"] = ok

@app.route("/api/models/add", methods=["POST"])
@require_auth
def api_models_add():
    d = request.get_json(force=True, silent=True) or {}
    repo = (d.get("repo") or "").strip()
    role = (d.get("role") or "").strip()
    mtype = (d.get("type") or "lm").strip()
    if not repo or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]+$", repo):
        return jsonify({"error": "bad repo id"}), 400
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,30}$", role):
        return jsonify({"error": "role: lowercase letters/digits/hyphen, ≤31 chars"}), 400
    jid = secrets.token_hex(4)
    with _JOB_LOCK:
        _JOBS[jid] = {"stage": "queued", "log": [], "done": False, "ok": False, "repo": repo}
    _th.Thread(target=_run_add_job, args=(jid, repo, role, mtype,
               (d.get("tool_parser") or "").strip(), (d.get("reasoning_parser") or "").strip()),
               daemon=True).start()
    return jsonify({"job": jid})

@app.route("/api/models/job/<jid>")
@require_auth
def api_models_job(jid):
    with _JOB_LOCK:
        j = _JOBS.get(jid)
        if not j: return jsonify({"error": "no such job"}), 404
        return jsonify(dict(j))

@app.route("/api/models/remove", methods=["POST"])
@require_auth
def api_models_remove():
    d = request.get_json(force=True, silent=True) or {}
    role = (d.get("role") or "").strip()
    if not SETUP: return jsonify({"error": "installer path unknown"}), 500
    # echo 'n' so the installer keeps the weights (non-interactive)
    try:
        p = subprocess.run(f'echo n | bash {subprocess.list2cmdline([SETUP])} --remove-model {subprocess.list2cmdline([role])}',
                           shell=True, capture_output=True, text=True, timeout=120)
        return jsonify({"ok": p.returncode == 0, "log": (p.stdout + p.stderr)[-2000:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

MODELS_PAGE = r"""<!doctype html><html><head><meta charset=utf-8><title>Models - MLX</title>
<meta name=viewport content="width=device-width,initial-scale=1"><!--NAV_CSS--><style>
*{box-sizing:border-box}body{font:15px system-ui;background:#0b1020;color:#e6edf3;margin:0;padding:0;overflow-y:auto}
a{color:#60a5fa;text-decoration:none}h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;color:#93c5fd;margin:22px 0 8px}
.sub{color:#8b98b8;font-size:13px;margin-bottom:16px}.mono{font-family:ui-monospace,monospace;font-size:12px}
.bar{display:flex;gap:8px}input,select{padding:9px;border-radius:8px;border:1px solid #2a3550;background:#0b1020;color:#e6edf3;font:14px system-ui}
input#q{flex:1}button{border:0;border-radius:8px;padding:8px 13px;font-weight:600;cursor:pointer;font-size:13px}
.go{background:#3b82f6;color:#fff}.rm{background:#7f1d1d;color:#fee2e2}.add{background:#166534;color:#dcfce7}
.card{background:#141b2e;border:1px solid #223052;border-radius:10px;padding:11px 13px;margin:8px 0;display:flex;justify-content:space-between;align-items:center;gap:10px}
.tag{font-size:11px;color:#93c5fd;background:#1e293b;padding:2px 7px;border-radius:20px}
dialog{background:#141b2e;color:#e6edf3;border:1px solid #223052;border-radius:14px;padding:20px;width:min(520px,92vw)}
label{display:block;font-size:13px;margin:10px 0 4px;color:#b6c2da}dialog input,dialog select{width:100%}
.actions{margin-top:16px;display:flex;justify-content:flex-end;gap:8px}.err{color:#f87171;font-size:13px;min-height:16px}
#joblog{font-family:ui-monospace,monospace;font-size:12px;background:#05070f;border:1px solid #223052;border-radius:10px;padding:12px;max-height:340px;overflow:auto;white-space:pre-wrap}
.stage{color:#fbbf24}.warn{color:#fca5a5;font-size:12px}
</style></head><body>
<!--NAV-->
<div style="padding:20px 24px 24px">
<h1>📦 Models</h1>
<div class=sub>Search Hugging Face (MLX only) → download → <b>load-probe</b> (actually runs it) → add to the dropdown. A model that downloads but won't load never gets registered.</div>
<div id=warn class=warn></div>
<div class=bar><input id=q placeholder="search HF for MLX models, e.g. qwen coder, llama, whisper" onkeydown="if(event.key=='Enter')search()"><button class=go onclick=search()>Search</button></div>
<div id=results></div>
<h2>In your local cache <span class=sub>(downloaded but not yet added — one click to probe + register)</span></h2><div id=cached></div>
<h2>Currently registered</h2><div id=current></div>
<dialog id=dlg><h3 id=dt>Add model</h3>
<label>HF repo</label><input id=f_repo readonly>
<label>Role / dropdown name (lowercase)</label><input id=f_role>
<label>Type</label><select id=f_type><option value=lm>lm (text / chat / coder)</option><option value=multimodal>multimodal (vision)</option><option value=embeddings>embeddings</option></select>
<label>tool_call_parser (optional)</label><input id=f_tp placeholder="e.g. qwen3_coder">
<label>reasoning_parser (optional)</label><input id=f_rp placeholder="e.g. qwen3">
<div class=err id=derr></div>
<div class=actions><button class=go style="background:#334155" onclick="dlg.close()">Cancel</button><button class=add onclick=startAdd()>Download → probe → add</button></div>
</dialog>
<dialog id=jdlg><h3>Adding model…</h3><div id=joblog></div>
<div class=actions><button class=go id=jclose onclick="jdlg.close();loadCurrent();loadCached()" disabled>Close</button></div></dialog>
<script>
async function j(u,o){const r=await fetch(u,o);if(r.status==401){location='/login';throw 0;}return r;}
function slug(repo){return repo.split('/').pop().toLowerCase()
  .replace(/-(4bit|8bit|6bit|3bit|mlx|dwq|hf|gguf|instruct|it|chat|unified)\b/g,'')
  .replace(/[^a-z0-9-]+/g,'-').replace(/^-+|-+$/g,'').slice(0,30).replace(/-+$/,'');}
async function search(){
  const q=document.getElementById('q').value.trim(); if(!q)return;
  const res=document.getElementById('results'); res.innerHTML='searching…';
  const d=await(await j('/api/models/search?q='+encodeURIComponent(q))).json();
  if(!d.results.length){res.innerHTML='<div class=sub>no MLX repos found for that query</div>';return;}
  res.innerHTML=''; d.results.forEach(m=>{
    const el=document.createElement('div');el.className='card';
    el.innerHTML=`<div><div class=mono>${m.id}</div><span class=tag>⬇ ${m.downloads}</span> <span class=tag>♥ ${m.likes}</span></div><button class=add>Add</button>`;
    el.querySelector('button').onclick=()=>openAdd(m.id);res.appendChild(el);
  });
}
function openAdd(repo){document.getElementById('derr').textContent='';document.getElementById('f_repo').value=repo;
  document.getElementById('f_role').value=slug(repo);document.getElementById('f_type').value='lm';
  document.getElementById('f_tp').value='';document.getElementById('f_rp').value='';document.getElementById('dlg').showModal();}
async function startAdd(){
  const body={repo:document.getElementById('f_repo').value,role:document.getElementById('f_role').value.trim(),
    type:document.getElementById('f_type').value,tool_parser:document.getElementById('f_tp').value.trim(),
    reasoning_parser:document.getElementById('f_rp').value.trim()};
  const r=await j('/api/models/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json(); if(!r.ok){document.getElementById('derr').textContent=d.error||'error';return;}
  document.getElementById('dlg').close(); poll(d.job);
}
function poll(jid){
  const box=document.getElementById('joblog'),close=document.getElementById('jclose');
  close.disabled=true; box.textContent=''; document.getElementById('jdlg').showModal();
  const t=setInterval(async()=>{
    const d=await(await j('/api/models/job/'+jid)).json();
    box.innerHTML=`<span class=stage>stage: ${d.stage}</span>\n\n`+(d.log||[]).join('\n');
    box.scrollTop=box.scrollHeight;
    if(d.done){clearInterval(t);close.disabled=false;
      box.innerHTML+='\n\n'+(d.ok?'✅ done — added to the dropdown':'❌ failed — see log above (nothing registered)');}
  },1200);
}
async function loadCached(){
  const d=await(await j('/api/models/cached')).json();
  const box=document.getElementById('cached'); box.innerHTML='';
  const pending=(d.cached||[]).filter(m=>!m.registered);
  if(!pending.length){box.innerHTML='<div class=sub>nothing cached that isn\'t already registered</div>';return;}
  pending.forEach(m=>{const el=document.createElement('div');el.className='card';
    el.innerHTML=`<div class=mono>${m.repo}</div><button class=add>Add</button>`;
    el.querySelector('button').onclick=()=>openAdd(m.repo);box.appendChild(el);});
}
async function loadCurrent(){
  const d=await(await j('/api/models')).json();
  document.getElementById('warn').textContent=d.setup_ok?'':'⚠ installer path not recorded — re-run ./mlx-setup.sh --bootstrap to enable adding models.';
  const cur=document.getElementById('current');cur.innerHTML='';
  (d.served||[]).forEach(s=>{const el=document.createElement('div');el.className='card';
    el.innerHTML=`<div class=mono>${s} <span class=tag>loaded</span></div>`;cur.appendChild(el);});
  (d.custom||[]).forEach(m=>{const el=document.createElement('div');el.className='card';
    el.innerHTML=`<div><div class=mono>${m.role} → ${m.repo}</div><span class=tag>${m.type}</span> <span class=tag>custom</span></div><button class=rm>Remove</button>`;
    el.querySelector('button').onclick=async()=>{if(!confirm('Remove '+m.role+'? (weights kept)'))return;
      await j('/api/models/remove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({role:m.role})});loadCurrent();};
    cur.appendChild(el);});
}
loadCurrent();
loadCached();
</script></div></body></html>"""

VISION_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vision · LAW</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<!--NAV_CSS-->
<style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.9);--bdr:rgba(14,165,233,.13);--bdrbrt:rgba(14,165,233,.35);
--blue:#0ea5e9;--purple:#7c3aed;--purple2:#a78bfa;--green:#10b981;--red:#ef4444;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',ui-monospace,monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;
  background-image:radial-gradient(ellipse 70% 50% at 30% -10%,rgba(14,165,233,.08),transparent),
    radial-gradient(ellipse 50% 40% at 80% 0%,rgba(124,58,237,.04),transparent);}
a{color:var(--blue);text-decoration:none}
.vw{display:grid;grid-template-columns:360px 1fr;gap:0;min-height:calc(100vh - 56px)}
@media(max-width:900px){.vw{grid-template-columns:1fr}}
.vc{padding:20px;display:flex;flex-direction:column;gap:14px;
  border-right:1px solid var(--bdr);background:rgba(10,22,40,.6);
  position:sticky;top:56px;max-height:calc(100vh - 56px);overflow-y:auto;
  scrollbar-width:thin;scrollbar-color:rgba(14,165,233,.2) transparent}
@media(max-width:900px){.vc{position:static;max-height:none;border-right:none;border-bottom:1px solid var(--bdr)}}
.sec-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.12em;color:var(--muted);margin-bottom:6px}
.mc{padding:5px 12px;border-radius:20px;border:1px solid var(--bdr);font-size:12px;font-weight:500;
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent;font-family:var(--sans)}
.mc:hover{border-color:var(--blue);color:#7dd3fc}
.mc.active{border-color:var(--blue);background:rgba(14,165,233,.15);color:#7dd3fc}
.drop-zone{border:2px dashed rgba(14,165,233,.2);border-radius:14px;padding:36px 20px;
  text-align:center;cursor:pointer;transition:.25s;position:relative;background:rgba(14,165,233,.02);
  display:flex;flex-direction:column;align-items:center;gap:6px}
.drop-zone:hover,.drop-zone.drag{border-color:var(--blue);background:rgba(14,165,233,.06)}
.drop-zone input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%}
.drop-icon{font-size:38px;opacity:.35}
.drop-txt{font-size:13px;color:var(--muted)}.drop-hint{font-size:11px;color:rgba(148,163,184,.4)}
.prev-box{position:relative;border-radius:10px;overflow:hidden;border:1px solid var(--bdr)}
.prev-box img{width:100%;max-height:200px;object-fit:contain;display:block;background:var(--surf)}
.prev-rm{position:absolute;top:6px;right:6px;background:rgba(2,8,23,.8);border:1px solid rgba(255,255,255,.15);
  border-radius:6px;color:var(--text);cursor:pointer;font-size:11px;padding:3px 8px;backdrop-filter:blur(4px);font-family:var(--sans)}
.prev-rm:hover{background:rgba(239,68,68,.3)}
.vq{width:100%;min-height:90px;padding:12px;border-radius:10px;
  border:1px solid var(--bdr);background:rgba(13,30,53,.8);color:var(--text);
  font:14px var(--sans);resize:vertical;outline:none;transition:.2s;line-height:1.5}
.vq:focus{border-color:var(--blue);box-shadow:0 0 0 2px rgba(14,165,233,.12)}
.hint-row{display:flex;gap:5px;flex-wrap:wrap}
.hint{padding:4px 9px;border-radius:12px;font-size:11px;cursor:pointer;border:1px solid var(--bdr);
  color:var(--muted);transition:.15s;background:transparent;font-family:var(--sans)}
.hint:hover{border-color:var(--blue);color:var(--blue);background:rgba(14,165,233,.06)}
.run-btn{width:100%;padding:14px;border:none;border-radius:10px;cursor:pointer;
  font:600 15px var(--sans);color:#fff;transition:.2s;
  background:linear-gradient(135deg,var(--blue),var(--purple))}
.run-btn:not(:disabled):hover{transform:translateY(-1px);box-shadow:0 4px 20px rgba(14,165,233,.35)}
.run-btn:disabled{opacity:.55;cursor:default;transform:none}
.prog{height:3px;background:rgba(255,255,255,.06);border-radius:2px;overflow:hidden;display:none;margin-top:-4px}
.prog.on{display:block}
.pb{height:100%;background:linear-gradient(90deg,var(--blue),var(--purple),var(--blue));background-size:200% 100%;animation:pb 1.4s linear infinite}
@keyframes pb{0%{background-position:0 0}100%{background-position:200% 0}}
.vst{font-size:11px;font-family:var(--mono);color:var(--muted);min-height:14px}
.vst.err{color:var(--red)}.vst.ok{color:var(--green)}
.vr{padding:20px;display:flex;flex-direction:column;gap:20px;min-width:0}
.result-card{background:var(--card);border:1px solid var(--bdr);border-radius:14px;overflow:hidden;backdrop-filter:blur(12px)}
.rc-img{width:100%;max-height:460px;object-fit:contain;display:none;border-bottom:1px solid var(--bdr);background:var(--surf)}
.rc-ph{display:flex;flex-direction:column;align-items:center;gap:14px;padding:80px 20px;color:var(--muted);text-align:center}
.rc-ph .ico{font-size:56px;opacity:.18}
.rc-ph p{font-size:13px;max-width:280px;line-height:1.6}
.rc-body{padding:18px}
.answer-txt{white-space:pre-wrap;font:13px var(--mono);color:var(--text);line-height:1.7;
  max-height:520px;overflow-y:auto;scrollbar-width:thin;scrollbar-color:rgba(14,165,233,.2) transparent}
.rc-acts{display:flex;gap:8px;padding:12px 16px;border-top:1px solid var(--bdr)}
.rc-btn{padding:7px 14px;border-radius:7px;font-size:12px;font-weight:600;cursor:pointer;
  border:1px solid var(--bdr);background:transparent;color:var(--muted);transition:.15s;font-family:var(--sans)}
.rc-btn:hover{border-color:var(--blue);color:var(--blue)}
</style></head><body>
<!--NAV-->
<div class="vw">
  <aside class="vc">
    <div>
      <div class="sec-lbl">MODEL</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap" id="chips">
        <button class="mc active" data-model="mlx-community/Qwen3-VL-8B-Instruct-4bit" data-note="Qwen3-VL-8B · SOTA · ~5.4 GB · fastest" onclick="setModel(this)">Qwen3-VL-8B</button>
        <button class="mc" data-model="mlx-community/gemma-4-12B-it-4bit" data-note="Gemma-4-12B · Google Vision · ~6.7 GB" onclick="setModel(this)">Gemma-4-12B</button>
        <button class="mc" data-model="mlx-community/gemma-4-31B-4bit" data-note="Gemma-4-31B · Google Vision · ~28.8 GB · best" onclick="setModel(this)">Gemma-4-31B</button>
      </div>
      <div class="vst" id="modelNote" style="margin-top:6px">Qwen3-VL-8B · SOTA · ~5.4 GB · fastest</div>
    </div>
    <div>
      <div class="sec-lbl">IMAGE</div>
      <div class="drop-zone" id="dz" ondragover="doDrag(event,true)" ondragleave="doDrag(event,false)" ondrop="doDrop(event)">
        <input type="file" id="imgFile" accept="image/*" onchange="pickFile(this.files[0])">
        <div class="drop-icon">📸</div>
        <div class="drop-txt">Drag &amp; drop or click to upload</div>
        <div class="drop-hint">PNG · JPG · WebP · GIF supported</div>
      </div>
      <div class="prev-box" id="prevBox" style="display:none;margin-top:10px">
        <img id="prevImg">
        <button class="prev-rm" onclick="clearImg()">✕ Remove</button>
      </div>
    </div>
    <div>
      <div class="sec-lbl">QUESTION</div>
      <textarea class="vq" id="prompt" placeholder="Describe this image in detail."></textarea>
      <div class="hint-row" style="margin-top:8px">
        <button class="hint" onclick="setQ('Describe this image in detail.')">Describe</button>
        <button class="hint" onclick="setQ('Extract all text from this image.')">Extract text</button>
        <button class="hint" onclick="setQ('Identify all objects and their positions.')">Objects</button>
        <button class="hint" onclick="setQ('What does this chart or graph show?')">Read chart</button>
        <button class="hint" onclick="setQ('Count all items visible in this image.')">Count items</button>
        <button class="hint" onclick="setQ('Describe the colors, mood, and composition.')">Mood &amp; style</button>
        <button class="hint" onclick="setQ('Is there any code or data in this image? Extract it.')">Code/data</button>
        <button class="hint" onclick="setQ('Describe what is wrong or unusual in this image.')">Anomalies</button>
      </div>
    </div>
    <button class="run-btn" id="runBtn" onclick="analyze()">👁 Analyze Image ›</button>
    <div class="prog" id="prog"><div class="pb"></div></div>
    <div class="vst" id="status"></div>
  </aside>
  <main class="vr">
    <div class="result-card">
      <img class="rc-img" id="rcImg">
      <div class="rc-ph" id="rcPh">
        <div class="ico">👁</div>
        <p>Upload an image and ask a question. Supports OCR, charts, screenshots, photos, documents, and more. All processing is local — no data leaves your machine.</p>
      </div>
      <div class="rc-body" id="rcBody" style="display:none">
        <div class="answer-txt" id="answer"></div>
      </div>
      <div class="rc-acts" id="rcActs" style="display:none">
        <button class="rc-btn" onclick="copyAnswer()">📋 Copy answer</button>
        <button class="rc-btn" onclick="clearResult()">✕ Clear</button>
      </div>
    </div>
  </main>
</div>
<script>
let selModel='mlx-community/Qwen3-VL-8B-Instruct-4bit',imgFile=null;
function setModel(btn){
  selModel=btn.dataset.model;
  document.querySelectorAll('#chips .mc').forEach(b=>b.classList.toggle('active',b===btn));
  document.getElementById('modelNote').textContent=btn.dataset.note||'';
}
function doDrag(e,on){e.preventDefault();document.getElementById('dz').classList.toggle('drag',on);}
function doDrop(e){
  e.preventDefault();document.getElementById('dz').classList.remove('drag');
  const f=[...(e.dataTransfer.files||[])].find(x=>x.type.startsWith('image/'));
  if(f)pickFile(f);
}
function pickFile(f){
  if(!f)return;imgFile=f;
  document.getElementById('dz').style.display='none';
  document.getElementById('prevBox').style.display='block';
  document.getElementById('prevImg').src=URL.createObjectURL(f);
}
function clearImg(){
  imgFile=null;document.getElementById('imgFile').value='';
  document.getElementById('dz').style.display='flex';
  document.getElementById('prevBox').style.display='none';
}
function setQ(q){document.getElementById('prompt').value=q;}
async function analyze(){
  const st=document.getElementById('status');
  if(!imgFile){st.textContent='Upload an image first.';st.className='vst err';return;}
  const btn=document.getElementById('runBtn');
  btn.disabled=true;document.getElementById('prog').classList.add('on');
  st.textContent='Analyzing… (first run loads model — 30–90s)';st.className='vst';
  document.getElementById('rcPh').style.display='none';
  document.getElementById('rcBody').style.display='none';
  document.getElementById('rcActs').style.display='none';
  const rcImg=document.getElementById('rcImg');
  rcImg.src=URL.createObjectURL(imgFile);rcImg.style.display='block';
  const fd=new FormData();fd.append('image',imgFile);
  fd.append('prompt',document.getElementById('prompt').value||'Describe this image in detail.');
  fd.append('model',selModel);
  try{
    const r=await fetch('/api/vision',{method:'POST',body:fd});
    if(r.status===401){location='/login';return;}
    const d=await r.json();
    document.getElementById('answer').textContent=r.ok?d.answer:'⚠ '+(d.error||'failed');
    document.getElementById('rcBody').style.display='block';
    document.getElementById('rcActs').style.display='flex';
    st.textContent=r.ok?'Analysis complete.':'Error.';st.className=r.ok?'vst ok':'vst err';
  }catch(e){
    document.getElementById('rcPh').style.display='flex';
    rcImg.style.display='none';
    st.textContent='⚠ '+e;st.className='vst err';
  }
  btn.disabled=false;document.getElementById('prog').classList.remove('on');
}
function copyAnswer(){
  const t=document.getElementById('answer').textContent;
  navigator.clipboard.writeText(t).catch(()=>{});
  const b=event.target;const p=b.textContent;b.textContent='Copied!';setTimeout(()=>b.textContent=p,2000);
}
function clearResult(){
  document.getElementById('rcImg').style.display='none';
  document.getElementById('rcPh').style.display='flex';
  document.getElementById('rcBody').style.display='none';
  document.getElementById('rcActs').style.display='none';
  document.getElementById('status').textContent='';document.getElementById('status').className='vst';
}
</script></body></html>"""

CHAT_PAGE = r"""<!doctype html><html lang="en"><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>LAW Chat</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<!--NAV_CSS--><style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.9);--bdr:rgba(14,165,233,.13);
--blue:#0ea5e9;--purple:#7c3aed;--green:#10b981;--red:#ef4444;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
html{height:100%}
body{font-family:var(--sans);background:var(--bg);color:var(--text);height:100vh;height:100dvh;
display:flex;flex-direction:column;overflow:hidden;
background-image:radial-gradient(ellipse 60% 40% at 50% -20%,rgba(14,165,233,.06),transparent);}
a{color:var(--blue);text-decoration:none}
.hdr{display:flex;align-items:center;gap:12px;padding:0 16px;height:52px;
border-bottom:1px solid var(--bdr);background:rgba(2,8,23,.85);backdrop-filter:blur(12px);flex-shrink:0}
.hdr-logo{font-family:var(--mono);font-size:13px;font-weight:600;letter-spacing:.06em;color:var(--text)}
.hdr-logo span{color:var(--blue)}
.hdr-sep{color:var(--bdr);margin:0 4px}
select{padding:5px 10px;border-radius:6px;border:1px solid var(--bdr);background:var(--surf);
color:var(--text);font:13px var(--sans);outline:none;cursor:pointer}
select:focus{border-color:var(--blue)}
.mode-toggle{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--muted);cursor:pointer;
padding:5px 10px;border-radius:6px;border:1px solid var(--bdr);transition:.15s;user-select:none}
.mode-toggle:hover,.mode-toggle.on{background:rgba(14,165,233,.1);border-color:var(--blue);color:var(--blue)}
.clr-btn{margin-left:auto;background:rgba(255,255,255,.04);border:1px solid var(--bdr);border-radius:6px;
padding:5px 10px;color:var(--muted);cursor:pointer;font:12px var(--sans);transition:.15s}
.clr-btn:hover{color:var(--text);border-color:var(--muted)}
.thread{flex:1;overflow-y:auto;min-height:0;padding:20px;display:flex;flex-direction:column;gap:14px;
scrollbar-width:thin;scrollbar-color:rgba(14,165,233,.15) transparent}
.msg-wrap{display:flex;flex-direction:column;animation:fi .25s ease}
.msg-wrap.user{align-items:flex-end}.msg-wrap.ai{align-items:flex-start}
@keyframes fi{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:translateY(0)}}
.bubble{max-width:min(680px,88%);padding:12px 16px;border-radius:14px;line-height:1.55;word-break:break-word}
.bubble.user{background:linear-gradient(135deg,rgba(14,165,233,.22),rgba(124,58,237,.18));
border:1px solid rgba(14,165,233,.28);border-bottom-right-radius:4px}
.bubble.ai{background:var(--card);border:1px solid var(--bdr);border-bottom-left-radius:4px;backdrop-filter:blur(8px)}
.bubble img{max-width:240px;border-radius:8px;display:block;margin-bottom:8px}
.think-box{background:rgba(2,8,23,.8);border:1px solid rgba(124,58,237,.2);border-radius:8px;
padding:8px 12px;margin-bottom:10px;font-family:var(--mono);font-size:11px;color:var(--muted);
max-height:180px;overflow-y:auto;white-space:pre-wrap;line-height:1.5}
details.steps summary{cursor:pointer;font-family:var(--mono);font-size:11px;color:var(--purple);
list-style:none;padding:2px 0;margin-bottom:6px}
details.steps summary::-webkit-details-marker{display:none}
.bubble.ai h2{font-size:17px;margin:.5em 0 .3em}
.bubble.ai h3{font-size:15px;margin:.5em 0 .3em}
.bubble.ai h4{font-size:14px;color:#c4b5fd;margin:.5em 0 .3em}
.bubble.ai p{margin:.4em 0}.bubble.ai ul,.bubble.ai ol{margin:.4em 0;padding-left:1.4em}
.bubble.ai li{margin:.15em 0}.bubble.ai a{color:var(--blue)}
.bubble.ai strong{color:#f1f5f9}
.bubble.ai blockquote{border-left:3px solid var(--blue);margin:.5em 0;padding:.2em 0 .2em .8em;color:var(--muted)}
.bubble.ai pre{background:rgba(2,8,23,.9);border:1px solid rgba(14,165,233,.15);border-radius:8px;
padding:12px;overflow:auto;margin:.5em 0;font-family:var(--mono);font-size:12px}
.bubble.ai code{background:rgba(2,8,23,.6);border:1px solid rgba(14,165,233,.12);
border-radius:4px;padding:1px 5px;font-family:var(--mono);font-size:12px;color:#7dd3fc}
.bubble.ai pre code{background:none;border:0;padding:0;color:#e2e8f0}
.typing{display:flex;gap:4px;align-items:center;padding:4px 0}
.typing span{width:6px;height:6px;border-radius:50%;background:var(--blue);animation:blink 1.2s infinite}
.typing span:nth-child(2){animation-delay:.2s}.typing span:nth-child(3){animation-delay:.4s}
@keyframes blink{0%,80%,100%{opacity:.2}40%{opacity:1}}
.img-chip{display:none;align-items:center;gap:8px;padding:6px 10px;border-radius:8px;
border:1px solid rgba(124,58,237,.3);background:rgba(124,58,237,.08);font-size:12px;margin-bottom:6px}
.img-chip img{height:32px;border-radius:5px}
.img-chip .rm{cursor:pointer;color:var(--red);font-weight:700;font-size:14px;padding:0 4px}
.foot{padding:12px 16px;border-top:1px solid var(--bdr);background:rgba(2,8,23,.8);backdrop-filter:blur(12px);flex-shrink:0}
.inp-row{display:flex;gap:8px;align-items:flex-end}
@media(max-width:640px){
  .hdr{height:44px;padding:0 10px;flex-wrap:nowrap;gap:6px;overflow:hidden}
  .hdr-back,.hdr-logo,.hdr-sep,.note{display:none}
  #model{flex:1;min-width:0;max-width:none!important;font-size:12px;padding:4px 8px}
  .mode-toggle{padding:4px 8px;font-size:11px;flex-shrink:0}
  .clr-btn{padding:4px 8px;font-size:11px;flex-shrink:0;margin-left:0}
  .thread{padding:10px 8px}
  .bubble{max-width:94%;font-size:14px}
  .foot{padding:8px 10px}
  #in{font-size:16px}
}
.att-btn{width:38px;height:38px;border:1px solid var(--bdr);border-radius:8px;background:var(--surf);
color:var(--muted);cursor:pointer;font-size:16px;display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:.15s}
.att-btn:hover{border-color:var(--purple);color:var(--purple)}
#in{flex:1;padding:10px 14px;border-radius:10px;border:1px solid var(--bdr);background:var(--surf);
color:var(--text);font:14px var(--sans);resize:none;outline:none;transition:.2s;min-height:38px;max-height:160px}
#in:focus{border-color:var(--blue);box-shadow:0 0 0 2px rgba(14,165,233,.1)}
.send-btn{width:38px;height:38px;border:none;border-radius:8px;cursor:pointer;
background:linear-gradient(135deg,var(--blue),var(--purple));color:#fff;font-size:18px;
display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:.2s}
.send-btn:hover{opacity:.9;transform:translateY(-1px)}
.send-btn:disabled{opacity:.4;cursor:default;transform:none}
.note{font-family:var(--mono);font-size:10px;color:var(--muted);padding:4px 0 0}
body.drag{outline:3px dashed var(--purple);outline-offset:-4px}
.clr-btn.voice-on{background:rgba(16,185,129,.15);border-color:var(--green);color:var(--green)}
.voice-player{display:none}
.ba-btn{font-size:11px;padding:3px 10px;border-radius:5px;cursor:pointer;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.04);color:var(--muted);margin-top:6px;margin-right:4px;transition:.15s;font-family:var(--sans)}
.ba-btn:hover{background:rgba(255,255,255,.1);color:var(--text)}
.ba-btn.del{border-color:rgba(239,68,68,.3);color:#ef4444;background:rgba(239,68,68,.06)}
.ba-btn.del:hover{background:rgba(239,68,68,.18)}
.ba-btn.speak{float:right}
</style></head><body>
<!--NAV-->
<div class="hdr">
<a class="hdr-back" href="/">&#8592;</a>
<span class="hdr-logo"><span>LAW</span> CHAT</span>
<span class="hdr-sep">|</span>
<div class="mode-toggle on" id="modeBtn" onclick="toggleMode()">&#127760; Agent</div>
<select id=model style="max-width:200px"></select>
<span class="note" id="note"></span>
<button class="clr-btn" id="voiceBtn" onclick="toggleVoiceMode()" title="Voice mode: auto-speak agent responses">&#127908; Voice</button>
<button class="clr-btn" onclick="msgs=[];render()">Clear</button>
</div>
<div class="thread" id=thread></div>
<div class="foot">
<div class="img-chip" id=chip><img id=chipimg><span id=chipname></span><span class="rm" onclick="clearImg()">&#10005;</span></div>
<div class="inp-row">
<input type=file id=file accept="image/*" style="display:none" onchange="pickImg(this.files[0])">
<button class="att-btn" onclick="document.getElementById('file').click()" title="Attach image">&#128206;</button>
<textarea id=in rows=1 placeholder="Message&#x2026; (Enter to send, Shift+Enter for newline)" onkeydown="key(event)" oninput="autosize(this)"></textarea>
<button class="send-btn" id=sendbtn onclick=send()>&#8593;</button>
</div>
<div class="note" id="note2"></div>
</div>
<script>
let msgs=[],busy=false,img=null,agentOn=true;
const CHAT_KEY='law_chat_v2';
const IMG_TRIGGER=/^(generate|create|make|draw|show me|give me|produce)\s+(a |an |some )?(image|photo|picture|illustration|art|drawing|painting|render|visualization) of (.+)/i;
function autosize(ta){ta.style.height='auto';ta.style.height=Math.min(ta.scrollHeight,160)+'px';}
async function j(u,o){const r=await fetch(u,o);if(r.status==401){location='/login';throw 0;}return r;}
function saveChatState(){
  try{
    const savable=msgs.filter(m=>m.content&&m.content!=='__typing__').slice(-60).map(m=>{
      const c={...m};if(c.image&&c.image.startsWith('blob:'))delete c.image;return c;});
    sessionStorage.setItem(CHAT_KEY,JSON.stringify({msgs:savable,agentOn}));
  }catch(e){}
}
function restoreChatState(){
  try{
    const saved=JSON.parse(sessionStorage.getItem(CHAT_KEY)||'{}');
    if(saved.msgs&&saved.msgs.length){
      msgs=saved.msgs;
      if(saved.agentOn!==undefined&&saved.agentOn!==agentOn){
        agentOn=saved.agentOn;
        const b=document.getElementById('modeBtn');
        b.classList.toggle('on',agentOn);b.innerHTML=agentOn?'&#127760; Agent':'&#9889; Direct';
      }
      render();
    }
  }catch(e){}
}
function toggleMode(){agentOn=!agentOn;const b=document.getElementById('modeBtn');
b.classList.toggle('on',agentOn);b.innerHTML=(agentOn?'&#127760; Agent':'&#9889; Direct');loadDropdown();}
async function loadDropdown(){
const sel=document.getElementById('model'),nt=document.getElementById('note');
if(agentOn){
const d=await(await j('/api/personas')).json();
const names=(d.personas||[]).map(p=>p.name);
sel.innerHTML=names.map(n=>`<option>${n}</option>`).join('')||'<option>orchestrator</option>';
if(names.includes('orchestrator'))sel.value='orchestrator';
nt.textContent='agent mode: tools, web search, file access';
}else{
const d=await(await j('/api/models')).json();
const list=(d.gateway||[]).filter(x=>!x.startsWith('embed'));
sel.innerHTML=list.map(x=>`<option>${x}</option>`).join('')||'<option>no models</option>';
nt.textContent=list.length?'direct: fast, no tools':'gateway offline';
}
}
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function fmt(raw){
raw=(raw||'').replace(/\r/g,'');
const fence=[],ic=[];
raw=raw.replace(/```(?:[\w-]*)\n?([\s\S]*?)```/g,(m,c)=>{fence.push(c.replace(/\n$/,''));return '\u0000F'+(fence.length-1)+'\u0000';});
raw=raw.replace(/`([^`\n]+)`/g,(m,c)=>{ic.push(c);return '\u0000C'+(ic.length-1)+'\u0000';});
const rc=s=>s.replace(/\u0000C(\d+)\u0000/g,(m,n)=>'<code>'+esc(ic[+n])+'</code>');
const inl=s=>{s=esc(s);
s=s.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
s=s.replace(/(^|[^*])\*([^*\n]+)\*/g,'$1<em>$2</em>');
s=s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,'<a href="$2" target=_blank rel=noopener>$1</a>');
return rc(s);};
const L=raw.split('\n'),out=[];let i=0;
const isBlk=s=>/^(#{1,4})\s|^\s*[-*+]\s|^\s*\d+\.\s|^\u0000F\d+\u0000\s*$|^>\s?/.test(s);
while(i<L.length){
let ln=L[i];
const f=ln.trim().match(/^\u0000F(\d+)\u0000$/);
if(f){out.push('<pre><code>'+esc(fence[+f[1]])+'</code></pre>');i++;continue;}
const h=ln.match(/^(#{1,4})\s+(.*)$/);
if(h){const lv=Math.min(h[1].length+1,6);out.push('<h'+lv+'>'+inl(h[2])+'</h'+lv+'>');i++;continue;}
if(/^\s*[-*+]\s+/.test(ln)){let it=[];while(i<L.length&&/^\s*[-*+]\s+/.test(L[i])){it.push('<li>'+inl(L[i].replace(/^\s*[-*+]\s+/,''))+'</li>');i++;}out.push('<ul>'+it.join('')+'</ul>');continue;}
if(/^\s*\d+\.\s+/.test(ln)){let it=[];while(i<L.length&&/^\s*\d+\.\s+/.test(L[i])){it.push('<li>'+inl(L[i].replace(/^\s*\d+\.\s+/,''))+'</li>');i++;}out.push('<ol>'+it.join('')+'</ol>');continue;}
if(/^>\s?/.test(ln)){let q=[];while(i<L.length&&/^>\s?/.test(L[i])){q.push(inl(L[i].replace(/^>\s?/,'')));i++;}out.push('<blockquote>'+q.join('<br>')+'</blockquote>');continue;}
if(ln.trim()===''){i++;continue;}
let p=[];while(i<L.length&&L[i].trim()!==''&&!isBlk(L[i])){p.push(inl(L[i]));i++;}
out.push('<p>'+p.join('<br>')+'</p>');
}
return out.join('');
}
function makeBubble(m){
const wrap=document.createElement('div');wrap.className='msg-wrap '+(m.role==='user'?'user':'ai');
const b=document.createElement('div');b.className='bubble '+(m.role==='user'?'user':'ai');
let h='';
if(m.image)h='<img src="'+m.image+'">';
if(m.role==='user'){h+=esc(m.content||'');}
else{
if(m.steps&&m.steps.length){
h+='<details class=steps><summary>&#9654; Thinking ('+m.steps.length+' steps)</summary><div class=think-box>'+esc(m.steps.join('\n'))+'</div></details>';
}
if(m.content==='__typing__'){h+='<div class=typing><span></span><span></span><span></span></div>';}
else{h+=fmt(m.content||'');}
if(m.imageResult){
  const fname=(m.imageResult.match(/\/api\/image-file\/([^?]+)/)||[])[1]||'';
  h+='<img src="'+m.imageResult+'" style="max-width:100%;max-height:380px;border-radius:10px;margin-top:10px;display:block;border:1px solid rgba(14,165,233,.2);cursor:pointer" onclick="window.open(this.src)">';
  if(fname)h+='<button class="ba-btn del" onclick="delChatImg(this,\''+fname+'\')">🗑 Delete from disk</button>';
}
if(m.content&&m.content!=='__typing__'){
  const enc=encodeURIComponent(m.content);
  h+='<button class="ba-btn speak" data-speak="'+enc+'" onclick="speakTxt(this)">🔊</button>';
}
}
b.innerHTML=h;wrap.appendChild(b);return wrap;
}
function render(){const t=document.getElementById('thread');t.innerHTML='';
msgs.forEach(m=>t.appendChild(makeBubble(m)));t.scrollTop=t.scrollHeight;saveChatState();return t;}
function key(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send();}}
function pickImg(f){if(!f)return;img=f;
document.getElementById('chip').style.display='flex';
document.getElementById('chipimg').src=URL.createObjectURL(f);
document.getElementById('chipname').textContent=f.name.slice(0,24);}
function clearImg(){img=null;document.getElementById('file').value='';document.getElementById('chip').style.display='none';}
document.addEventListener('dragover',e=>{e.preventDefault();document.body.classList.add('drag');});
document.addEventListener('dragleave',e=>{if(!e.relatedTarget)document.body.classList.remove('drag');});
document.addEventListener('drop',e=>{e.preventDefault();document.body.classList.remove('drag');
const f=[...(e.dataTransfer.files||[])].find(x=>x.type.startsWith('image/'));if(f)pickImg(f);});
async function send(){
if(busy)return;
const inp=document.getElementById('in'),text=inp.value.trim();
if(!text&&!img)return;
busy=true;document.getElementById('sendbtn').disabled=true;
const imgM=!img&&text.match(IMG_TRIGGER);
if(imgM)await imageGenTurn(text,imgM[4]||text.replace(IMG_TRIGGER,'').trim());
else if(img)await visionTurn(text);
else if(agentOn)await agentTurn(text);
else await chatTurn(text);
busy=false;document.getElementById('sendbtn').disabled=false;
}
async function imageGenTurn(text,subject){
const inp=document.getElementById('in');
inp.value='';autosize(inp);
msgs.push({role:'user',content:text});
const a={role:'assistant',content:'__typing__',steps:['🎨 Generating image from prompt…']};msgs.push(a);
const t=render();
function paint(){const prev=t.lastChild;prev.replaceWith(makeBubble(a));t.scrollTop=t.scrollHeight;}
try{
const r=await j('/api/imagine',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({prompt:subject,model:'qwen',steps:20,width:1024,height:1024})});
const d=await r.json();
if(r.ok){
  const url='/api/image-file/'+d.file+'?t='+Date.now();
  a.content='Here\'s your generated image:';a.imageResult=url;a.steps=[];
}else{
  a.content='⚠ Image generation failed: '+(d.error||'failed');a.steps=[];
}
}catch(e){a.content='Error: '+e;a.steps=[];}
paint();saveChatState();
}
async function agentTurn(text){
const persona=document.getElementById('model').value;
document.getElementById('in').value='';autosize(document.getElementById('in'));
const hist=msgs.filter(x=>x.content&&x.content!=='__typing__'&&(x.role==='user'||x.role==='assistant'))
.map(x=>({role:x.role,content:x.content}));
msgs.push({role:'user',content:text});
const a={role:'assistant',content:'__typing__',steps:[]};msgs.push(a);
const t=render();
function paint(){const prev=t.lastChild;prev.replaceWith(makeBubble(a));t.scrollTop=t.scrollHeight;}
try{
const r=await j('/api/agent-chat',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({persona,message:text,history:hist})});
if(r.status===429){a.content='Agent busy — try again in a moment';a.steps=[];paint();return;}
const reader=r.body.getReader(),dec=new TextDecoder();let buf='';a.steps=[];
while(true){
const{done,value}=await reader.read();if(done)break;
buf+=dec.decode(value,{stream:true});let i;
while((i=buf.indexOf('\n'))>=0){
const ln=buf.slice(0,i);buf=buf.slice(i+1);if(!ln.trim())continue;
let o;try{o=JSON.parse(ln);}catch(e){continue;}
if(o.type==='trace'){a.steps.push(o.text);a.content='__typing__';}
else if(o.type==='answer'){a.content=o.text;}
paint();
}
}
if(a.content==='__typing__'||!a.content){a.content='[no answer]';}paint();saveChatState();autoSpeak(a.content);
}catch(e){a.content='Error: '+e;a.steps=[];paint();saveChatState();}
}
async function chatTurn(text){
const model=document.getElementById('model').value;
document.getElementById('in').value='';autosize(document.getElementById('in'));
msgs.push({role:'user',content:text});
const a={role:'assistant',content:'__typing__'};msgs.push(a);
const t=render();
try{
const r=await j('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({model,messages:msgs.filter(m=>m.content&&m.content!=='__typing__').slice(0,-1)})});
const reader=r.body.getReader(),dec=new TextDecoder();let acc='';
while(true){
const{done,value}=await reader.read();if(done)break;
acc+=dec.decode(value,{stream:true});a.content=acc;
const nb=makeBubble(a);t.lastChild.replaceWith(nb);t.scrollTop=t.scrollHeight;
}
if(!acc){a.content='[no output]';t.lastChild.replaceWith(makeBubble(a));}
saveChatState();autoSpeak(a.content);
}catch(e){a.content='Error: '+e;t.lastChild.replaceWith(makeBubble(a));saveChatState();}
}
async function visionTurn(text){
const f=img,prompt=text||'Describe this image in detail.';
const url=URL.createObjectURL(f);document.getElementById('in').value='';clearImg();
autosize(document.getElementById('in'));
msgs.push({role:'user',content:prompt,image:url});
const a={role:'assistant',content:'__typing__'};msgs.push(a);
const t=render();
try{
const fd=new FormData();fd.append('image',f);fd.append('prompt',prompt);
const r=await j('/api/vision',{method:'POST',body:fd}),d=await r.json();
a.content=r.ok?d.answer:'Error: '+(d.error||'failed');
}catch(e){a.content='Error: '+e;}
t.lastChild.replaceWith(makeBubble(a));t.scrollTop=t.scrollHeight;saveChatState();autoSpeak(a.content);
}
// ── Voice Mode (auto-TTS agent responses via Kokoro backend) ─────────────────
let voiceMode=false;
const voiceAudio=new Audio();
let _ttsCtrl=null; // single AbortController for all TTS fetches — cancels stale requests
function _cancelTTS(){if(_ttsCtrl){_ttsCtrl.abort();_ttsCtrl=null;}voiceAudio.pause();voiceAudio.src='';}
function toggleVoiceMode(){
  voiceMode=!voiceMode;
  const btn=document.getElementById('voiceBtn');
  btn.classList.toggle('voice-on',voiceMode);
  btn.innerHTML=voiceMode?'&#127908; Voice ON':'&#127908; Voice';
  if(!voiceMode){_cancelTTS();}
}
async function autoSpeak(text){
  if(!voiceMode||!text||text==='__typing__')return;
  const clean=text.replace(/```[\s\S]*?```/g,'code block').replace(/`[^`]+`/g,'').replace(/[*_#>]/g,'').trim();
  if(!clean)return;
  _cancelTTS();
  _ttsCtrl=new AbortController();
  const sig=_ttsCtrl.signal;
  try{
    const r=await fetch('/api/tts',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text:clean.slice(0,3000),voice:'af_heart',speed:1.0}),signal:sig});
    if(!r.ok||sig.aborted)return;
    const d=await r.json();
    if(!d.file||sig.aborted)return;
    voiceAudio.src='/api/audio-file/'+d.file+'?t='+Date.now();
    voiceAudio.play().catch(()=>{});
  }catch(e){}
}
async function speakTxt(btn){
  _cancelTTS();
  speechSynthesis.cancel();
  document.querySelectorAll('.ba-btn.speak').forEach(b=>{b.textContent='🔊';});
  if(btn.textContent.includes('Stop'))return;
  const raw=decodeURIComponent(btn.dataset.speak||'').trim();
  if(!raw)return;
  const clean=raw.replace(/```[\s\S]*?```/g,'code block').replace(/`[^`]+`/g,'').replace(/[*_#>\[\]]/g,'').trim();
  if(!clean)return;
  _ttsCtrl=new AbortController();
  const sig=_ttsCtrl.signal;
  try{
    btn.textContent='⏳';
    const r=await fetch('/api/tts',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text:clean.slice(0,3000),voice:'af_heart',speed:1.0}),signal:sig});
    if(!r.ok||sig.aborted){btn.textContent='🔊';return;}
    const d=await r.json();
    if(!d.file||sig.aborted){btn.textContent='🔊';return;}
    btn.textContent='⏹ Stop';
    voiceAudio.src='/api/audio-file/'+d.file+'?t='+Date.now();
    voiceAudio.onended=()=>{btn.textContent='🔊';_ttsCtrl=null;};
    voiceAudio.play().catch(()=>{btn.textContent='🔊';});
  }catch(e){if(e.name!=='AbortError')btn.textContent='🔊';}
}
async function delChatImg(btn,fname){
  if(!confirm('Delete '+fname+' from this machine?'))return;
  const r=await j('/api/delete-file',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:fname,kind:'image'})});
  if(r.ok){
    const idx=msgs.findIndex(m=>m.imageResult&&m.imageResult.includes(fname));
    if(idx>=0)msgs.splice(idx,1);
    render();
  }else{try{const d=await r.json();alert('Delete failed: '+(d.error||'unknown'));}catch(e){alert('Delete failed');}}
}
(async()=>{await loadDropdown();restoreChatState();})();
// P6-2: mic input (browser SpeechRecognition)
const SpeechRec=window.SpeechRecognition||window.webkitSpeechRecognition;
if(SpeechRec){
  const micBtn=document.createElement('button');
  micBtn.className='att-btn';micBtn.title='Voice input';micBtn.innerHTML='🎙';
  micBtn.style.cssText='';
  let rec=null,recording=false,_micLastT='';
  micBtn.onclick=function(){
    if(recording){rec&&rec.stop();recording=false;micBtn.innerHTML='🎙';micBtn.style.borderColor='';return;}
    rec=new SpeechRec();rec.lang='en-US';rec.interimResults=false;rec.continuous=false;
    _micLastT='';
    rec.onresult=e=>{
      let t='';
      for(let i=e.resultIndex;i<e.results.length;i++){if(e.results[i].isFinal)t+=e.results[i][0].transcript;}
      t=t.trim();
      if(!t||t===_micLastT)return;   // guard against webkit double-fire
      _micLastT=t;
      const inp=document.getElementById('in');
      inp.value=(inp.value?(inp.value+' '+t):t).trim();
      autosize(inp);
    };
    rec.onend=()=>{recording=false;micBtn.innerHTML='🎙';micBtn.style.borderColor='';_micLastT='';};
    rec.start();recording=true;micBtn.innerHTML='🔴';micBtn.style.borderColor='#ef4444';
  };
  document.querySelector('.inp-row').insertBefore(micBtn,document.getElementById('in'));
}
</script></body></html>"""


IMAGINE_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Create · LAW</title>
<!--NAV_CSS-->
<style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.9);--bdr:rgba(14,165,233,.13);--bdrbrt:rgba(14,165,233,.35);
--purple:#7c3aed;--purple2:#a78bfa;--blue:#0ea5e9;--green:#10b981;--red:#ef4444;--amber:#f59e0b;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',ui-monospace,monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;
  background-image:radial-gradient(ellipse 70% 50% at 30% -10%,rgba(124,58,237,.1),transparent),
    radial-gradient(ellipse 50% 40% at 80% 0%,rgba(14,165,233,.06),transparent);}
a{color:var(--blue);text-decoration:none}
/* ── page layout ── */
.ig-wrap{display:grid;grid-template-columns:380px 1fr;gap:0;min-height:calc(100vh - 56px)}
@media(max-width:900px){.ig-wrap{grid-template-columns:1fr;grid-template-rows:auto 1fr}}
/* ── left control panel ── */
.ig-controls{padding:20px;display:flex;flex-direction:column;gap:14px;
  border-right:1px solid var(--bdr);background:rgba(10,22,40,.6);
  position:sticky;top:56px;max-height:calc(100vh - 56px);overflow-y:auto;
  scrollbar-width:thin;scrollbar-color:rgba(14,165,233,.2) transparent}
@media(max-width:900px){.ig-controls{position:static;max-height:none;border-right:none;border-bottom:1px solid var(--bdr)}}
.sec-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.12em;color:var(--muted);margin-bottom:6px}
/* model chips */
.model-chips{display:flex;gap:6px;flex-wrap:wrap}
.mc{padding:5px 12px;border-radius:20px;border:1px solid var(--bdr);font-size:12px;font-weight:500;
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent;font-family:var(--sans)}
.mc:hover{border-color:var(--purple);color:var(--purple2)}
.mc.active{border-color:var(--purple);background:rgba(124,58,237,.15);color:var(--purple2)}
/* prompt */
.ig-prompt{width:100%;min-height:120px;padding:12px;border-radius:10px;
  border:1px solid var(--bdr);background:rgba(13,30,53,.8);color:var(--text);
  font:14px var(--sans);resize:vertical;outline:none;transition:.2s;line-height:1.5}
.ig-prompt:focus{border-color:var(--purple);box-shadow:0 0 0 2px rgba(124,58,237,.12)}
/* style presets */
.presets{display:flex;gap:5px;flex-wrap:wrap}
.preset{padding:4px 10px;border-radius:14px;font-size:11px;cursor:pointer;border:1px solid var(--bdr);
  color:var(--muted);transition:.15s;background:transparent;font-family:var(--sans)}
.preset:hover{border-color:var(--blue);color:var(--blue);background:rgba(14,165,233,.06)}
/* resolution presets */
.res-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
.res-btn{display:flex;flex-direction:column;align-items:center;gap:4px;padding:8px 4px;
  border-radius:8px;border:1px solid var(--bdr);cursor:pointer;color:var(--muted);
  background:transparent;transition:.15s;font-family:var(--sans)}
.res-btn:hover{border-color:var(--blue);color:var(--blue)}
.res-btn.active{border-color:var(--purple);background:rgba(124,58,237,.12);color:var(--purple2)}
.res-icon{display:flex;align-items:flex-end;justify-content:center;height:28px}
.res-icon div{background:currentColor;border-radius:2px;opacity:.8}
.res-lbl{font-size:10px;font-family:var(--mono)}
/* steps slider */
.slider-wrap{display:flex;align-items:center;gap:10px}
.slider-wrap input[type=range]{flex:1;-webkit-appearance:none;height:4px;border-radius:2px;
  background:linear-gradient(90deg,var(--purple) var(--pct,50%),rgba(255,255,255,.1) var(--pct,50%));
  outline:none;cursor:pointer}
.slider-wrap input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;
  border-radius:50%;background:var(--purple);box-shadow:0 0 6px rgba(124,58,237,.5)}
.slider-val{font-family:var(--mono);font-size:13px;color:var(--purple2);min-width:22px;text-align:right}
/* seed row */
.seed-row{display:flex;gap:8px}
.seed-inp{flex:1;padding:8px 10px;border-radius:8px;border:1px solid var(--bdr);
  background:rgba(13,30,53,.8);color:var(--text);font:13px var(--mono);outline:none;transition:.2s}
.seed-inp:focus{border-color:var(--blue)}
.seed-btn{padding:8px 10px;border-radius:8px;border:1px solid var(--bdr);background:transparent;
  color:var(--muted);cursor:pointer;font-size:13px;transition:.15s;font-family:var(--sans)}
.seed-btn:hover{border-color:var(--blue);color:var(--blue)}
/* neg prompt */
.adv-toggle{font-size:12px;color:var(--muted);cursor:pointer;display:flex;align-items:center;gap:5px;
  padding:4px 0;border:none;background:transparent;font-family:var(--sans)}
.adv-toggle:hover{color:var(--text)}.adv-arrow{transition:.2s}.adv-arrow.open{transform:rotate(90deg)}
.adv-panel{display:none;flex-direction:column;gap:8px;padding-top:6px}
.adv-panel.open{display:flex}
.neg-inp{width:100%;min-height:60px;padding:9px;border-radius:8px;border:1px solid var(--bdr);
  background:rgba(13,30,53,.8);color:var(--text);font:13px var(--sans);resize:vertical;outline:none;transition:.2s}
.neg-inp:focus{border-color:var(--red)}
/* lic note */
.lic-note{font-size:11px;color:var(--muted);font-family:var(--mono)}
/* mode tabs */
.mode-tabs{display:flex;border-radius:8px;overflow:hidden;border:1px solid var(--bdr);margin-bottom:4px}
.mode-tab{flex:1;padding:9px;border:none;cursor:pointer;font:600 12px var(--sans);
  background:transparent;color:var(--muted);transition:.15s}
.mode-tab.active{background:rgba(124,58,237,.2);color:var(--purple2)}
.mode-tab:hover:not(.active){background:rgba(255,255,255,.04);color:var(--text)}
/* edit source drop */
.edit-dz{border:2px dashed rgba(14,165,233,.2);border-radius:10px;padding:18px;
  text-align:center;cursor:pointer;transition:.2s;font-size:12px;color:var(--muted);position:relative}
.edit-dz:hover{border-color:var(--blue);background:rgba(14,165,233,.04)}
.edit-dz input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%}
.edit-prev{max-width:100%;max-height:140px;border-radius:8px;display:none;margin-top:8px;border:1px solid var(--bdr)}
.edit-chips{display:flex;gap:6px}
.ec{padding:5px 12px;border-radius:14px;border:1px solid var(--bdr);font-size:12px;
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent;font-family:var(--sans)}
.ec.active{border-color:var(--purple);background:rgba(124,58,237,.15);color:var(--purple2)}
.ec:hover{border-color:var(--blue);color:#7dd3fc}
/* generate button */
.gen-btn{width:100%;padding:14px;border:none;border-radius:10px;cursor:pointer;
  font:600 15px var(--sans);color:#fff;position:relative;overflow:hidden;transition:.2s;margin-top:4px;
  background:linear-gradient(135deg,var(--purple),#6d28d9)}
.gen-btn:not(:disabled):hover{transform:translateY(-1px);box-shadow:0 4px 20px rgba(124,58,237,.4)}
.gen-btn:disabled{opacity:.6;cursor:default;transform:none}
.gen-btn .btn-txt{position:relative;z-index:1}
.gen-btn .btn-glow{position:absolute;inset:0;background:linear-gradient(135deg,rgba(167,139,250,.3),transparent);
  opacity:0;transition:.3s}
.gen-btn:not(:disabled):hover .btn-glow{opacity:1}
/* progress bar */
.progress-bar{height:3px;width:100%;background:rgba(255,255,255,.06);border-radius:2px;overflow:hidden;
  display:none;margin-top:-4px}
.progress-bar.active{display:block}
.pb-fill{height:100%;border-radius:2px;background:linear-gradient(90deg,var(--purple),var(--blue),var(--purple));
  background-size:200% 100%;animation:pbAnim 1.5s linear infinite;width:100%}
@keyframes pbAnim{0%{background-position:0 0}100%{background-position:200% 0}}
/* ── right panel ── */
.ig-right{padding:20px;display:flex;flex-direction:column;gap:20px;min-width:0}
/* result area */
.result-area{border-radius:14px;border:1px solid var(--bdr);background:var(--card);
  overflow:hidden;position:relative;min-height:200px;display:flex;align-items:center;justify-content:center}
.result-placeholder{display:flex;flex-direction:column;align-items:center;gap:12px;padding:60px 20px;
  color:var(--muted);text-align:center}
.result-placeholder .big{font-size:48px;opacity:.3}
.result-placeholder p{font-size:13px;max-width:280px;line-height:1.5}
.result-img{width:100%;display:block;border-radius:14px}
.result-overlay{position:absolute;bottom:0;left:0;right:0;padding:12px 16px;
  background:linear-gradient(transparent,rgba(2,8,23,.9));
  display:flex;align-items:center;gap:8px;opacity:0;transition:.2s}
.result-area:hover .result-overlay{opacity:1}
.res-act{padding:6px 12px;border-radius:7px;font-size:12px;font-weight:600;cursor:pointer;
  border:1px solid rgba(255,255,255,.15);background:rgba(2,8,23,.7);color:var(--text);
  backdrop-filter:blur(8px);transition:.15s;font-family:var(--sans)}
.res-act:hover{background:rgba(255,255,255,.1)}
.res-stats{font-family:var(--mono);font-size:10px;color:var(--muted);margin-left:auto}
/* status / error */
.ig-status{font-size:13px;color:var(--muted);min-height:18px;font-family:var(--mono)}
.ig-status.error{color:var(--red)}
.ig-status.ok{color:var(--green)}
/* gallery */
.gallery-header{display:flex;align-items:center;gap:10px}
.gallery-ttl{font-family:var(--mono);font-size:11px;letter-spacing:.1em;color:var(--muted)}
.gallery-count{font-family:var(--mono);font-size:10px;color:var(--muted);background:rgba(255,255,255,.06);
  padding:2px 7px;border-radius:10px}
.gallery-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px}
@media(max-width:600px){.gallery-grid{grid-template-columns:repeat(auto-fill,minmax(100px,1fr))}}
.gal-item{position:relative;border-radius:8px;overflow:hidden;cursor:pointer;
  border:1px solid var(--bdr);aspect-ratio:1;background:var(--surf);transition:.2s}
.gal-item:hover{border-color:var(--bdrbrt);transform:scale(1.02);z-index:2}
.gal-item img{width:100%;height:100%;object-fit:cover;display:block}
.gal-item .gal-overlay{position:absolute;inset:0;background:linear-gradient(transparent 40%,rgba(2,8,23,.92));
  opacity:0;transition:.2s;display:flex;flex-direction:column;justify-content:flex-end;padding:8px}
.gal-item:hover .gal-overlay{opacity:1}
.gal-prompt{font-size:10px;color:var(--text);line-height:1.3;
  display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.gal-dl{position:absolute;top:6px;right:6px;width:24px;height:24px;border-radius:5px;
  background:rgba(2,8,23,.7);color:var(--text);display:flex;align-items:center;justify-content:center;
  font-size:12px;text-decoration:none;opacity:0;transition:.2s;backdrop-filter:blur(4px)}
.gal-del{position:absolute;top:6px;left:6px;width:24px;height:24px;border-radius:5px;border:none;
  background:rgba(239,68,68,.75);color:#fff;display:flex;align-items:center;justify-content:center;
  font-size:11px;cursor:pointer;opacity:0;transition:.2s;backdrop-filter:blur(4px)}
.gal-item:hover .gal-dl,.gal-item:hover .gal-del{opacity:1}
.info-btn{position:absolute;top:6px;left:34px;width:22px;height:22px;border-radius:50%;border:1px solid rgba(148,163,184,.3);
  background:rgba(15,23,42,.7);color:rgba(148,163,184,.8);font-size:11px;cursor:pointer;opacity:0;
  transition:.2s;display:flex;align-items:center;justify-content:center;backdrop-filter:blur(4px);z-index:5}
.gal-item:hover .info-btn{opacity:1}
#mediaInfo{position:fixed;z-index:9999;max-width:320px;background:#0f172a;
  border:1px solid rgba(100,116,139,.35);border-radius:10px;padding:12px 14px;
  font-family:var(--mono);font-size:11px;color:var(--text);line-height:1.7;
  box-shadow:0 8px 24px rgba(0,0,0,.6);display:none;word-break:break-word;white-space:pre-wrap}
/* lightbox */
.lb{display:none;position:fixed;inset:0;z-index:999;background:rgba(2,8,23,.92);
  backdrop-filter:blur(12px);align-items:center;justify-content:center;padding:20px}
.lb.open{display:flex}
.lb-inner{position:relative;max-width:min(90vw,1200px);max-height:90vh}
.lb-img{max-width:100%;max-height:90vh;border-radius:12px;display:block;
  box-shadow:0 24px 80px rgba(0,0,0,.6)}
.lb-close{position:absolute;top:-12px;right:-12px;width:32px;height:32px;border-radius:50%;
  background:rgba(255,255,255,.1);border:1px solid rgba(255,255,255,.2);color:var(--text);
  cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:16px;
  transition:.15s;font-family:var(--sans)}
.lb-close:hover{background:rgba(255,255,255,.2)}
.lb-actions{position:absolute;bottom:-44px;left:0;right:0;display:flex;justify-content:center;gap:8px}
.lb-btn{padding:6px 16px;border-radius:7px;font-size:12px;font-weight:600;cursor:pointer;
  border:1px solid rgba(255,255,255,.15);background:rgba(10,22,40,.8);color:var(--text);
  backdrop-filter:blur(8px);font-family:var(--sans)}
.lb-btn:hover{background:rgba(255,255,255,.1)}
</style></head><body>
<div id="mediaInfo"></div>
<!--NAV-->
<div class="ig-wrap">
  <!-- LEFT: Controls -->
  <aside class="ig-controls">
    <div class="mode-tabs">
      <button class="mode-tab active" id="tab-gen" onclick="setMode('gen')">✦ Generate</button>
      <button class="mode-tab" id="tab-edit" onclick="setMode('edit')">✎ Edit Image</button>
    </div>
    <div id="gen-section">
      <div class="sec-lbl">MODEL</div>
      <div class="model-chips">
        <button class="mc active" data-model="qwen" onclick="setModel(this)">Qwen-Image 20B</button>
        <button class="mc" data-model="ernie" onclick="setModel(this)">ERNIE-Image 8B</button>
        <button class="mc" data-model="z-image-turbo" onclick="setModel(this)">Z-Image Turbo</button>
      </div>
      <div class="lic-note" id="licNote" style="margin-top:6px">Qwen/Qwen-Image 20.4B · 4-bit · Apache-2.0 · best quality</div>
    </div>
    <div id="edit-section" style="display:none">
      <div class="sec-lbl">SOURCE IMAGE</div>
      <div class="edit-dz" id="editDz">
        <input type="file" id="editFile" accept="image/*" onchange="pickEditFile(this.files[0])">
        <div id="editDzTxt">📁 Upload image to edit</div>
        <img id="editPrev" class="edit-prev">
      </div>
      <div class="sec-lbl" style="margin-top:10px">EDIT STRENGTH</div>
      <div class="edit-chips">
        <button class="ec" data-str="0.35" onclick="setEC(this)">Subtle</button>
        <button class="ec active" data-str="0.65" onclick="setEC(this)">Moderate</button>
        <button class="ec" data-str="0.85" onclick="setEC(this)">Strong</button>
      </div>
    </div>

    <div>
      <div class="sec-lbl">PROMPT</div>
      <textarea class="ig-prompt" id="prompt" placeholder="a futuristic city skyline at sunset with flying cars and holographic billboards, cinematic lighting, 8k detail…"></textarea>
    </div>

    <div>
      <div class="sec-lbl">STYLE</div>
      <div class="presets" id="presets">
        <button class="preset" data-append=", photorealistic, DSLR, 4k sharp" onclick="addPreset(this)">Photorealistic</button>
        <button class="preset" data-append=", cinematic film still, anamorphic, color graded" onclick="addPreset(this)">Cinematic</button>
        <button class="preset" data-append=", anime illustration, cel shaded, Studio Ghibli quality" onclick="addPreset(this)">Anime</button>
        <button class="preset" data-append=", oil painting, impasto, museum quality" onclick="addPreset(this)">Oil Painting</button>
        <button class="preset" data-append=", digital concept art, artstation quality" onclick="addPreset(this)">Digital Art</button>
        <button class="preset" data-append=", watercolor painting, soft edges, paper texture" onclick="addPreset(this)">Watercolor</button>
        <button class="preset" data-append=", 3D render, octane render, hyperrealistic" onclick="addPreset(this)">3D Render</button>
        <button class="preset" data-append=", pencil sketch, fine line art, detailed" onclick="addPreset(this)">Sketch</button>
      </div>
    </div>

    <div>
      <div class="sec-lbl">RESOLUTION</div>
      <div class="res-grid">
        <button class="res-btn active" data-w="1024" data-h="1024" onclick="setRes(this)">
          <div class="res-icon"><div style="width:22px;height:22px"></div></div>
          <span class="res-lbl">Square</span>
        </button>
        <button class="res-btn" data-w="768" data-h="1280" onclick="setRes(this)">
          <div class="res-icon"><div style="width:16px;height:24px"></div></div>
          <span class="res-lbl">Portrait</span>
        </button>
        <button class="res-btn" data-w="1280" data-h="768" onclick="setRes(this)">
          <div class="res-icon"><div style="width:26px;height:16px"></div></div>
          <span class="res-lbl">Landscape</span>
        </button>
        <button class="res-btn" data-w="1536" data-h="640" onclick="setRes(this)">
          <div class="res-icon"><div style="width:30px;height:12px"></div></div>
          <span class="res-lbl">Wide</span>
        </button>
      </div>
      <div style="font-family:var(--mono);font-size:10px;color:var(--muted);margin-top:6px" id="resDim">1024 × 1024 px</div>
    </div>

    <div>
      <div class="sec-lbl">STEPS &nbsp;<span id="stepsVal" style="color:var(--purple2)">9</span></div>
      <div class="slider-wrap">
        <input type="range" id="steps" min="1" max="16" value="9" style="--pct:50%"
          oninput="document.getElementById('stepsVal').textContent=this.value;this.style.setProperty('--pct',((this.value-1)/15*100)+'%')">
      </div>
    </div>

    <div>
      <div class="sec-lbl">SEED</div>
      <div class="seed-row">
        <input type="text" class="seed-inp" id="seed" placeholder="random">
        <button class="seed-btn" onclick="randSeed()" title="randomize">⚄</button>
      </div>
    </div>

    <div>
      <button class="adv-toggle" onclick="toggleAdv()">
        <span class="adv-arrow" id="advArrow">›</span> Advanced (negative prompt)
      </button>
      <div class="adv-panel" id="advPanel">
        <div class="sec-lbl">NEGATIVE PROMPT</div>
        <textarea class="neg-inp" id="negPrompt" placeholder="blur, watermark, text, low quality, distorted…"></textarea>
      </div>
    </div>

    <button class="gen-btn" id="genBtn" onclick="igAction()">
      <div class="btn-glow"></div>
      <span class="btn-txt">✦ Generate</span>
    </button>
    <div class="progress-bar" id="progBar"><div class="pb-fill"></div></div>
    <div class="ig-status" id="status"></div>
  </aside>

  <!-- RIGHT: Result + Gallery -->
  <main class="ig-right">
    <div>
      <div class="result-area" id="resultArea">
        <div class="result-placeholder" id="placeholder">
          <div class="big">✦</div>
          <p>Your image will appear here. Describe what you want to create in the prompt panel.</p>
        </div>
        <img class="result-img" id="resultImg" style="display:none">
        <div class="result-overlay">
          <button class="res-act" id="dlBtn" onclick="dlResult()">⬇ Download</button>
          <button class="res-act" onclick="copyPrompt()">📋 Copy prompt</button>
          <span class="res-stats" id="resStats"></span>
        </div>
      </div>
    </div>

    <div>
      <div class="gallery-header">
        <span class="gallery-ttl">RECENT GENERATIONS</span>
        <span class="gallery-count" id="galCount">0</span>
      </div>
      <div class="gallery-grid" id="gallery"></div>
    </div>
  </main>
</div>

<!-- Lightbox -->
<div class="lb" id="lb" onclick="closeLb(event)">
  <div class="lb-inner">
    <button class="lb-close" onclick="closeLb()">✕</button>
    <img class="lb-img" id="lbImg">
    <div class="lb-actions">
      <a class="lb-btn" id="lbDl" download>⬇ Download</a>
      <button class="lb-btn" id="lbCopy" onclick="copyLbPrompt()">📋 Copy prompt</button>
    </div>
  </div>
</div>

<script>
const PROMPTS_KEY='law_img_prompts';
function showMediaInfo(evt,text){
  evt.stopPropagation();evt.preventDefault();
  const pop=document.getElementById('mediaInfo');if(!pop)return;
  if(pop.style.display!=='none'&&pop._src===evt.currentTarget){pop.style.display='none';return;}
  pop._src=evt.currentTarget;
  pop.textContent=text||'No prompt recorded.';
  pop.style.display='block';
  const r=evt.currentTarget.getBoundingClientRect();
  const pw=pop.offsetWidth,ph=pop.offsetHeight;
  let left=r.left,top=r.bottom+6;
  if(left+pw>window.innerWidth-12)left=window.innerWidth-pw-12;
  if(top+ph>window.innerHeight-12)top=r.top-ph-6;
  pop.style.left=Math.max(8,left)+'px';pop.style.top=Math.max(8,top)+'px';
}
document.addEventListener('click',()=>{const p=document.getElementById('mediaInfo');if(p)p.style.display='none';});
let curFile='',curPrompt='',curW=1024,curH=1024,selModel='qwen',igMode='gen',editFile=null,editStr=0.65;
function setMode(m){
  igMode=m;
  document.getElementById('tab-gen').classList.toggle('active',m==='gen');
  document.getElementById('tab-edit').classList.toggle('active',m==='edit');
  document.getElementById('gen-section').style.display=m==='gen'?'':'none';
  document.getElementById('edit-section').style.display=m==='edit'?'':'none';
  document.getElementById('genBtn').querySelector('.btn-txt').textContent=m==='gen'?'✦ Generate':'✎ Apply Edit';
}
function pickEditFile(f){
  if(!f)return;editFile=f;
  document.getElementById('editDzTxt').textContent=f.name.slice(0,28);
  const prev=document.getElementById('editPrev');prev.src=URL.createObjectURL(f);prev.style.display='block';
}
function setEC(btn){
  editStr=parseFloat(btn.dataset.str)||0.65;
  document.querySelectorAll('.ec').forEach(b=>b.classList.toggle('active',b===btn));
}
async function igAction(){if(igMode==='edit')await applyEdit();else await gen();}
async function applyEdit(){
  const prompt=document.getElementById('prompt').value.trim();
  const st=document.getElementById('status');
  if(!prompt){st.textContent='Enter an edit prompt';st.className='ig-status error';return;}
  if(!editFile){st.textContent='Upload a source image first';st.className='ig-status error';return;}
  const btn=document.getElementById('genBtn');
  btn.disabled=true;btn.querySelector('.btn-txt').textContent='Editing…';
  document.getElementById('progBar').classList.add('active');
  st.textContent='Applying edit… (FLUX.1-dev must be downloaded on first run — ~17 GB)';st.className='ig-status';
  document.getElementById('placeholder').style.display='flex';
  document.getElementById('resultImg').style.display='none';
  const t0=Date.now();
  const fd=new FormData();fd.append('image',editFile);fd.append('prompt',prompt);fd.append('strength',String(editStr));
  try{
    const r=await j('/api/imagine-edit',{method:'POST',body:fd});
    const d=await r.json();const elapsed=((Date.now()-t0)/1000).toFixed(1);
    if(r.ok){
      const u='/api/image-file/'+d.file+'?t='+Date.now();
      curFile=d.file;curPrompt=prompt;savePrompt(d.file,prompt);
      document.getElementById('placeholder').style.display='none';
      const img=document.getElementById('resultImg');img.src=u;img.style.display='block';
      document.getElementById('resStats').textContent='edit · str='+editStr+' · '+elapsed+'s';
      st.textContent='Edit done in '+elapsed+'s';st.className='ig-status ok';
      loadGallery();
    }else{
      const pre=document.createElement('pre');
      pre.style.cssText='white-space:pre-wrap;font-size:0.78rem;margin:0;color:inherit';
      pre.textContent=d.error||'failed';st.textContent='';st.appendChild(pre);
      st.className='ig-status error';
    }
  }catch(e){st.textContent='⚠ '+e;st.className='ig-status error';}
  btn.disabled=false;btn.querySelector('.btn-txt').textContent='✎ Apply Edit';
  document.getElementById('progBar').classList.remove('active');
}

function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
async function j(u,o){const r=await fetch(u,o);if(r.status==401){location='/login';throw 0;}return r;}

// model
const LIC={
  'qwen':         'Qwen/Qwen-Image 20.4B · 4-bit · Apache-2.0 · best quality (downloads ~10 GB on first run)',
  'ernie':        'ERNIE-Image 8B · 4-bit · Apache-2.0 · high quality, fast (downloads ~4 GB on first run)',
  'z-image-turbo':'Z-Image Turbo · cached · Tongyi Qianwen · fastest (ready now)',
};
const DEF_STEPS={'qwen':20,'ernie':20,'z-image-turbo':9};
function setModel(btn){
  selModel=btn.dataset.model;
  document.querySelectorAll('.mc').forEach(b=>b.classList.toggle('active',b===btn));
  document.getElementById('licNote').textContent=LIC[selModel]||'';
  const s=DEF_STEPS[selModel]||9;
  const sl=document.getElementById('steps');sl.value=s;
  document.getElementById('stepsVal').textContent=s;
  sl.style.setProperty('--pct',((s-1)/15*100)+'%');
}

// resolution
function setRes(btn){
  curW=+btn.dataset.w;curH=+btn.dataset.h;
  document.querySelectorAll('.res-btn').forEach(b=>b.classList.toggle('active',b===btn));
  document.getElementById('resDim').textContent=curW+' × '+curH+' px';
}

// style presets
function addPreset(btn){
  const ta=document.getElementById('prompt');
  const app=btn.dataset.append||'';
  if(!ta.value.includes(app.trim()))ta.value+=(ta.value.endsWith(' ')||!ta.value?'':' ')+app.trim();
}

// advanced
function toggleAdv(){
  const p=document.getElementById('advPanel'),a=document.getElementById('advArrow');
  const open=p.classList.toggle('open');a.classList.toggle('open',open);
  a.textContent=open?'›':'›';
  a.style.transform=open?'rotate(90deg)':'';
}

// seed
function randSeed(){document.getElementById('seed').value=Math.floor(Math.random()*999999);}

// prompt storage
function savePrompt(file,prompt){
  try{const p=JSON.parse(localStorage.getItem(PROMPTS_KEY)||'{}');p[file]=prompt;localStorage.setItem(PROMPTS_KEY,JSON.stringify(p));}catch(e){}
}
function getPrompt(file){try{return (JSON.parse(localStorage.getItem(PROMPTS_KEY)||'{}'))[file]||'';}catch(e){return '';}}

// generate
async function gen(){
  const prompt=document.getElementById('prompt').value.trim();
  const st=document.getElementById('status');
  if(!prompt){st.textContent='Enter a prompt first';st.className='ig-status error';return;}
  const steps=+document.getElementById('steps').value||9;
  const seed=(document.getElementById('seed').value||'').trim();
  const neg=document.getElementById('negPrompt').value.trim();
  const fullPrompt=neg?prompt+'. '+neg:prompt;
  const body={prompt:fullPrompt,model:selModel,steps,width:curW,height:curH};
  if(seed&&/^\d+$/.test(seed))body.seed=seed;
  const btn=document.getElementById('genBtn');
  btn.disabled=true;btn.querySelector('.btn-txt').textContent='Generating…';
  document.getElementById('progBar').classList.add('active');
  st.textContent='Generating… (first run may take a few minutes while the model loads)';st.className='ig-status';
  document.getElementById('placeholder').style.display='flex';
  document.getElementById('resultImg').style.display='none';
  const t0=Date.now();
  try{
    const r=await j('/api/imagine',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const d=await r.json();
    const elapsed=((Date.now()-t0)/1000).toFixed(1);
    if(r.ok){
      const u='/api/image-file/'+d.file+'?t='+Date.now();
      curFile=d.file;curPrompt=prompt;
      savePrompt(d.file,prompt);
      document.getElementById('placeholder').style.display='none';
      const img=document.getElementById('resultImg');img.src=u;img.style.display='block';
      document.getElementById('dlBtn').onclick=()=>{const a=document.createElement('a');a.href=u;a.download=d.file;a.click();};
      document.getElementById('resStats').textContent=curW+'×'+curH+' · '+steps+'steps · '+elapsed+'s';
      st.textContent='Done in '+elapsed+'s';st.className='ig-status ok';
      loadGallery();
    }else{
      const msg=d.error||'failed';
      if(r.status===422){
        // model not downloaded — show a friendly multi-line message
        const pre=document.createElement('pre');
        pre.style.cssText='white-space:pre-wrap;font-size:0.78rem;margin:0;color:inherit';
        pre.textContent=msg;
        st.textContent='';st.appendChild(pre);
      }else{st.textContent='⚠ '+msg;}
      st.className='ig-status error';
    }
  }catch(e){st.textContent='⚠ '+e;st.className='ig-status error';}
  btn.disabled=false;btn.querySelector('.btn-txt').textContent='✦ Generate';
  document.getElementById('progBar').classList.remove('active');
}

function dlResult(){
  if(!curFile)return;
  const a=document.createElement('a');a.href='/api/image-file/'+curFile+'?t='+Date.now();a.download=curFile;a.click();
}
function copyPrompt(){
  if(!curPrompt)return;
  navigator.clipboard.writeText(curPrompt).catch(()=>{});
  const st=document.getElementById('status');
  const prev=st.textContent;st.textContent='Prompt copied!';
  setTimeout(()=>st.textContent=prev,2000);
}

// gallery
let lbPrompt='';
function openLb(src,file){
  lbPrompt=getPrompt(file)||'';
  document.getElementById('lbImg').src=src;
  const dl=document.getElementById('lbDl');dl.href=src;dl.download=file;
  document.getElementById('lb').classList.add('open');
}
function closeLb(e){if(!e||e.target===document.getElementById('lb'))document.getElementById('lb').classList.remove('open');}
function copyLbPrompt(){
  if(lbPrompt)navigator.clipboard.writeText(lbPrompt).catch(()=>{});
  const b=document.getElementById('lbCopy');const p=b.textContent;b.textContent='Copied!';setTimeout(()=>b.textContent=p,1500);
}
document.addEventListener('keydown',e=>{if(e.key==='Escape')document.getElementById('lb').classList.remove('open');});

async function loadGallery(){
  try{
    const d=await(await j('/api/images')).json();
    const g=document.getElementById('gallery');g.innerHTML='';
    const imgs=d.images||[];
    document.getElementById('galCount').textContent=imgs.length;
    imgs.forEach(f=>{
      const u='/api/image-file/'+f;
      const prompt=getPrompt(f)||'';
      const el=document.createElement('div');el.className='gal-item';
      el.innerHTML='<img src="'+u+'" loading="lazy"><div class="gal-overlay">'+
        (prompt?'<div class="gal-prompt">'+esc(prompt)+'</div>':'')+
        '</div><a class="gal-dl" href="'+u+'" download="'+f+'" onclick="event.stopPropagation()">⬇</a>'+
        '<button class="gal-del" title="Delete from disk" onclick="delGalleryFile(event,\''+f+'\',\'image\')">🗑</button>'+
        '<button class="info-btn" title="View prompt" data-prompt="'+esc(prompt||'No prompt recorded.').replace(/"/g,'&quot;')+'" onclick="showMediaInfo(event,this.dataset.prompt)">ⓘ</button>';
      el.onclick=()=>openLb(u,f);
      g.appendChild(el);
    });
  }catch(e){}
}
async function delGalleryFile(ev,fname,kind){
  ev.stopPropagation();
  if(!confirm('Delete '+fname+' permanently from this machine?'))return;
  const r=await fetch('/api/delete-file',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:fname,kind:kind})});
  if(r.ok){loadGallery();}
  else{try{const d=await r.json();alert('Delete failed: '+(d.error||'unknown'));}catch(e){alert('Delete failed');}}
}
loadGallery();
</script>
</body></html>"""

@app.route("/models")
@require_auth
def models_page():
    return Response(MODELS_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('models')), mimetype="text/html")

# ── vision: prefer the resident mlx_vlm.server (warm, fast); fall back to a fresh
#    bounded subprocess (always works) if that server isn't up ─────────────────
import tempfile as _tmp, base64 as _b64
VISION_MODEL = ENV.get("MLX_VISION_MODEL", "mlx-community/Qwen3-VL-8B-Instruct-4bit")
P_VISION = os.environ.get("MLX_VISION_PORT", "8081")
_VCODE = ("import sys\nfrom mlx_vlm import load, generate\n"
          "from mlx_vlm.prompt_utils import apply_chat_template\nfrom mlx_vlm.utils import load_config\n"
          "repo,img,q=sys.argv[1],sys.argv[2],sys.argv[3]\n"
          "model,proc=load(repo);cfg=load_config(repo)\n"
          "fp=apply_chat_template(proc,cfg,q,num_images=1)\n"
          "out=generate(model,proc,fp,[img],verbose=False,max_tokens=512)\n"
          "print((getattr(out,'text',None) or str(out)).strip())\n")

def _vision_http(model, path, prompt, timeout=300):
    ext = os.path.splitext(path)[1].lower().lstrip(".") or "png"
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp"}.get(ext, "png")
    with open(path, "rb") as fh:
        url = f"data:image/{mime};base64," + _b64.b64encode(fh.read()).decode()
    body = {"model": model, "max_tokens": 512, "temperature": 0.0,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": url}}]}]}
    r = requests.post(f"http://127.0.0.1:{P_VISION}/v1/chat/completions", json=body, timeout=timeout)
    r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip()

@app.route("/api/vision", methods=["POST"])
@require_auth
def api_vision():
    prompt = (request.form.get("prompt") or "Describe this image in detail.").strip()
    model = (request.form.get("model") or VISION_MODEL).strip()
    f = request.files.get("image")
    if not f: return jsonify({"error": "no image uploaded"}), 400
    suffix = os.path.splitext(f.filename or "img.png")[1] or ".png"
    path = _tmp.mktemp(suffix=suffix); f.save(path)
    try:
        try:                                   # fast path: warm resident vision server
            ans = _vision_http(model, path, prompt)
            if ans: return jsonify({"answer": ans})
        except Exception:
            pass                               # fall back to the always-works subprocess
        try:
            r = subprocess.run([sys.executable, "-c", _VCODE, model, path, prompt],
                               capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return jsonify({"error": "vision timed out (600s) — model too large or multimodal path hanging"}), 504
        if r.returncode != 0:
            return jsonify({"error": (r.stderr or "vision failed").strip()[-600:]}), 500
        return jsonify({"answer": (r.stdout or "").strip()})
    finally:
        try: os.remove(path)
        except Exception: pass

@app.route("/vision")
@require_auth
def vision_page():
    return Response(VISION_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('vision')), mimetype="text/html")

# ── chat (streams tokens from the LiteLLM gateway — OWUI-style, in the dashboard) ──
@app.route("/api/chat", methods=["POST"])
@require_auth
def api_chat():
    d = request.get_json(force=True, silent=True) or {}
    model = d.get("model"); messages = d.get("messages")
    if not model or not isinstance(messages, list) or not messages:
        return jsonify({"error": "model and non-empty messages required"}), 422
    def gen():
        try:
            with requests.post(f"http://127.0.0.1:{P_GATEWAY}/v1/chat/completions",
                               json={"model": model, "messages": messages,
                                     "max_tokens": 2048, "stream": True},
                               stream=True, timeout=600) as r:
                if r.status_code >= 400:
                    yield f"[error: gateway returned {r.status_code}]"; return
                for line in r.iter_lines(decode_unicode=True):
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        delta = json.loads(payload)["choices"][0].get("delta", {}).get("content", "")
                    except Exception:
                        continue
                    if delta:
                        yield delta
        except Exception as e:
            yield f"\n[stream error: {str(e)[:200]}]"
    return Response(gen(), mimetype="text/plain; charset=utf-8")

@app.route("/chat")
@require_auth
def chat_page():
    return Response(CHAT_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('chat')), mimetype="text/html")

# ── agentic chat: runs the query through the AGENT (web_search, web_fetch,
#    self-upgrade, subagents) and streams its live steps + final answer ───────
_AGENT_LOCK = _th.Lock()
_AGENT_BUSY = {"on": False}

@app.route("/api/agent-chat", methods=["POST"])
@require_auth
def api_agent_chat():
    if agent is None:
        return jsonify({"error": "agent module not loaded"}), 500
    d = request.get_json(force=True, silent=True) or {}
    message = (d.get("message") or "").strip()
    persona_name = (d.get("persona") or "orchestrator").strip()
    hist = d.get("history") if isinstance(d.get("history"), list) else []
    history = [{"role": h.get("role"), "content": h.get("content")}
               for h in hist if isinstance(h, dict) and h.get("role") in ("user", "assistant")][-20:]
    if not message:
        return jsonify({"error": "message required"}), 400
    personas = agent.load_personas()
    persona = personas.get(persona_name) or personas.get("orchestrator") or next(iter(personas.values()), None)
    if not persona:
        return jsonify({"error": "no personas configured"}), 500
    with _AGENT_LOCK:
        if _AGENT_BUSY["on"]:
            return jsonify({"error": "agent is busy with another request — one at a time"}), 429
        _AGENT_BUSY["on"] = True

    q = _queue.Queue()
    autonomous = not AUTH_ON     # on localhost act independently; when exposed, refuse gated actions
    def ask_fn(prompt, can_all):
        q.put(("trace", ("✔ auto-approved: " if autonomous else "⛔ needs approval (do it via CLI/Telegram): ") + str(prompt)[:140]))
        return "y" if autonomous else "n"
    def choice_fn(question, options):
        opts = [str(o) for o in (options or [])]
        q.put(("trace", "• " + str(question)[:120]))
        return opts[0] if opts else ""
    def emit_fn(line):
        q.put(("trace", str(line)))

    def worker():
        try:
            agent.EMIT_FN = emit_fn; agent.ASK_FN = ask_fn; agent.CHOICE_FN = choice_fn
            ans = agent.run_agent(message, persona, history=history)
        except Exception as e:
            ans = f"[error: {e}]"
        finally:
            agent.EMIT_FN = agent.ASK_FN = agent.CHOICE_FN = None
            q.put(("answer", ans)); q.put(None)
            _AGENT_BUSY["on"] = False
    _th.Thread(target=worker, daemon=True).start()

    def gen():
        strip = getattr(agent, "strip_thinking", lambda s: s)
        while True:
            item = q.get()
            if item is None:
                break
            typ, text = item
            if typ == "answer":
                text = strip(text) or "[no answer]"
            yield json.dumps({"type": typ, "text": text}) + "\n"
    return Response(gen(), mimetype="application/x-ndjson")

# ── image generation (mflux / FLUX, via the tested wrapper) ─────────────────
from flask import send_file
IMAGES_DIR = Path(os.environ.get("MLX_IMAGES_DIR", str(Path.home() / "MLX-AI" / "documents" / "images")))
IMG_WRAPPER = str(WORKDIR / "mlx-image.sh")

_VALID_MODELS = {"qwen", "ernie", "z-image-turbo", "schnell", "dev"}
_MODEL_STEPS  = {"qwen": 20, "ernie": 20, "z-image-turbo": 9, "schnell": 4, "dev": 20}

@app.route("/api/imagine", methods=["POST"])
@require_auth
def api_imagine():
    d = request.get_json(force=True, silent=True) or {}
    prompt = (d.get("prompt") or "").strip()
    if not prompt: return jsonify({"error": "prompt required"}), 400
    model = d.get("model") if d.get("model") in _VALID_MODELS else "qwen"
    def _int(v, lo, hi, dflt):
        try: return max(lo, min(hi, int(v)))
        except Exception: return dflt
    steps = _int(d.get("steps"), 1, 50, _MODEL_STEPS.get(model, 20))
    w = _int(d.get("width"), 256, 1536, 1024); h = _int(d.get("height"), 256, 1536, 1024)
    seed = str(d.get("seed") or "").strip()
    if seed and not seed.isdigit(): seed = ""
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    out = str(IMAGES_DIR / f"img_{int(_time.time())}.png")
    if not os.path.exists(IMG_WRAPPER):
        return jsonify({"error": "image tool missing — run --bootstrap"}), 500
    args = ["bash", IMG_WRAPPER, prompt, out, model, str(steps), str(w), str(h)] + ([seed] if seed else [])
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        return jsonify({"error": "image generation timed out — first run downloads the model (~10 GB for Qwen). Try again in a few minutes."}), 504
    if r.returncode != 0 or not os.path.exists(out):
        err = (r.stderr or r.stdout or "generation failed").strip()[-800:]
        return jsonify({"error": err}), 500
    return jsonify({"file": os.path.basename(out)})

@app.route("/api/image-file/<name>")
@require_auth
def api_image_file(name):
    if not re.match(r"^[A-Za-z0-9._-]+\.png$", name): return ("bad name", 400)
    p = IMAGES_DIR / name
    if not p.exists(): return ("not found", 404)
    return send_file(str(p), mimetype="image/png")

@app.route("/api/images")
@require_auth
def api_images():
    if not IMAGES_DIR.exists(): return jsonify({"images": []})
    files = sorted((f.name for f in IMAGES_DIR.glob("*.png")), reverse=True)[:24]
    return jsonify({"images": files})

@app.route("/api/delete-file", methods=["POST"])
@require_auth
def api_delete_file():
    data = request.json or {}
    name = (data.get("name") or "").strip()
    kind = data.get("kind", "image")
    if kind == "video":
        if not re.match(r"^[A-Za-z0-9._-]+\.mp4$", name): return jsonify({"error": "bad name"}), 400
        p = VIDEOS_DIR / name
    elif kind == "audio":
        if not re.match(r"^[A-Za-z0-9._-]+\.(wav|mp3)$", name): return jsonify({"error": "bad name"}), 400
        p = AUDIO_DIR / name
    else:
        if not re.match(r"^[A-Za-z0-9._-]+\.png$", name): return jsonify({"error": "bad name"}), 400
        p = IMAGES_DIR / name
    if not p.exists(): return jsonify({"error": "not found"}), 404
    p.unlink()
    return jsonify({"ok": True})

@app.route("/api/delete-files", methods=["POST"])
@require_auth
def api_delete_files():
    data = request.json or {}
    names = data.get("names") or []
    kind = data.get("kind", "audio")
    deleted, errors = 0, []
    for name in names:
        name = (name or "").strip()
        if kind == "audio":
            if not re.match(r"^[A-Za-z0-9._-]+\.(wav|mp3)$", name):
                errors.append(name); continue
            p = AUDIO_DIR / name
        elif kind == "video":
            if not re.match(r"^[A-Za-z0-9._-]+\.mp4$", name):
                errors.append(name); continue
            p = VIDEOS_DIR / name
        else:
            if not re.match(r"^[A-Za-z0-9._-]+\.png$", name):
                errors.append(name); continue
            p = IMAGES_DIR / name
        try:
            p.unlink(missing_ok=True); deleted += 1
        except Exception as e:
            errors.append(f"{name}: {e}")
    return jsonify({"deleted": deleted, "errors": errors})

@app.route("/imagine")
@require_auth
def imagine_page():
    return Response(IMAGINE_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('create')), mimetype="text/html")

@app.route("/api/imagine-edit", methods=["POST"])
@require_auth
def api_imagine_edit():
    prompt = (request.form.get("prompt") or "").strip()
    if not prompt: return jsonify({"error": "prompt required"}), 400
    try: strength = max(0.1, min(0.99, float(request.form.get("strength", 0.65))))
    except Exception: strength = 0.65
    f = request.files.get("image")
    if not f: return jsonify({"error": "source image required"}), 400
    suffix = os.path.splitext(f.filename or "img.png")[1] or ".png"
    src = _tmp.mktemp(suffix=suffix); f.save(src)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    out = str(IMAGES_DIR / f"edit_{int(_time.time())}.png")
    try:
        args = ["mflux-generate-qwen", "--quantize", "4",
                "--image-path", src, "--image-strength", str(strength),
                "--steps", "20", "--width", "1024", "--height", "1024",
                "--prompt", prompt, "--output", out]
        r = subprocess.run(args, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not os.path.exists(out):
            err = (r.stderr or r.stdout or "edit failed").strip()[-600:]
            return jsonify({"error": err[-400:]}), 500
        return jsonify({"file": os.path.basename(out)})
    finally:
        try: os.remove(src)
        except Exception: pass

# ── video generation ─────────────────────────────────────────────────────────
VIDEOS_DIR = Path(os.environ.get("MLX_VIDEOS_DIR", str(Path.home() / "MLX-AI" / "documents" / "videos")))

VIDEO_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Video · LAW Creative Studio</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<!--NAV_CSS-->
<style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.9);--bdr:rgba(14,165,233,.13);--bdrbrt:rgba(14,165,233,.35);
--blue:#0ea5e9;--purple:#7c3aed;--purple2:#a78bfa;--green:#10b981;--red:#ef4444;--amber:#f59e0b;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',ui-monospace,monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;
  background-image:radial-gradient(ellipse 60% 50% at 20% -10%,rgba(124,58,237,.12),transparent),
    radial-gradient(ellipse 50% 40% at 80% 0%,rgba(14,165,233,.06),transparent);}
a{color:var(--blue);text-decoration:none}
.vw{display:grid;grid-template-columns:380px 1fr;gap:0;min-height:calc(100vh - 56px)}
@media(max-width:900px){.vw{grid-template-columns:1fr}}
.vc{padding:20px;display:flex;flex-direction:column;gap:14px;
  border-right:1px solid var(--bdr);background:rgba(10,22,40,.6);
  position:sticky;top:56px;max-height:calc(100vh - 56px);overflow-y:auto;
  scrollbar-width:thin;scrollbar-color:rgba(124,58,237,.2) transparent}
@media(max-width:900px){.vc{position:static;max-height:none;border-right:none;border-bottom:1px solid var(--bdr)}}
.sec-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.12em;color:var(--muted);margin-bottom:6px}
.mode-tabs{display:flex;border-radius:8px;overflow:hidden;border:1px solid var(--bdr)}
.mode-tab{flex:1;padding:10px;border:none;cursor:pointer;font:600 12px var(--sans);
  background:transparent;color:var(--muted);transition:.15s}
.mode-tab.active{background:rgba(124,58,237,.2);color:var(--purple2)}
.mode-tab:hover:not(.active){background:rgba(255,255,255,.05);color:var(--text)}
.mc{padding:5px 12px;border-radius:20px;border:1px solid var(--bdr);font-size:12px;font-weight:500;
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent;font-family:var(--sans)}
.mc:hover{border-color:var(--purple);color:var(--purple2)}
.mc.active{border-color:var(--purple);background:rgba(124,58,237,.15);color:var(--purple2)}
.vq{width:100%;min-height:100px;padding:12px;border-radius:10px;
  border:1px solid var(--bdr);background:rgba(13,30,53,.8);color:var(--text);
  font:14px var(--sans);resize:vertical;outline:none;transition:.2s;line-height:1.5}
.vq:focus{border-color:var(--purple);box-shadow:0 0 0 2px rgba(124,58,237,.12)}
.drop-zone{border:2px dashed rgba(124,58,237,.2);border-radius:12px;padding:24px;
  text-align:center;cursor:pointer;transition:.2s;position:relative;font-size:12px;color:var(--muted)}
.drop-zone:hover,.drop-zone.drag{border-color:var(--purple);background:rgba(124,58,237,.04)}
.drop-zone input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%}
.drop-prev{max-width:100%;max-height:140px;border-radius:8px;display:none;margin-top:8px;border:1px solid var(--bdr)}
.preset-chips{display:flex;gap:5px;flex-wrap:wrap}
.preset{padding:4px 9px;border-radius:12px;font-size:11px;cursor:pointer;border:1px solid var(--bdr);
  color:var(--muted);transition:.15s;background:transparent;font-family:var(--sans)}
.preset:hover{border-color:var(--purple);color:var(--purple2)}
.slider-wrap{display:flex;align-items:center;gap:10px}
.slider-wrap input[type=range]{flex:1;-webkit-appearance:none;height:4px;border-radius:2px;
  background:linear-gradient(90deg,var(--purple) var(--pct,50%),rgba(255,255,255,.1) var(--pct,50%));outline:none;cursor:pointer}
.slider-wrap input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;
  border-radius:50%;background:var(--purple);box-shadow:0 0 6px rgba(124,58,237,.4)}
.slider-val{font-family:var(--mono);font-size:13px;color:var(--purple2);min-width:36px;text-align:right}
.res-chips{display:flex;gap:6px}
.rc{padding:5px 12px;border-radius:8px;border:1px solid var(--bdr);font-size:12px;font-family:var(--mono);
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent}
.rc.active{border-color:var(--blue);background:rgba(14,165,233,.12);color:var(--blue)}
.gen-btn{width:100%;padding:14px;border:none;border-radius:10px;cursor:pointer;
  font:600 15px var(--sans);color:#fff;transition:.2s;position:relative;overflow:hidden;
  background:linear-gradient(135deg,var(--purple),#6d28d9)}
.gen-btn:not(:disabled):hover{transform:translateY(-1px);box-shadow:0 4px 20px rgba(124,58,237,.4)}
.gen-btn:disabled{opacity:.6;cursor:default;transform:none}
.prog{height:3px;background:rgba(255,255,255,.06);border-radius:2px;overflow:hidden;display:none;margin-top:-4px}
.prog.on{display:block}
.pb{height:100%;background:linear-gradient(90deg,var(--purple),var(--blue),var(--purple));background-size:200% 100%;animation:pb 1.5s linear infinite}
@keyframes pb{0%{background-position:0 0}100%{background-position:200% 0}}
.ig-status{font-size:11px;color:var(--muted);min-height:14px;font-family:var(--mono)}
.ig-status.error{color:var(--red)}.ig-status.ok{color:var(--green)}
.vr{padding:20px;display:flex;flex-direction:column;gap:20px;min-width:0}
.result-area{border-radius:14px;border:1px solid var(--bdr);background:var(--card);
  overflow:hidden;min-height:200px;display:flex;align-items:center;justify-content:center;position:relative}
.result-ph{display:flex;flex-direction:column;align-items:center;gap:14px;padding:80px 20px;
  color:var(--muted);text-align:center}
.result-ph .ico{font-size:56px;opacity:.2}
.result-ph p{font-size:13px;max-width:300px;line-height:1.6}
video{width:100%;border-radius:14px;display:none;max-height:560px;background:#000}
.vid-acts{position:absolute;bottom:0;left:0;right:0;padding:10px 14px;
  background:linear-gradient(transparent,rgba(2,8,23,.9));display:flex;gap:8px;opacity:0;transition:.2s}
.result-area:hover .vid-acts{opacity:1}
.va{padding:6px 12px;border-radius:7px;font-size:12px;font-weight:600;cursor:pointer;
  border:1px solid rgba(255,255,255,.15);background:rgba(2,8,23,.7);color:var(--text);
  backdrop-filter:blur(8px);font-family:var(--sans)}
.va:hover{background:rgba(255,255,255,.1)}
.gal-section{display:flex;flex-direction:column;gap:10px}
.gal-hdr{font-family:var(--mono);font-size:11px;letter-spacing:.1em;color:var(--muted)}
.gal-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:8px}
.gal-item{border-radius:8px;overflow:hidden;cursor:pointer;border:1px solid var(--bdr);
  aspect-ratio:16/9;background:var(--surf);transition:.2s;position:relative}
.gal-item:hover{border-color:var(--bdrbrt);transform:scale(1.02)}
.gal-item video{width:100%;height:100%;object-fit:cover}
.gal-dl{position:absolute;bottom:4px;right:4px;background:rgba(2,8,23,.75);
  border-radius:5px;font-size:11px;padding:3px 7px;color:var(--text);text-decoration:none;
  opacity:0;transition:.2s}
.gal-del{position:absolute;bottom:4px;left:4px;background:rgba(239,68,68,.75);border:none;
  border-radius:5px;font-size:11px;padding:3px 7px;color:#fff;cursor:pointer;opacity:0;transition:.2s}
.gal-item:hover .gal-dl,.gal-item:hover .gal-del{opacity:1}
.info-btn{position:absolute;top:4px;left:4px;width:22px;height:22px;border-radius:50%;border:1px solid rgba(148,163,184,.3);
  background:rgba(15,23,42,.7);color:rgba(148,163,184,.8);font-size:11px;cursor:pointer;opacity:0;
  transition:.2s;display:flex;align-items:center;justify-content:center;backdrop-filter:blur(4px)}
.gal-item:hover .info-btn{opacity:1}
#mediaInfo{position:fixed;z-index:9999;max-width:320px;background:#0f172a;
  border:1px solid rgba(100,116,139,.35);border-radius:10px;padding:12px 14px;
  font-family:var(--mono);font-size:11px;color:var(--text);line-height:1.7;
  box-shadow:0 8px 24px rgba(0,0,0,.6);display:none;word-break:break-word;white-space:pre-wrap}
.install-note{background:rgba(245,158,11,.07);border:1px solid rgba(245,158,11,.2);border-radius:10px;
  padding:14px;font-size:12px;line-height:1.7;color:var(--amber);font-family:var(--mono)}
.install-note code{background:rgba(0,0,0,.3);padding:2px 6px;border-radius:4px;font-size:11px}
</style></head><body>
<div id="mediaInfo"></div>
<!--NAV-->
<div class="vw">
  <aside class="vc">
    <div>
      <div style="font-family:var(--mono);font-size:11px;color:var(--purple2);letter-spacing:.08em;margin-bottom:2px">🎬 CREATIVE STUDIO</div>
      <div class="mode-tabs" style="margin-top:8px">
        <button class="mode-tab active" id="tab-t2v" onclick="setMode('t2v')">📝 Text → Video</button>
        <button class="mode-tab" id="tab-i2v" onclick="setMode('i2v')">🖼 Image → Video</button>
      </div>
    </div>
    <div>
      <div class="sec-lbl">MODEL</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="mc active" data-model="ltx" data-note="LTX-2.3 · T2V+I2V+Audio · fast · ~21GB" onclick="setModel(this)">LTX-2.3 ⚡</button>
        <button class="mc" data-model="wan" data-note="Wan2.2 5B · T2V+I2V · best quality · Apache 2.0 · ~10GB" onclick="setModel(this)">Wan2.2 ★</button>
      </div>
      <div class="ig-status" id="modelNote" style="margin-top:6px">LTX-2.3 · T2V+I2V+Audio · fast · ~21GB on first run</div>
    </div>
    <div id="i2v-section" style="display:none">
      <div class="sec-lbl">SOURCE IMAGE</div>
      <div class="drop-zone" id="imgDz" ondragover="doDrag(event,true)" ondragleave="doDrag(event,false)" ondrop="doDrop(event)">
        <input type="file" id="imgFile" accept="image/*" onchange="pickImg(this.files[0])">
        <div>🖼 Drag &amp; drop or click to upload starting frame</div>
        <img id="imgPrev" class="drop-prev">
      </div>
    </div>
    <div>
      <div class="sec-lbl">PROMPT</div>
      <textarea class="vq" id="prompt" placeholder="A cinematic drone shot over a misty mountain valley at sunrise, golden hour light, 4K quality, smooth camera movement…"></textarea>
      <div class="preset-chips" style="margin-top:8px">
        <button class="preset" onclick="ap('cinematic drone shot, smooth camera movement, golden hour lighting')">Cinematic</button>
        <button class="preset" onclick="ap('timelapse of clouds moving over mountains, dramatic sky')">Timelapse</button>
        <button class="preset" onclick="ap('slow motion, bokeh, shallow depth of field')">Slow-mo</button>
        <button class="preset" onclick="ap('anime style, vibrant colors, dynamic motion')">Anime</button>
        <button class="preset" onclick="ap('photorealistic, DSLR quality, natural lighting')">Realistic</button>
        <button class="preset" onclick="ap('abstract art, colorful fluid motion, hypnotic')">Abstract</button>
      </div>
    </div>
    <div>
      <div class="sec-lbl">TEXT ENCODER</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap" id="encChips">
        <button class="mc active" data-enc="mlx-community/gemma-3-12b-it-4bit" onclick="setEnc(this)">Gemma 3 12B</button>
        <button class="mc" data-enc="mlx-community/gemma-4-12B-it-4bit" onclick="setEnc(this)">Gemma 4 12B</button>
      </div>
      <div class="ig-status" id="encNote" style="margin-top:4px;font-size:11px">Gemma 3 12B 4-bit · ~8 GB · default (downloading)</div>
    </div>
    <div>
      <div class="sec-lbl">DURATION &nbsp;<span id="durVal" style="color:var(--purple2)">5s</span></div>
      <div class="slider-wrap">
        <input type="range" id="dur" min="3" max="15" value="5" style="--pct:15%"
          oninput="document.getElementById('durVal').textContent=this.value+'s';this.style.setProperty('--pct',((this.value-3)/12*100)+'%')">
      </div>
    </div>
    <div>
      <div class="sec-lbl">ASPECT</div>
      <div class="res-chips">
        <button class="rc active" data-w="16" data-h="9" onclick="setAR(this)">16:9</button>
        <button class="rc" data-w="1" data-h="1" onclick="setAR(this)">1:1</button>
        <button class="rc" data-w="9" data-h="16" onclick="setAR(this)">9:16</button>
        <button class="rc" data-w="21" data-h="9" onclick="setAR(this)">21:9</button>
      </div>
    </div>
    <button class="gen-btn" id="genBtn" onclick="generate()">
      <span id="btnTxt">🎬 Generate Video</span>
    </button>
    <div class="prog" id="prog"><div class="pb"></div></div>
    <div class="ig-status" id="status"></div>
  </aside>
  <main class="vr">
    <div class="result-area" id="resultArea">
      <div class="result-ph" id="resPh">
        <div class="ico">🎬</div>
        <p>Your video will appear here. Describe a scene in the prompt panel and click Generate.</p>
        <div style="font-size:11px;font-family:var(--mono);color:rgba(148,163,184,.5);margin-top:8px">LTX-2.3 · ~45s per 5s clip · Audio included</div>
      </div>
      <video id="resultVid" controls></video>
      <div class="vid-acts" id="vidActs">
        <button class="va" onclick="dlVideo()">⬇ Download</button>
        <button class="va" onclick="clearResult()">✕ Clear</button>
        <span style="margin-left:auto;font-family:var(--mono);font-size:10px;color:var(--muted)" id="vidStats"></span>
      </div>
    </div>
    <div class="gal-section">
      <div class="gal-hdr">RECENT GENERATIONS <span id="galCnt" style="background:rgba(255,255,255,.06);padding:2px 7px;border-radius:10px;font-size:10px">0</span></div>
      <div class="gal-grid" id="gallery"></div>
    </div>
    <div class="install-note">
      <strong>First-time setup:</strong> Models download automatically on first generation.<br>
      <strong>LTX-2.3</strong> (~21 GB): <code>pip install mlx-video-with-audio</code> — fast, includes audio<br>
      <strong>Wan2.2 5B</strong> (~10 GB): <code>pip install git+https://github.com/Blaizzy/mlx-video.git</code> — Apache 2.0, best quality<br>
      Generation time: ~45s for LTX-2.3 · ~15–25 min for Wan2.2 (per 5-second clip on M5 Pro)
    </div>
  </main>
</div>
<script>
let vMode='t2v',selModel='ltx',imgFile=null,curVideoFile='',arW=16,arH=9;
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
const VID_PROMPTS_KEY='law_vid_prompts';
function saveVidPrompt(f,p){try{const m=JSON.parse(localStorage.getItem(VID_PROMPTS_KEY)||'{}');m[f]=p;localStorage.setItem(VID_PROMPTS_KEY,JSON.stringify(m));}catch(e){}}
function getVidPrompt(f){try{return (JSON.parse(localStorage.getItem(VID_PROMPTS_KEY)||'{}'))[f]||'';}catch(e){return '';}}
function showMediaInfo(evt,text){
  evt.stopPropagation();evt.preventDefault();
  const pop=document.getElementById('mediaInfo');if(!pop)return;
  if(pop.style.display!=='none'&&pop._src===evt.currentTarget){pop.style.display='none';return;}
  pop._src=evt.currentTarget;pop.textContent=text||'No prompt recorded.';
  pop.style.display='block';
  const r=evt.currentTarget.getBoundingClientRect(),pw=pop.offsetWidth,ph=pop.offsetHeight;
  let left=r.left,top=r.bottom+6;
  if(left+pw>window.innerWidth-12)left=window.innerWidth-pw-12;
  if(top+ph>window.innerHeight-12)top=r.top-ph-6;
  pop.style.left=Math.max(8,left)+'px';pop.style.top=Math.max(8,top)+'px';
}
document.addEventListener('click',()=>{const p=document.getElementById('mediaInfo');if(p)p.style.display='none';});
let selEnc='mlx-community/gemma-3-12b-it-4bit';
const MODEL_NOTES={'ltx':'LTX-2.3 · T2V+I2V+Audio · fast · ~21GB on first run','wan':'Wan2.2 5B · best motion quality · Apache 2.0 · ~10GB on first run'};
const ENC_NOTES={'mlx-community/gemma-3-12b-it-4bit':'Gemma 3 12B 4-bit · ~8 GB · default (downloading)','mlx-community/gemma-4-12B-it-4bit':'Gemma 4 12B 4-bit · ~6.7 GB · multimodal · downloads on first use'};
function setMode(m){
  vMode=m;
  document.getElementById('tab-t2v').classList.toggle('active',m==='t2v');
  document.getElementById('tab-i2v').classList.toggle('active',m==='i2v');
  document.getElementById('i2v-section').style.display=m==='i2v'?'':'none';
}
function setModel(btn){
  selModel=btn.dataset.model;
  document.querySelectorAll('#chips .mc,button[data-model]').forEach(b=>b.classList.toggle('active',b===btn));
  document.getElementById('modelNote').textContent=MODEL_NOTES[selModel]||'';
}
function setEnc(btn){
  selEnc=btn.dataset.enc;
  document.querySelectorAll('#encChips .mc').forEach(b=>b.classList.toggle('active',b===btn));
  document.getElementById('encNote').textContent=ENC_NOTES[selEnc]||selEnc;
}
function setAR(btn){
  arW=+btn.dataset.w;arH=+btn.dataset.h;
  document.querySelectorAll('.rc').forEach(b=>b.classList.toggle('active',b===btn));
}
function ap(t){const ta=document.getElementById('prompt');if(!ta.value.includes(t.trim()))ta.value=(ta.value+' '+t).trim();}
function doDrag(e,on){e.preventDefault();document.getElementById('imgDz').classList.toggle('drag',on);}
function doDrop(e){
  e.preventDefault();document.getElementById('imgDz').classList.remove('drag');
  const f=[...(e.dataTransfer.files||[])].find(x=>x.type.startsWith('image/'));if(f)pickImg(f);
}
function pickImg(f){
  if(!f)return;imgFile=f;
  const p=document.getElementById('imgPrev');p.src=URL.createObjectURL(f);p.style.display='block';
  document.querySelector('#imgDz div').textContent='📸 '+f.name.slice(0,30);
}
let _vidPollTimer=null;
async function generate(){
  const prompt=document.getElementById('prompt').value.trim();
  const st=document.getElementById('status');
  if(!prompt){st.textContent='Enter a prompt first';st.className='ig-status error';return;}
  if(vMode==='i2v'&&!imgFile){st.textContent='Upload a source image for Image→Video';st.className='ig-status error';return;}
  const btn=document.getElementById('genBtn'),dur=document.getElementById('dur').value;
  btn.disabled=true;document.getElementById('prog').classList.add('on');
  document.getElementById('resPh').style.display='flex';
  document.getElementById('resultVid').style.display='none';
  const t0=Date.now();
  const fd=new FormData();
  fd.append('prompt',prompt);fd.append('model',selModel);fd.append('duration',dur);
  fd.append('aspect',arW+':'+arH);fd.append('mode',vMode);fd.append('encoder',selEnc);
  if(imgFile)fd.append('image',imgFile);
  try{
    const r=await fetch('/api/video',{method:'POST',body:fd});
    if(r.status===401){location='/login';return;}
    const d=await r.json();
    if(!r.ok){
      const pre=document.createElement('pre');
      pre.style.cssText='white-space:pre-wrap;font-size:0.78rem;margin:0;color:inherit;word-break:break-word';
      pre.textContent=d.error||'failed';st.textContent='';st.appendChild(pre);
      st.className='ig-status error';
      btn.disabled=false;document.getElementById('prog').classList.remove('on');
      return;
    }
    // Start polling for job completion
    const jobId=d.job_id;
    st.textContent='⏳ Started — first run downloads LTX-2.3 (~21GB), then ~45s generation…';st.className='ig-status';
    if(_vidPollTimer)clearInterval(_vidPollTimer);
    _vidPollTimer=setInterval(async()=>{
      try{
        const jr=await fetch('/api/video-job/'+jobId);
        const jd=await jr.json();
        const elapsed=jd.elapsed||0;
        const mins=Math.floor(elapsed/60),secs=elapsed%60;
        const timeStr=mins?mins+'m '+secs+'s':secs+'s';
        if(jd.status==='running'){
          st.textContent='⏳ Generating… '+timeStr+' elapsed'+(elapsed<120?' (downloading model on first run)':'');
          st.className='ig-status';
        }else if(jd.status==='done'){
          clearInterval(_vidPollTimer);_vidPollTimer=null;
          const vid=document.getElementById('resultVid');
          vid.src='/api/video-file/'+jd.file+'?t='+Date.now();
          vid.style.display='block';
          document.getElementById('resPh').style.display='none';
          document.getElementById('vidStats').textContent=dur+'s · '+timeStr+' total';
          curVideoFile=jd.file;
          saveVidPrompt(jd.file,prompt);
          st.textContent='✓ Done in '+timeStr;st.className='ig-status ok';
          btn.disabled=false;document.getElementById('prog').classList.remove('on');
          loadGallery();
        }else{
          clearInterval(_vidPollTimer);_vidPollTimer=null;
          const pre=document.createElement('pre');
          pre.style.cssText='white-space:pre-wrap;font-size:0.78rem;margin:0;color:inherit;word-break:break-word';
          pre.textContent=jd.error||'failed';st.textContent='';st.appendChild(pre);
          st.className='ig-status error';
          btn.disabled=false;document.getElementById('prog').classList.remove('on');
        }
      }catch(e){}
    },5000);
  }catch(e){st.textContent='⚠ '+e;st.className='ig-status error';btn.disabled=false;document.getElementById('prog').classList.remove('on');}
}
function dlVideo(){
  if(!curVideoFile)return;
  const a=document.createElement('a');a.href='/api/video-file/'+curVideoFile;a.download=curVideoFile;a.click();
}
function clearResult(){
  document.getElementById('resultVid').style.display='none';
  document.getElementById('resPh').style.display='flex';
}
async function loadGallery(){
  try{
    const d=await(await fetch('/api/videos')).json();
    const g=document.getElementById('gallery');g.innerHTML='';
    const vids=d.videos||[];document.getElementById('galCnt').textContent=vids.length;
    vids.forEach(f=>{
      const u='/api/video-file/'+f;
      const el=document.createElement('div');el.className='gal-item';
      const vp=getVidPrompt(f);
      el.innerHTML='<video src="'+u+'" muted loop></video>'+
        '<a class="gal-dl" href="'+u+'" download="'+f+'" onclick="event.stopPropagation()">⬇</a>'+
        '<button class="gal-del" title="Delete from disk" onclick="delGalleryFile(event,\''+f+'\',\'video\')">🗑</button>'+
        '<button class="info-btn" title="View prompt" data-prompt="'+esc(vp||'No prompt recorded.').replace(/"/g,'&quot;')+'" onclick="showMediaInfo(event,this.dataset.prompt)">ⓘ</button>';
      el.querySelector('video').onmouseover=function(){this.play();};
      el.querySelector('video').onmouseout=function(){this.pause();};
      el.onclick=()=>{document.getElementById('resultVid').src=u+'&t='+Date.now();document.getElementById('resultVid').style.display='block';document.getElementById('resPh').style.display='none';curVideoFile=f;};
      g.appendChild(el);
    });
  }catch(e){}
}
async function delGalleryFile(ev,fname,kind){
  ev.stopPropagation();
  if(!confirm('Delete '+fname+' permanently from this machine?'))return;
  const r=await fetch('/api/delete-file',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:fname,kind:kind})});
  if(r.ok){loadGallery();}
  else{try{const d=await r.json();alert('Delete failed: '+(d.error||'unknown'));}catch(e){alert('Delete failed');}}
}
loadGallery();
</script></body></html>"""

import uuid as _uuid
_VIDEO_JOBS: dict = {}  # job_id → {status, file, error, start, prompt}

def _run_video_job(job_id, cmd, out, src_path):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        if r.returncode != 0 or not os.path.exists(out):
            err = (r.stderr or r.stdout or "generation failed").strip()[-800:]
            _VIDEO_JOBS[job_id].update({"status": "error", "error": err[-400:]})
        else:
            _VIDEO_JOBS[job_id].update({"status": "done", "file": os.path.basename(out)})
    except subprocess.TimeoutExpired:
        _VIDEO_JOBS[job_id].update({"status": "error", "error": "Timed out after 2 hours"})
    except Exception as e:
        _VIDEO_JOBS[job_id].update({"status": "error", "error": str(e)})
    finally:
        if src_path:
            try: os.remove(src_path)
            except Exception: pass

@app.route("/api/video", methods=["POST"])
@require_auth
def api_video():
    prompt = (request.form.get("prompt") or "").strip()
    if not prompt: return jsonify({"error": "prompt required"}), 400
    model = request.form.get("model", "ltx").strip()
    if model == "wan":
        return jsonify({"error": "Wan2.2 requires: pip install git+https://github.com/Blaizzy/mlx-video.git — then restart dashboard. Use LTX-2.3 (already installed)."}), 501
    try: duration = max(3, min(30, int(request.form.get("duration", 5))))
    except Exception: duration = 5
    mode = request.form.get("mode", "t2v")
    _ALLOWED_ENCODERS = {
        "mlx-community/gemma-3-12b-it-4bit",
        "mlx-community/gemma-4-12B-it-4bit",
    }
    encoder = request.form.get("encoder", "mlx-community/gemma-3-12b-it-4bit").strip()
    if encoder not in _ALLOWED_ENCODERS:
        encoder = "mlx-community/gemma-3-12b-it-4bit"
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    out = str(VIDEOS_DIR / f"vid_{int(_time.time())}.mp4")
    src_path = None
    f = request.files.get("image")
    if f and mode == "i2v":
        suffix = os.path.splitext(f.filename or "img.png")[1] or ".png"
        src_path = _tmp.mktemp(suffix=suffix); f.save(src_path)
    cmd = [sys.executable, "-m", "mlx_video.generate_av",
           "--prompt", prompt, "--output-path", out,
           "--model-repo", "notapalindrome/ltx23-mlx-av-q4",
           "--text-encoder-repo", encoder,
           "--num-frames", str(min(257, duration * 24))]
    if src_path:
        cmd += ["--image", src_path, "--image-strength", "0.85"]
    job_id = str(_uuid.uuid4())[:8]
    _VIDEO_JOBS[job_id] = {"status": "running", "file": None, "error": None,
                           "start": _time.time(), "prompt": prompt[:80]}
    _th.Thread(target=_run_video_job, args=(job_id, cmd, out, src_path), daemon=True).start()
    return jsonify({"job_id": job_id, "status": "running"})

@app.route("/api/video-job/<job_id>")
@require_auth
def api_video_job(job_id):
    job = _VIDEO_JOBS.get(job_id)
    if not job: return jsonify({"status": "not_found"}), 404
    elapsed = int(_time.time() - job["start"])
    return jsonify({**job, "elapsed": elapsed})

@app.route("/api/video-file/<name>")
@require_auth
def api_video_file(name):
    if not re.match(r"^[A-Za-z0-9._-]+\.mp4$", name): return ("bad name", 400)
    p = VIDEOS_DIR / name
    if not p.exists(): return ("not found", 404)
    return send_file(str(p), mimetype="video/mp4")

@app.route("/api/videos")
@require_auth
def api_videos():
    if not VIDEOS_DIR.exists(): return jsonify({"videos": []})
    files = sorted((f.name for f in VIDEOS_DIR.glob("*.mp4")), reverse=True)[:20]
    return jsonify({"videos": files})

@app.route("/video")
@require_auth
def video_page():
    return Response(VIDEO_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('video')), mimetype="text/html")

# ── audio studio ─────────────────────────────────────────────────────────────
AUDIO_DIR = Path(os.environ.get("MLX_AUDIO_DIR", str(Path.home() / "MLX-AI" / "documents" / "audio")))

AUDIO_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Audio Studio · LAW</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<!--NAV_CSS-->
<style>
:root{--bg:#020817;--surf:#0a1628;--card:rgba(13,30,53,.9);--bdr:rgba(14,165,233,.13);
--blue:#0ea5e9;--purple:#7c3aed;--purple2:#a78bfa;--green:#10b981;--red:#ef4444;--amber:#f59e0b;
--text:#e2e8f0;--muted:#94a3b8;--mono:'JetBrains Mono',ui-monospace,monospace;--sans:'Space Grotesk',system-ui,sans-serif;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:var(--sans);min-height:100vh;
  background-image:radial-gradient(ellipse 60% 50% at 50% -20%,rgba(16,185,129,.08),transparent),
    radial-gradient(ellipse 40% 30% at 90% 0%,rgba(124,58,237,.06),transparent);}
a{color:var(--blue);text-decoration:none}
.aw{max-width:900px;margin:0 auto;padding:24px 20px}
.page-hdr{margin-bottom:20px}
.page-title{font-size:22px;font-weight:700;display:flex;align-items:center;gap:10px}
.page-sub{color:var(--muted);font-size:13px;margin-top:4px}
.tab-bar{display:flex;gap:2px;border-bottom:1px solid var(--bdr);margin-bottom:20px}
.tab{padding:10px 18px;font-size:13px;font-weight:600;cursor:pointer;border:none;background:transparent;
  color:var(--muted);border-bottom:2px solid transparent;transition:.15s;margin-bottom:-1px;font-family:var(--sans)}
.tab:hover{color:var(--text)}
.tab.active{color:var(--green);border-bottom-color:var(--green)}
.tab-pane{display:none}.tab-pane.active{display:flex;flex-direction:column;gap:16px}
.card{background:var(--card);border:1px solid var(--bdr);border-radius:14px;padding:20px;backdrop-filter:blur(12px)}
.sec-lbl{font-family:var(--mono);font-size:10px;letter-spacing:.12em;color:var(--muted);margin-bottom:8px}
.vq{width:100%;min-height:90px;padding:12px;border-radius:10px;border:1px solid var(--bdr);
  background:rgba(13,30,53,.8);color:var(--text);font:14px var(--sans);resize:vertical;outline:none;transition:.2s;line-height:1.5}
.vq:focus{border-color:var(--green);box-shadow:0 0 0 2px rgba(16,185,129,.12)}
.voice-chips{display:flex;gap:6px;flex-wrap:wrap}
.vc{padding:5px 12px;border-radius:20px;border:1px solid var(--bdr);font-size:12px;
  color:var(--muted);cursor:pointer;transition:.15s;background:transparent;font-family:var(--sans)}
.vc:hover{border-color:var(--green);color:var(--green)}
.vc.active{border-color:var(--green);background:rgba(16,185,129,.15);color:var(--green)}
.slider-wrap{display:flex;align-items:center;gap:10px}
.slider-wrap input[type=range]{flex:1;-webkit-appearance:none;height:4px;border-radius:2px;
  background:linear-gradient(90deg,var(--green) var(--pct,50%),rgba(255,255,255,.1) var(--pct,50%));outline:none;cursor:pointer}
.slider-wrap input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;
  border-radius:50%;background:var(--green);box-shadow:0 0 6px rgba(16,185,129,.4)}
.slider-val{font-family:var(--mono);font-size:13px;color:var(--green);min-width:36px;text-align:right}
.gen-btn{width:100%;padding:14px;border:none;border-radius:10px;cursor:pointer;
  font:600 15px var(--sans);color:#fff;transition:.2s;
  background:linear-gradient(135deg,var(--green),#059669)}
.gen-btn:not(:disabled):hover{transform:translateY(-1px);box-shadow:0 4px 20px rgba(16,185,129,.35)}
.gen-btn:disabled{opacity:.6;cursor:default;transform:none}
.prog{height:3px;background:rgba(255,255,255,.06);border-radius:2px;overflow:hidden;display:none;margin-top:-4px}
.prog.on{display:block}
.pb{height:100%;background:linear-gradient(90deg,var(--green),var(--blue),var(--green));background-size:200% 100%;animation:pb 1.5s linear infinite}
@keyframes pb{0%{background-position:0 0}100%{background-position:200% 0}}
.st{font-size:11px;font-family:var(--mono);color:var(--muted);min-height:14px}
.st.ok{color:var(--green)}.st.err{color:var(--red)}
.audio-player{width:100%;border-radius:10px;margin-top:4px;accent-color:var(--green)}
.gal-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:8px;margin-top:8px}
.gal-item{background:rgba(10,22,40,.8);border:1px solid var(--bdr);border-radius:10px;padding:12px;
  display:flex;flex-direction:column;gap:6px}
.gal-name{font-family:var(--mono);font-size:11px;color:var(--muted);
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gal-audio{width:100%;accent-color:var(--green)}
.gal-dl{font-size:11px;color:var(--blue);display:flex;align-items:center;justify-content:space-between}
.gal-del-btn{background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.25);border-radius:5px;
  font-size:10px;padding:2px 8px;color:#ef4444;cursor:pointer;transition:.15s}
.gal-del-btn:hover{background:rgba(239,68,68,.25)}
.gal-item.selected{border-color:var(--purple);background:rgba(124,58,237,.1)}
.gal-check{accent-color:var(--purple);cursor:pointer;width:15px;height:15px;flex-shrink:0}
.gal-toolbar{display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap}
.gal-sel-count{font-family:var(--mono);font-size:10px;color:var(--muted)}
.two-col{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:600px){.two-col{grid-template-columns:1fr}}
.music-chat{display:flex;flex-direction:column;gap:12px;min-height:80px;max-height:420px;overflow-y:auto;padding:4px 0}
.music-msg{display:flex;flex-direction:column;gap:6px;background:rgba(10,22,40,.7);border:1px solid var(--bdr);border-radius:10px;padding:14px}
.music-msg-hdr{font-family:var(--mono);font-size:10px;color:var(--muted);display:flex;align-items:center;gap:8px}
.music-msg audio{width:100%;accent-color:var(--purple2);margin-top:4px}
.music-msg-dl{font-size:11px;color:var(--blue)}
.info-btn{background:rgba(100,116,139,.1);border:1px solid rgba(100,116,139,.25);border-radius:50%;
  width:18px;height:18px;font-size:10px;color:var(--muted);cursor:pointer;padding:0;flex-shrink:0;
  display:inline-flex;align-items:center;justify-content:center;transition:.15s}
.info-btn:hover{background:rgba(100,116,139,.25);color:var(--text)}
#mediaInfo{position:fixed;z-index:9999;max-width:320px;background:#0f172a;
  border:1px solid rgba(100,116,139,.35);border-radius:10px;padding:12px 14px;
  font-family:var(--mono);font-size:11px;color:var(--text);line-height:1.7;
  box-shadow:0 8px 24px rgba(0,0,0,.6);display:none;word-break:break-word;white-space:pre-wrap}
.jam-params{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
@media(max-width:700px){.jam-params{grid-template-columns:1fr 1fr}}
.jam-input{width:100%;padding:6px 10px;border-radius:6px;border:1px solid var(--bdr);
  background:rgba(10,22,40,.8);color:var(--text);font:13px var(--sans);outline:none;transition:.2s;margin-top:6px}
.jam-input:focus{border-color:var(--green);box-shadow:0 0 0 2px rgba(16,185,129,.12)}
.jam-select{background:rgba(10,22,40,.8);border:1px solid var(--bdr);border-radius:6px;
  color:var(--text);font-family:var(--mono);font-size:11px;padding:5px 8px;cursor:pointer;width:100%;margin-top:4px}
.jam-player-card{border-color:rgba(124,58,237,.35)!important}
.gal-rename-btn{background:transparent;border:none;color:var(--muted);cursor:pointer;font-size:11px;
  padding:0 3px;opacity:.6;transition:.15s;line-height:1;flex-shrink:0}
.gal-rename-btn:hover{opacity:1;color:var(--blue)}
</style></head><body>
<div id="mediaInfo"></div>
<!--NAV-->
<div class="aw">
  <div class="page-hdr">
    <div class="page-title">🎵 Audio Studio</div>
    <div class="page-sub">Text-to-speech, voice cloning, and AI music generation — 100% local.</div>
  </div>
  <div class="tab-bar">
    <button class="tab active" onclick="switchTab('tts',this)">🗣 Text-to-Speech</button>
    <button class="tab" onclick="switchTab('music',this)">🎸 Music Studio</button>
    <button class="tab" onclick="switchTab('jamming',this)">🎙 Jamming Studio</button>
    <button class="tab" onclick="switchTab('gallery',this)">📁 Library</button>
  </div>

  <!-- TTS TAB -->
  <div class="tab-pane active" id="tab-tts">
    <div class="card">
      <div class="sec-lbl">TEXT</div>
      <textarea class="vq" id="ttsText" placeholder="Enter text to convert to speech…&#10;&#10;Tip: Use punctuation for natural pauses. Add [excited] or [whispering] tone hints." rows="5"></textarea>
    </div>
    <div class="card">
      <div class="sec-lbl">VOICE</div>
      <div class="voice-chips" id="voiceChips">
        <button class="vc active" data-voice="af_sky" onclick="setVoice(this)">af_sky — Female · Warm</button>
        <button class="vc" data-voice="af_heart" onclick="setVoice(this)">af_heart — Female · Soft</button>
        <button class="vc" data-voice="am_adam" onclick="setVoice(this)">am_adam — Male · Deep</button>
        <button class="vc" data-voice="bm_lewis" onclick="setVoice(this)">bm_lewis — British · Male</button>
        <button class="vc" data-voice="bf_emma" onclick="setVoice(this)">bf_emma — British · Female</button>
        <button class="vc" data-voice="am_echo" onclick="setVoice(this)">am_echo — Male · Resonant</button>
      </div>
    </div>
    <div class="card">
      <div class="two-col">
        <div>
          <div class="sec-lbl">SPEED &nbsp;<span id="speedVal" style="color:var(--green)">1.0×</span></div>
          <div class="slider-wrap">
            <input type="range" id="speed" min="5" max="20" value="10" style="--pct:33%"
              oninput="document.getElementById('speedVal').textContent=(this.value/10).toFixed(1)+'×';this.style.setProperty('--pct',((this.value-5)/15*100)+'%')">
          </div>
        </div>
        <div>
          <div class="sec-lbl">FORMAT</div>
          <div style="display:flex;gap:6px">
            <button class="vc active" data-fmt="wav" onclick="setFmt(this)">WAV</button>
            <button class="vc" data-fmt="mp3" onclick="setFmt(this)">MP3</button>
          </div>
        </div>
      </div>
    </div>
    <button class="gen-btn" id="ttsBtn" onclick="genTTS()">🗣 Generate Speech</button>
    <div class="prog" id="ttsProg"><div class="pb"></div></div>
    <div class="st" id="ttsStatus"></div>
    <audio class="audio-player" id="ttsPlayer" controls style="display:none"></audio>
  </div>

  <!-- MUSIC TAB -->
  <div class="tab-pane" id="tab-music">
    <div class="card" id="musicHistCard" style="display:none">
      <div class="sec-lbl">GENERATED TRACKS</div>
      <div class="music-chat" id="musicHistory"></div>
    </div>
    <div class="card">
      <div class="sec-lbl">PROMPT — describe the music in plain English</div>
      <textarea class="vq" id="musicPrompt" rows="3"
        placeholder="e.g. Malaysia Negaraku national anthem&#10;e.g. relaxing jazz piano for late night coding sessions&#10;e.g. hip-hop song about machine learning with energetic beats"></textarea>
      <div style="display:flex;gap:12px;align-items:center;margin-top:10px;flex-wrap:wrap">
        <div style="display:flex;flex-direction:column;gap:4px;min-width:110px">
          <label style="font-size:10px;font-family:var(--mono);color:var(--muted)">LENGTH</label>
          <select id="musicLength" style="background:rgba(10,22,40,.8);border:1px solid var(--bdr);border-radius:6px;
            color:var(--text);font-family:var(--mono);font-size:11px;padding:5px 8px;cursor:pointer">
            <option value="30">30 seconds</option>
            <option value="60" selected>1 minute</option>
            <option value="120">2 minutes</option>
            <option value="180">3 minutes</option>
            <option value="300">5 minutes</option>
          </select>
        </div>
        <div style="display:flex;flex-direction:column;gap:4px;flex:1;min-width:140px">
          <label style="font-size:10px;font-family:var(--mono);color:var(--muted)">LANGUAGE (auto-detect or override)</label>
          <select id="musicLang" style="background:rgba(10,22,40,.8);border:1px solid var(--bdr);border-radius:6px;
            color:var(--text);font-family:var(--mono);font-size:11px;padding:5px 8px;cursor:pointer">
            <option value="auto">Auto-detect</option>
            <option value="en">English (en)</option>
            <option value="ms">Malay / Bahasa (ms)</option>
            <option value="zh">Chinese (zh)</option>
            <option value="ar">Arabic (ar)</option>
            <option value="de">German (de)</option>
            <option value="es">Spanish (es)</option>
            <option value="fr">French (fr)</option>
            <option value="hi">Hindi (hi)</option>
            <option value="id">Indonesian (id)</option>
            <option value="it">Italian (it)</option>
            <option value="ja">Japanese (ja)</option>
            <option value="ko">Korean (ko)</option>
            <option value="pt">Portuguese (pt)</option>
            <option value="ru">Russian (ru)</option>
            <option value="ta">Tamil (ta)</option>
            <option value="tr">Turkish (tr)</option>
          </select>
        </div>
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer;font-size:11px;font-family:var(--mono);color:var(--muted);padding-top:18px">
          <input type="checkbox" id="musicInstrumental" style="accent-color:var(--purple)"> Instrumental (no vocals)
        </label>
      </div>
    </div>
    <div id="aceStatus" style="font-size:11px;font-family:var(--mono);color:var(--muted)">Checking ACE-Step…</div>
    <button class="gen-btn" id="musicBtn" onclick="generateMusic()">🎵 Generate Music</button>
    <div class="prog" id="musicProg"><div class="pb"></div></div>
    <div class="st" id="musicStatus"></div>
  </div>

  <!-- GALLERY TAB -->
  <div class="tab-pane" id="tab-gallery">
    <div class="card">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:4px">
        <div class="sec-lbl" style="margin-bottom:0">AUDIO LIBRARY</div>
        <div class="gal-toolbar" id="audToolbar" style="display:none">
          <label style="display:flex;align-items:center;gap:5px;cursor:pointer;font-size:11px;font-family:var(--mono);color:var(--muted)">
            <input type="checkbox" id="selAllChk" onchange="selectAllAudio(this.checked)" style="accent-color:var(--purple)"> All
          </label>
          <span class="gal-sel-count" id="selCount">0 selected</span>
          <button class="gal-del-btn" id="bulkDelBtn" onclick="bulkDeleteAudio()" disabled style="opacity:.4">🗑 Delete selected</button>
        </div>
      </div>
      <div class="gal-grid" id="audGallery"><div style="color:var(--muted);font-size:13px">Loading…</div></div>
    </div>
  </div>

  <!-- JAMMING STUDIO TAB -->
  <div class="tab-pane" id="tab-jamming">
    <div class="card">
      <div class="sec-lbl">LYRICS</div>
      <textarea class="vq" id="jamLyrics" rows="6"
        placeholder="Paste or write your full lyrics here…&#10;Leave blank for instrumental or let ACE-Step generate its own."></textarea>
    </div>
    <div class="two-col">
      <div class="card">
        <div class="sec-lbl">GENRE — select multiple</div>
        <div class="voice-chips" id="jamGenreChips">
          <button class="vc" onclick="toggleJamChip(this)">Pop</button>
          <button class="vc" onclick="toggleJamChip(this)">Rock</button>
          <button class="vc" onclick="toggleJamChip(this)">Hip-Hop</button>
          <button class="vc" onclick="toggleJamChip(this)">R&amp;B</button>
          <button class="vc" onclick="toggleJamChip(this)">Jazz</button>
          <button class="vc" onclick="toggleJamChip(this)">Electronic</button>
          <button class="vc" onclick="toggleJamChip(this)">Classical</button>
          <button class="vc" onclick="toggleJamChip(this)">Folk</button>
          <button class="vc" onclick="toggleJamChip(this)">Malay Pop</button>
          <button class="vc" onclick="toggleJamChip(this)">Indie</button>
          <button class="vc" onclick="toggleJamChip(this)">Metal</button>
          <button class="vc" onclick="toggleJamChip(this)">Country</button>
        </div>
        <input class="jam-input" id="jamGenreCustom" placeholder="Custom genre (e.g. Afrobeats, Bossa Nova)…">
      </div>
      <div class="card">
        <div class="sec-lbl">INSTRUMENTS — select multiple</div>
        <div class="voice-chips" id="jamInstrChips">
          <button class="vc" onclick="toggleJamChip(this)">Guitar</button>
          <button class="vc" onclick="toggleJamChip(this)">Piano</button>
          <button class="vc" onclick="toggleJamChip(this)">Drums</button>
          <button class="vc" onclick="toggleJamChip(this)">Bass</button>
          <button class="vc" onclick="toggleJamChip(this)">Violin</button>
          <button class="vc" onclick="toggleJamChip(this)">Synthesizer</button>
          <button class="vc" onclick="toggleJamChip(this)">Trumpet</button>
          <button class="vc" onclick="toggleJamChip(this)">Saxophone</button>
          <button class="vc" onclick="toggleJamChip(this)">Strings</button>
          <button class="vc" onclick="toggleJamChip(this)">Choir</button>
        </div>
        <input class="jam-input" id="jamInstrCustom" placeholder="Custom instrument (e.g. Sitar, Accordion)…">
      </div>
    </div>
    <div class="card">
      <div class="jam-params">
        <div>
          <div class="sec-lbl">LENGTH</div>
          <select class="jam-select" id="jamLength">
            <option value="30">30 seconds</option>
            <option value="60" selected>1 minute</option>
            <option value="120">2 minutes</option>
            <option value="180">3 minutes</option>
            <option value="300">5 minutes</option>
          </select>
        </div>
        <div>
          <div class="sec-lbl">LANGUAGE</div>
          <select class="jam-select" id="jamLang">
            <option value="en">English</option>
            <option value="ms">Malay / Bahasa</option>
            <option value="zh">Chinese</option>
            <option value="ar">Arabic</option>
            <option value="de">German</option>
            <option value="es">Spanish</option>
            <option value="fr">French</option>
            <option value="hi">Hindi</option>
            <option value="id">Indonesian</option>
            <option value="it">Italian</option>
            <option value="ja">Japanese</option>
            <option value="ko">Korean</option>
            <option value="pt">Portuguese</option>
            <option value="ru">Russian</option>
            <option value="ta">Tamil</option>
            <option value="tr">Turkish</option>
          </select>
        </div>
        <div>
          <div class="sec-lbl">SLANG / STYLE</div>
          <input class="jam-input" id="jamSlang" style="margin-top:4px" placeholder="e.g. AAVE, Manglish, Cockney…">
        </div>
        <div>
          <div class="sec-lbl">SINGER TO MIMIC</div>
          <input class="jam-input" id="jamSinger" style="margin-top:4px" placeholder="e.g. Eminem, Siti Nurhaliza…">
        </div>
      </div>
    </div>
    <div class="card">
      <div class="sec-lbl">CUSTOM PROMPT / ALTER</div>
      <textarea class="vq" id="jamCustomPrompt" rows="2"
        placeholder="Extra style tags or re-generation tweaks (blended with your selections above)…&#10;e.g. dark and cinematic, slow tempo, heavy reverb, melancholic mood"></textarea>
    </div>
    <div id="jamAceStatus" style="font-size:11px;font-family:var(--mono);color:var(--muted)">Checking ACE-Step…</div>
    <button class="gen-btn" id="jamBtn" onclick="generateJam()">🎙 Generate Track</button>
    <div class="prog" id="jamProg"><div class="pb"></div></div>
    <div class="st" id="jamStatus"></div>
    <div class="card jam-player-card" id="jamPlayerCard" style="display:none">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">
        <div class="sec-lbl" style="margin-bottom:0">CURRENT TRACK</div>
        <div style="font-size:10px;font-family:var(--mono);color:var(--muted)" id="jamTrackInfo"></div>
      </div>
      <audio class="audio-player" id="jamPlayer" controls></audio>
      <div style="display:flex;gap:10px;margin-top:12px;align-items:center;flex-wrap:wrap">
        <a id="jamDownload" href="#" download style="font-size:12px;color:var(--blue)">⬇ Download</a>
        <button id="jamSaveBtn" onclick="saveJamToLibrary()"
          style="margin-left:auto;padding:8px 18px;border:none;border-radius:8px;cursor:pointer;
            font:600 13px var(--sans);color:#fff;
            background:linear-gradient(135deg,var(--purple),#6d28d9);transition:.2s">💾 Save to Library</button>
      </div>
    </div>
  </div>
</div>
<script>
let selVoice='af_sky',selFmt='wav';
function esc(s){return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
const AUD_PROMPTS_KEY='law_aud_prompts';
function saveAudPrompt(f,p){try{const m=JSON.parse(localStorage.getItem(AUD_PROMPTS_KEY)||'{}');m[f]=p;localStorage.setItem(AUD_PROMPTS_KEY,JSON.stringify(m));}catch(e){}}
function getAudPrompt(f){try{return (JSON.parse(localStorage.getItem(AUD_PROMPTS_KEY)||'{}'))[f]||'';}catch(e){return '';}}
function showMediaInfo(evt,text){
  evt.stopPropagation();evt.preventDefault();
  const pop=document.getElementById('mediaInfo');if(!pop)return;
  if(pop.style.display!=='none'&&pop._src===evt.currentTarget){pop.style.display='none';return;}
  pop._src=evt.currentTarget;pop.textContent=text||'No prompt recorded.';
  pop.style.display='block';
  const r=evt.currentTarget.getBoundingClientRect(),pw=pop.offsetWidth,ph=pop.offsetHeight;
  let left=r.left,top=r.bottom+6;
  if(left+pw>window.innerWidth-12)left=window.innerWidth-pw-12;
  if(top+ph>window.innerHeight-12)top=r.top-ph-6;
  pop.style.left=Math.max(8,left)+'px';pop.style.top=Math.max(8,top)+'px';
}
document.addEventListener('click',()=>{const p=document.getElementById('mediaInfo');if(p)p.style.display='none';});
function switchTab(name,btn){
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.tab-pane').forEach(p=>p.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('tab-'+name).classList.add('active');
  if(name==='gallery')loadGallery();
  if(name==='music'||name==='jamming')checkAceStep();
}
function setVoice(btn){selVoice=btn.dataset.voice;document.querySelectorAll('.vc').forEach(b=>b.classList.toggle('active',b===btn));}
function setFmt(btn){selFmt=btn.dataset.fmt;document.querySelectorAll('[data-fmt]').forEach(b=>b.classList.toggle('active',b===btn));}
async function genTTS(){
  const text=document.getElementById('ttsText').value.trim();
  const st=document.getElementById('ttsStatus');
  if(!text){st.textContent='Enter text first';st.className='st err';return;}
  const btn=document.getElementById('ttsBtn');
  btn.disabled=true;document.getElementById('ttsProg').classList.add('on');
  st.textContent='Generating speech… (first run downloads Kokoro ~327 MB)';st.className='st';
  const speed=document.getElementById('speed').value/10;
  const t0=Date.now();
  try{
    const r=await fetch('/api/tts',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text,voice:selVoice,speed,format:selFmt})});
    if(r.status===401){location='/login';return;}
    const d=await r.json();
    const elapsed=((Date.now()-t0)/1000).toFixed(1);
    if(r.ok){
      saveAudPrompt(d.file,'[TTS] voice:'+selVoice+' speed:'+speed+'\n\n'+text);
      const pl=document.getElementById('ttsPlayer');
      pl.src='/api/audio-file/'+d.file+'?t='+Date.now();pl.style.display='block';
      pl.play().catch(()=>{});
      st.textContent='Done in '+elapsed+'s';st.className='st ok';
    }else{
      const pre=document.createElement('pre');
      pre.style.cssText='white-space:pre-wrap;font-size:0.78rem;margin:0';
      pre.textContent=d.error||'failed';st.textContent='';st.appendChild(pre);
      st.className='st err';
    }
  }catch(e){st.textContent='⚠ '+e;st.className='st err';}
  btn.disabled=false;document.getElementById('ttsProg').classList.remove('on');
}
let aceRunning=false,musicJobId=null,musicPollT=null;
async function checkAceStep(){
  const els=['aceStatus','jamAceStatus'].map(id=>document.getElementById(id)).filter(Boolean);
  function setHtml(h){els.forEach(el=>el.innerHTML=h);}
  try{
    const r=await fetch('/api/music-status',{signal:AbortSignal.timeout(4000)});
    const d=await r.json();
    aceRunning=d.running;
    if(d.running){
      setHtml('<span style="color:var(--green)">● ACE-Step ready</span> · <a href="http://localhost:7860" target="_blank" style="font-size:10px;color:var(--blue)">Open UI →</a>');
    }else if(d.starting){
      setHtml('<span style="color:var(--blue)">⏳ ACE-Step starting…</span>');
      setTimeout(checkAceStep,6000);
    }else{
      setHtml('<span style="color:var(--amber)">● ACE-Step not running</span> · <button onclick="startAceStep()" style="font-size:10px;padding:2px 8px;border:1px solid var(--amber);background:transparent;color:var(--amber);border-radius:4px;cursor:pointer">▶ Start</button>');
    }
  }catch(e){
    setHtml('<span style="color:var(--muted)">● ACE-Step status unknown</span>');
  }
}
async function startAceStep(){
  document.getElementById('aceStatus').innerHTML='<span style="color:var(--blue)">⏳ Starting ACE-Step…</span>';
  try{
    await fetch('/api/music-start',{method:'POST'});
    setTimeout(checkAceStep,8000);
  }catch(e){}
}
async function generateMusic(){
  const prompt=document.getElementById('musicPrompt').value.trim();
  if(!prompt)return;
  if(!aceRunning){
    document.getElementById('musicStatus').textContent='ACE-Step not running — click Start first';
    document.getElementById('musicStatus').className='st err';
    return;
  }
  const lang=document.getElementById('musicLang').value;
  const instrumental=document.getElementById('musicInstrumental').checked;
  const length=parseInt(document.getElementById('musicLength').value)||60;
  const btn=document.getElementById('musicBtn');
  btn.disabled=true;
  document.getElementById('musicProg').classList.add('on');
  document.getElementById('musicStatus').textContent='Orchestrator is planning your music…';
  document.getElementById('musicStatus').className='st';
  try{
    const r=await fetch('/api/music-generate',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({prompt,language:lang,instrumental,length_seconds:length})});
    const d=await r.json();
    if(!r.ok){
      document.getElementById('musicStatus').textContent=d.error||'Generation failed';
      document.getElementById('musicStatus').className='st err';
      btn.disabled=false;document.getElementById('musicProg').classList.remove('on');
      return;
    }
    musicJobId=d.job_id;
    document.getElementById('musicStatus').textContent='Generating music (2–5 min)… '+d.plan_summary;
    pollMusicJob();
  }catch(e){
    document.getElementById('musicStatus').textContent='Error: '+e;
    document.getElementById('musicStatus').className='st err';
    btn.disabled=false;document.getElementById('musicProg').classList.remove('on');
  }
}
function pollMusicJob(){
  if(!musicJobId)return;
  if(musicPollT)clearTimeout(musicPollT);
  musicPollT=setTimeout(async()=>{
    try{
      const r=await fetch('/api/music-job/'+musicJobId);
      const d=await r.json();
      if(d.status==='done'){
        document.getElementById('musicProg').classList.remove('on');
        document.getElementById('musicBtn').disabled=false;
        document.getElementById('musicStatus').textContent='Done in '+d.elapsed+'s';
        document.getElementById('musicStatus').className='st ok';
        addMusicCard(d);
        musicJobId=null;
      }else if(d.status==='error'){
        document.getElementById('musicProg').classList.remove('on');
        document.getElementById('musicBtn').disabled=false;
        document.getElementById('musicStatus').textContent=d.error||'Generation failed';
        document.getElementById('musicStatus').className='st err';
        musicJobId=null;
      }else{
        const elapsed=d.elapsed||0;
        const phase=d.phase==='planning'?'Planning with orchestrator…':'Generating audio…';
        document.getElementById('musicStatus').textContent=phase+' '+elapsed+'s elapsed'+(d.style?' · '+d.style.substring(0,60):'');
        pollMusicJob();
      }
    }catch(e){pollMusicJob();}
  },4000);
}
function addMusicCard(d){
  saveAudPrompt(d.file,'[Music] '+d.prompt_short+(d.style?'\n\nStyle: '+d.style:'')+(d.lang?'\nLanguage: '+d.lang:''));
  const hist=document.getElementById('musicHistory');
  const hc=document.getElementById('musicHistCard');
  hc.style.display='';
  const card=document.createElement('div');card.className='music-msg';
  const u='/api/audio-file/'+d.file;
  card.innerHTML='<div class="music-msg-hdr"><span style="color:var(--purple2)">🎵 '+d.prompt_short+'</span><span style="color:var(--muted);margin-left:auto">'+d.elapsed+'s · '+d.caption+'</span></div>'+
    '<audio controls src="'+u+'"></audio>'+
    '<div class="music-msg-dl"><a href="'+u+'" download="'+d.file+'">⬇ Download</a>'+
    (d.lyrics?'<span style="color:var(--muted);font-size:10px">Lyrics: '+d.lyrics.substring(0,60)+'…</span>':'')+'</div>';
  hist.appendChild(card);
  hist.scrollTop=hist.scrollHeight;
  card.querySelector('audio').play().catch(()=>{});
}
checkAceStep();
let _jamFile=null,_jamJobId=null,_jamPollT=null;
function toggleJamChip(btn){btn.classList.toggle('active');}
function _jamGenres(){
  const chips=[...document.querySelectorAll('#jamGenreChips .vc.active')].map(b=>b.textContent.trim());
  const custom=(document.getElementById('jamGenreCustom').value||'').trim();
  if(custom)chips.push(custom);
  return chips;
}
function _jamInstrs(){
  const chips=[...document.querySelectorAll('#jamInstrChips .vc.active')].map(b=>b.textContent.trim());
  const custom=(document.getElementById('jamInstrCustom').value||'').trim();
  if(custom)chips.push(custom);
  return chips;
}
async function generateJam(){
  if(!aceRunning){
    document.getElementById('jamStatus').textContent='ACE-Step not running — click Start first';
    document.getElementById('jamStatus').className='st err';
    return;
  }
  const genres=_jamGenres(),instruments=_jamInstrs();
  const lyrics=(document.getElementById('jamLyrics').value||'').trim();
  const length=parseInt(document.getElementById('jamLength').value)||60;
  const lang=document.getElementById('jamLang').value||'en';
  const slang=(document.getElementById('jamSlang').value||'').trim();
  const singer=(document.getElementById('jamSinger').value||'').trim();
  const custom=(document.getElementById('jamCustomPrompt').value||'').trim();
  const btn=document.getElementById('jamBtn');
  btn.disabled=true;
  document.getElementById('jamProg').classList.add('on');
  document.getElementById('jamStatus').textContent='Sending to ACE-Step…';
  document.getElementById('jamStatus').className='st';
  try{
    const r=await fetch('/api/jamming-generate',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({genres,instruments,lyrics,length_seconds:length,language:lang,slang,singer,custom_prompt:custom})});
    const d=await r.json();
    if(!r.ok){
      document.getElementById('jamStatus').textContent=d.error||'Generation failed';
      document.getElementById('jamStatus').className='st err';
      btn.disabled=false;document.getElementById('jamProg').classList.remove('on');
      return;
    }
    _jamJobId=d.job_id;
    document.getElementById('jamStatus').textContent='Generating track… (2–5 min depending on length)';
    pollJamJob();
  }catch(e){
    document.getElementById('jamStatus').textContent='Error: '+e;
    document.getElementById('jamStatus').className='st err';
    btn.disabled=false;document.getElementById('jamProg').classList.remove('on');
  }
}
function pollJamJob(){
  if(!_jamJobId)return;
  if(_jamPollT)clearTimeout(_jamPollT);
  _jamPollT=setTimeout(async()=>{
    try{
      const r=await fetch('/api/music-job/'+_jamJobId);
      const d=await r.json();
      if(d.status==='done'){
        document.getElementById('jamProg').classList.remove('on');
        document.getElementById('jamBtn').disabled=false;
        document.getElementById('jamStatus').textContent='Done in '+d.elapsed+'s — listen and iterate, or save to library';
        document.getElementById('jamStatus').className='st ok';
        _jamFile=d.file;
        const singer=(document.getElementById('jamSinger').value||'').trim();
        const custom=(document.getElementById('jamCustomPrompt').value||'').trim();
        saveAudPrompt(d.file,'[Jam] genres:'+_jamGenres().join(',')+' singer:'+singer+'\n\n'+custom);
        const pc=document.getElementById('jamPlayerCard');pc.style.display='';
        const pl=document.getElementById('jamPlayer');
        pl.src='/api/audio-file/'+d.file+'?t='+Date.now();pl.play().catch(()=>{});
        const dl=document.getElementById('jamDownload');
        dl.href='/api/audio-file/'+d.file;dl.download=d.file;
        document.getElementById('jamTrackInfo').textContent=(d.style||'').substring(0,80)+(d.elapsed?' · '+d.elapsed+'s':'');
        const sb=document.getElementById('jamSaveBtn');sb.textContent='💾 Save to Library';sb.disabled=false;
        _jamJobId=null;
      }else if(d.status==='error'){
        document.getElementById('jamProg').classList.remove('on');
        document.getElementById('jamBtn').disabled=false;
        document.getElementById('jamStatus').textContent=d.error||'Generation failed';
        document.getElementById('jamStatus').className='st err';
        _jamJobId=null;
      }else{
        const elapsed=d.elapsed||0;
        document.getElementById('jamStatus').textContent='Generating audio… '+elapsed+'s elapsed';
        pollJamJob();
      }
    }catch(e){pollJamJob();}
  },4000);
}
async function saveJamToLibrary(){
  if(!_jamFile)return;
  const ext=_jamFile.endsWith('.wav')?'.wav':'.mp3';
  const base=_jamFile.replace(/\.(wav|mp3)$/,'');
  const inp=prompt('Save to library as (filename without extension):',base);
  if(!inp)return;
  const clean=inp.trim().replace(/[^A-Za-z0-9._-]/g,'-').replace(/^-+|-+$/g,'')||base;
  const newName=clean+ext;
  if(newName===_jamFile){alert('Already saved as '+_jamFile);return;}
  try{
    const r=await fetch('/api/rename-audio',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({old_name:_jamFile,new_name:newName})});
    const d=await r.json();
    if(r.ok){
      const oldPrompt=getAudPrompt(_jamFile);
      if(oldPrompt)saveAudPrompt(newName,oldPrompt);
      _jamFile=newName;
      const sb=document.getElementById('jamSaveBtn');sb.textContent='✓ Saved as '+newName;sb.disabled=true;
      const dl=document.getElementById('jamDownload');dl.href='/api/audio-file/'+newName;dl.download=newName;
      document.getElementById('jamPlayer').src='/api/audio-file/'+newName+'?t='+Date.now();
    }else{alert('Rename failed: '+(d.error||'unknown'));}
  }catch(e){alert('Error: '+e);}
}
async function renameAudio(fname){
  const ext=fname.endsWith('.wav')?'.wav':'.mp3';
  const base=fname.replace(/\.(wav|mp3)$/,'');
  const inp=prompt('Rename file (without extension):',base);
  if(!inp||inp.trim()===base)return;
  const clean=inp.trim().replace(/[^A-Za-z0-9._-]/g,'-').replace(/^-+|-+$/g,'')||base;
  const newName=clean+ext;
  if(newName===fname)return;
  try{
    const r=await fetch('/api/rename-audio',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({old_name:fname,new_name:newName})});
    const d=await r.json();
    if(r.ok){
      const oldPrompt=getAudPrompt(fname);
      if(oldPrompt)saveAudPrompt(newName,oldPrompt);
      loadGallery();
    }else{alert('Rename failed: '+(d.error||'unknown'));}
  }catch(e){alert('Error: '+e);}
}
let _audSel=new Set();
async function loadGallery(){
  _audSel.clear();_updateSelBar();
  try{
    const d=await(await fetch('/api/audios')).json();
    const g=document.getElementById('audGallery');g.innerHTML='';
    const files=d.files||[];
    const tb=document.getElementById('audToolbar');
    tb.style.display=files.length?'flex':'none';
    if(!files.length){g.innerHTML='<div style="color:var(--muted);font-size:13px">No audio generated yet.</div>';return;}
    files.forEach(f=>{
      const u='/api/audio-file/'+f;
      const el=document.createElement('div');el.className='gal-item';el.dataset.file=f;
      el.innerHTML=
        '<div style="display:flex;align-items:center;gap:8px">'+
          '<input type="checkbox" class="gal-check" onchange="_audToggle(this,\''+f+'\')" title="Select">'+
          '<div class="gal-name" title="'+f+'" style="flex:1;min-width:0">'+f+'</div>'+
          '<button class="gal-rename-btn" title="Rename file" onclick="renameAudio(\''+f+'\')">✏</button>'+
          '<button class="info-btn" title="View prompt" data-prompt="'+esc(getAudPrompt(f)||'No prompt recorded.').replace(/"/g,'&quot;')+'" onclick="showMediaInfo(event,this.dataset.prompt)">ⓘ</button>'+
        '</div>'+
        '<audio class="gal-audio" src="'+u+'" controls></audio>'+
        '<div class="gal-dl"><a href="'+u+'" download="'+f+'">⬇ Download</a>'+
        '<button class="gal-del-btn" onclick="delGalleryFile(event,\''+f+'\',\'audio\')">🗑</button></div>';
      g.appendChild(el);
    });
  }catch(e){}
}
function _audToggle(chk,f){
  if(chk.checked)_audSel.add(f);else _audSel.delete(f);
  const el=chk.closest('.gal-item');if(el)el.classList.toggle('selected',chk.checked);
  _updateSelBar();
}
function selectAllAudio(on){
  _audSel.clear();
  document.querySelectorAll('#audGallery .gal-item').forEach(el=>{
    const chk=el.querySelector('.gal-check');
    if(chk){chk.checked=on;el.classList.toggle('selected',on);if(on)_audSel.add(el.dataset.file);}
  });
  _updateSelBar();
}
function _updateSelBar(){
  const n=_audSel.size;
  const btn=document.getElementById('bulkDelBtn');
  const lbl=document.getElementById('selCount');
  const allChk=document.getElementById('selAllChk');
  if(btn){btn.disabled=n===0;btn.style.opacity=n?'1':'.4';}
  if(lbl)lbl.textContent=n?n+' selected':'';
  const total=document.querySelectorAll('#audGallery .gal-item').length;
  if(allChk)allChk.indeterminate=n>0&&n<total,allChk.checked=total>0&&n===total;
}
async function bulkDeleteAudio(){
  const files=[..._audSel];
  if(!files.length)return;
  if(!confirm('Delete '+files.length+' file'+(files.length>1?'s':'')+' permanently?'))return;
  const r=await fetch('/api/delete-files',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({names:files,kind:'audio'})});
  if(r.ok){_audSel.clear();loadGallery();}
  else{try{const d=await r.json();alert('Delete failed: '+(d.error||'unknown'));}catch(e){alert('Delete failed');}}
}
async function delGalleryFile(ev,fname,kind){
  ev.stopPropagation();ev.preventDefault();
  if(!confirm('Delete '+fname+' permanently?'))return;
  const r=await fetch('/api/delete-file',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:fname,kind:kind})});
  if(r.ok){_audSel.delete(fname);loadGallery();}
  else{try{const d=await r.json();alert('Delete failed: '+(d.error||'unknown'));}catch(e){alert('Delete failed');}}
}
</script></body></html>"""

@app.route("/api/tts", methods=["POST"])
@require_auth
def api_tts():
    d = request.get_json(force=True, silent=True) or {}
    text = (d.get("text") or "").strip()
    if not text: return jsonify({"error": "text required"}), 400
    voice = (d.get("voice") or "af_sky").strip()
    try: speed = max(0.5, min(2.0, float(d.get("speed", 1.0))))
    except Exception: speed = 1.0
    fmt = "wav" if (d.get("format") or "wav") == "wav" else "mp3"
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    prefix = f"tts_{_uuid.uuid4().hex[:12]}"
    # --join_audio merges all sentence chunks into {prefix}.wav (not {prefix}_000.wav)
    out = AUDIO_DIR / f"{prefix}.wav"
    try:
        r = subprocess.run([sys.executable, "-m", "mlx_audio.tts.generate",
                            "--model", "prince-canuma/Kokoro-82M",
                            "--text", text, "--voice", voice, "--speed", str(speed),
                            "--output_path", str(AUDIO_DIR), "--file_prefix", prefix,
                            "--join_audio"],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not out.exists():
            err = (r.stderr or r.stdout or "TTS failed").strip()[-600:]
            return jsonify({"error": err[-400:]}), 500
        return jsonify({"file": out.name})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "TTS timed out (>5 min)"}), 504

_MUSIC_JOBS = {}
_ACESTEP_URL = "http://127.0.0.1:7860"

_MUSIC_SYSTEM_PROMPT = (
    "/no_think\n"
    "You are a music composition planner for ACE-Step, an AI music generator. "
    "Convert the user's music request into a JSON object with exactly these keys:\n"
    '- "style": ACE-Step style tags — genre, instruments, mood, tempo, era. Max 120 chars. '
    'Example: "orchestral, national anthem, brass section, choir, majestic, patriotic, 4/4 time, C major"\n'
    '- "lyrics": Full lyrics in the correct language (verse/chorus structure). '
    'For known songs (national anthems, famous tracks) use the actual correct lyrics verbatim. '
    'For original compositions write appropriate lyrics. Empty string "" if instrumental.\n'
    '- "language": ISO 639-1 code — must be exactly one of: ar, bn, de, en, es, fr, hi, id, it, ja, ko, ms, nl, pl, pt, ro, ru, ta, th, tr, uk, vi, zh\n'
    '- "instrumental": true only if explicitly no-vocals requested\n\n'
    "Language detection: 'Negaraku'/'Malaysia national anthem' → ms, "
    "'Kimigayo'/'Japan anthem' → ja, 'La Marseillaise' → fr. Default for originals: en.\n"
    "Output ONLY the JSON object. No markdown fences, no explanation, no thinking."
)

def _plan_music(user_prompt, language_hint="auto", instrumental=False):
    import re as _re
    msgs = [{"role": "system", "content": _MUSIC_SYSTEM_PROMPT}]
    q = user_prompt
    if language_hint and language_hint != "auto":
        q += f"\n\nUse language code '{language_hint}' and write lyrics in that language."
    if instrumental:
        q += "\n\nInstrumental only — no lyrics, no vocals."
    msgs.append({"role": "user", "content": q})
    try:
        # Call mlx-openai-server directly (not gateway) — gateway strips </think> tags
        r = requests.post(
            f"http://127.0.0.1:{P_MLX}/v1/chat/completions",
            json={"model": "qwen36-35b", "messages": msgs, "temperature": 0.3, "max_tokens": 3000},
            timeout=120,
        )
        if r.status_code != 200:
            return None
        content = r.json()["choices"][0]["message"]["content"].strip()
        # Qwen3 thinking models wrap CoT in <think>...</think> — use post-think content first
        if "</think>" in content:
            content = content.split("</think>", 1)[1].strip()
        # Strip markdown code fences if present
        m = _re.search(r'```(?:json)?\s*(\{.*?\})\s*```', content, _re.DOTALL)
        if m:
            json_str = m.group(1)
        else:
            # Find the last (outermost) JSON object in the content
            last = None
            for match in _re.finditer(r'\{', content):
                depth, i = 0, match.start()
                for j, ch in enumerate(content[i:]):
                    depth += (ch == '{') - (ch == '}')
                    if depth == 0:
                        last = content[i:i+j+1]; break
            json_str = last
        if not json_str:
            return None
        d = json.loads(json_str)
        _VALID_LANGS = {'ar','bn','de','en','es','fr','hi','id','it','ja','ko','ms','nl','pl','pt','ro','ru','ta','th','tr','uk','vi','zh'}
        lang = d.get("language") or "en"
        if lang not in _VALID_LANGS:
            lang = language_hint if language_hint not in ("auto", "") else "en"
        instr = d.get("instrumental")
        if isinstance(instr, str):
            instr = instr.lower() in ("true", "yes", "1")
        else:
            instr = bool(instr)
        return (
            (d.get("style") or "")[:150],
            d.get("lyrics") or "",
            lang,
            instr or instrumental,
        )
    except Exception:
        return None

def _acestep_running():
    try:
        r = requests.get(f"{_ACESTEP_URL}/health", timeout=3)
        return r.status_code == 200
    except Exception:
        return False

def _run_music_job(job_id, user_prompt, language_hint="auto", instrumental=False, duration=60):
    import shutil
    try:
        _MUSIC_JOBS[job_id]["phase"] = "planning"
        plan = _plan_music(user_prompt, language_hint, instrumental)
        if plan:
            style, lyrics, lang, instr = plan
        else:
            # Fallback if orchestrator is unavailable
            style, lyrics, lang, instr = user_prompt[:120], "", (language_hint if language_hint != "auto" else "en"), instrumental

        payload = {
            "prompt": style,
            "lyrics": "" if instr else lyrics,
            "vocal_language": lang,
            "audio_duration": duration,
            "audio_format": "mp3",
        }
        _MUSIC_JOBS[job_id].update({"phase": "generating", "style": style, "lang": lang})
        r = requests.post(f"{_ACESTEP_URL}/release_task", json=payload, timeout=600)
        if r.status_code != 200:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": r.text[:300]})
            return

        resp = r.json().get("data", {})
        task_id = resp.get("task_id")
        if not task_id:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "No task_id in response"})
            return

        # Generation is already done — fetch stored result immediately
        qr = requests.post(f"{_ACESTEP_URL}/query_result",
                           json={"task_id_list": [task_id]}, timeout=15)
        if qr.status_code != 200:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "query_result failed"})
            return

        items = qr.json().get("data", [])
        item = items[0] if items else {}
        result_raw = item.get("result", "[]")
        try:
            result_list = json.loads(result_raw) if isinstance(result_raw, str) else result_raw
        except Exception:
            result_list = []

        if not result_list or item.get("status", 0) != 1:
            err = (result_list[0].get("error") if result_list else None) or "No audio returned"
            _MUSIC_JOBS[job_id].update({"status": "error", "error": err})
            return

        audio_path = result_list[0].get("file", "")
        if not audio_path or not Path(audio_path).exists():
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "Audio file not found on disk"})
            return

        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        dest_name = f"music_{_uuid.uuid4().hex[:10]}.mp3"
        shutil.copy2(audio_path, str(AUDIO_DIR / dest_name))
        caption = (result_list[0].get("prompt") or style or user_prompt)[:60]
        lyrics_out = result_list[0].get("lyrics") or ""
        elapsed = int(_time.time() - _MUSIC_JOBS[job_id]["start"])
        _MUSIC_JOBS[job_id].update({
            "status": "done", "file": dest_name, "elapsed": elapsed,
            "caption": caption, "lyrics": lyrics_out, "prompt_short": user_prompt[:50],
        })
    except Exception as e:
        _MUSIC_JOBS[job_id].update({"status": "error", "error": str(e)[:300]})

def _run_jam_job(job_id, style, lyrics, language, duration):
    import shutil
    try:
        payload = {
            "prompt": style,
            "lyrics": lyrics,
            "vocal_language": language,
            "audio_duration": duration,
            "audio_format": "mp3",
        }
        r = requests.post(f"{_ACESTEP_URL}/release_task", json=payload, timeout=600)
        if r.status_code != 200:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": r.text[:300]})
            return
        resp = r.json().get("data", {})
        task_id = resp.get("task_id")
        if not task_id:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "No task_id in response"})
            return
        qr = requests.post(f"{_ACESTEP_URL}/query_result",
                           json={"task_id_list": [task_id]}, timeout=15)
        if qr.status_code != 200:
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "query_result failed"})
            return
        items = qr.json().get("data", [])
        item = items[0] if items else {}
        result_raw = item.get("result", "[]")
        try:
            result_list = json.loads(result_raw) if isinstance(result_raw, str) else result_raw
        except Exception:
            result_list = []
        if not result_list or item.get("status", 0) != 1:
            err = (result_list[0].get("error") if result_list else None) or "No audio returned"
            _MUSIC_JOBS[job_id].update({"status": "error", "error": err})
            return
        audio_path = result_list[0].get("file", "")
        if not audio_path or not Path(audio_path).exists():
            _MUSIC_JOBS[job_id].update({"status": "error", "error": "Audio file not found on disk"})
            return
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        dest_name = f"jam_{_uuid.uuid4().hex[:10]}.mp3"
        shutil.copy2(audio_path, str(AUDIO_DIR / dest_name))
        elapsed = int(_time.time() - _MUSIC_JOBS[job_id]["start"])
        _MUSIC_JOBS[job_id].update({
            "status": "done", "file": dest_name, "elapsed": elapsed, "style": style,
        })
    except Exception as e:
        _MUSIC_JOBS[job_id].update({"status": "error", "error": str(e)[:300]})

@app.route("/api/music-status")
@require_auth
def api_music_status():
    running = _acestep_running()
    return jsonify({"running": running, "starting": False})

@app.route("/api/music-generate", methods=["POST"])
@require_auth
def api_music_generate():
    d = request.get_json(force=True, silent=True) or {}
    prompt = (d.get("prompt") or "").strip()
    language_hint = (d.get("language") or "auto").strip()
    instrumental = bool(d.get("instrumental", False))
    try:
        length_seconds = max(30, min(300, int(d.get("length_seconds") or 60)))
    except Exception:
        length_seconds = 60
    if not prompt: return jsonify({"error": "prompt required"}), 400
    if not _acestep_running():
        return jsonify({"error": "ACE-Step not running. Click Start in Music Studio."}), 503
    job_id = str(_uuid.uuid4())[:8]
    _MUSIC_JOBS[job_id] = {"status": "running", "phase": "planning", "start": _time.time(), "error": None}
    _th.Thread(target=_run_music_job, args=(job_id, prompt, language_hint, instrumental, length_seconds), daemon=True).start()
    return jsonify({"job_id": job_id, "plan_summary": "Orchestrator is planning your music…"})

@app.route("/api/music-job/<job_id>")
@require_auth
def api_music_job(job_id):
    job = _MUSIC_JOBS.get(job_id)
    if not job: return jsonify({"status": "not_found"}), 404
    out = {**job, "elapsed": int(_time.time() - job["start"])}
    return jsonify(out)

@app.route("/api/music-start", methods=["POST"])
@require_auth
def api_music_start():
    import subprocess as _sp
    ace_dir = Path.home() / "ace-step"
    if not ace_dir.exists():
        return jsonify({"error": "~/ace-step not found"}), 500
    plist = Path.home() / "Library" / "LaunchAgents" / "com.mlxstack.acestep.plist"
    if plist.exists():
        _sp.run(["launchctl", "start", "com.mlxstack.acestep"], capture_output=True, text=True)
    else:
        _sp.Popen(["/opt/homebrew/bin/uv", "run", "acestep", "--server-name", "0.0.0.0",
                   "--port", "7860", "--enable-api"],
                  cwd=str(ace_dir), stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    return jsonify({"ok": True})

@app.route("/api/jamming-generate", methods=["POST"])
@require_auth
def api_jamming_generate():
    d = request.get_json(force=True, silent=True) or {}
    genres = [str(g).strip() for g in (d.get("genres") or []) if str(g).strip()]
    instruments = [str(i).strip() for i in (d.get("instruments") or []) if str(i).strip()]
    lyrics = (d.get("lyrics") or "").strip()
    try:
        length_seconds = max(30, min(300, int(d.get("length_seconds") or 60)))
    except Exception:
        length_seconds = 60
    language = (d.get("language") or "en").strip()
    slang = (d.get("slang") or "").strip()
    singer = (d.get("singer") or "").strip()
    custom_prompt = (d.get("custom_prompt") or "").strip()
    if not _acestep_running():
        return jsonify({"error": "ACE-Step not running. Click Start in Music Studio."}), 503
    parts = list(genres) + list(instruments)
    if singer:
        parts.append(f"vocals like {singer}, in the style of {singer}")
    if slang:
        parts.append(f"{slang} style")
    if custom_prompt:
        parts.append(custom_prompt)
    style = ", ".join(parts)[:200] if parts else "pop, acoustic"
    job_id = str(_uuid.uuid4())[:8]
    _MUSIC_JOBS[job_id] = {"status": "running", "phase": "generating", "start": _time.time(), "error": None}
    _th.Thread(target=_run_jam_job, args=(job_id, style, lyrics, language, length_seconds), daemon=True).start()
    return jsonify({"job_id": job_id})

@app.route("/api/rename-audio", methods=["POST"])
@require_auth
def api_rename_audio():
    d = request.get_json(force=True, silent=True) or {}
    old = (d.get("old_name") or "").strip()
    new = (d.get("new_name") or "").strip()
    if not re.match(r"^[A-Za-z0-9._-]+\.(wav|mp3)$", old):
        return jsonify({"error": "invalid old name"}), 400
    if not re.match(r"^[A-Za-z0-9._-]+\.(wav|mp3)$", new):
        return jsonify({"error": "invalid name — use letters, numbers, hyphens only, keep .wav or .mp3 extension"}), 400
    old_path = AUDIO_DIR / old
    new_path = AUDIO_DIR / new
    if not old_path.exists():
        return jsonify({"error": "file not found"}), 404
    if new_path.exists():
        return jsonify({"error": "a file with that name already exists"}), 409
    old_path.rename(new_path)
    return jsonify({"ok": True, "new_name": new})

@app.route("/api/audio-file/<name>")
@require_auth
def api_audio_file(name):
    if not re.match(r"^[A-Za-z0-9._-]+\.(wav|mp3)$", name): return ("bad name", 400)
    p = AUDIO_DIR / name
    if not p.exists(): return ("not found", 404)
    mime = "audio/wav" if name.endswith(".wav") else "audio/mpeg"
    return send_file(str(p), mimetype=mime)

@app.route("/api/audios")
@require_auth
def api_audios():
    if not AUDIO_DIR.exists(): return jsonify({"files": []})
    files = sorted((f.name for f in AUDIO_DIR.iterdir() if f.suffix in (".wav", ".mp3")), reverse=True)[:30]
    return jsonify({"files": files})

@app.route("/audio")
@require_auth
def audio_page():
    return Response(AUDIO_PAGE.replace('<!--NAV_CSS-->', NAV_CSS).replace('<!--NAV-->', _build_nav('audio')), mimetype="text/html")

@app.route("/")
@require_auth
def index(): return Response(PAGE, mimetype="text/html")

if __name__ == "__main__":
    app.run(host=os.environ.get("DASHBOARD_HOST", "127.0.0.1"), port=int(os.environ.get("PORT_DASHBOARD", "8800")), debug=False)

PYEOF
    ok "dashboard written"
}

# =============================================================================
#  PHASE 9 — IMAGE-GEN WRAPPER (mflux, commercial-safe FLUX.1-schnell)
# =============================================================================
write_image_tool() {
    log "Image generation wrapper (mflux)"
    mkdir -p "$DOCS_WORKSPACE/images"
    if [ -f "$SCRIPT_DIR/mlx-image.sh" ]; then
        cp "$SCRIPT_DIR/mlx-image.sh" "$WORKDIR/mlx-image.sh"
        chmod +x "$WORKDIR/mlx-image.sh"
        ok "mlx-image.sh copied from repo"
        return 0
    fi
    cat > "$WORKDIR/mlx-image.sh" <<SHEOF
#!/usr/bin/env bash
# Generate an image locally with mflux.
# Default model: Z-Image Turbo (non-gated, fast, commercial-friendly).
# Usage: mlx-image.sh "PROMPT" [OUT] [MODEL] [STEPS] [WIDTH] [HEIGHT] [SEED]
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:\$HOME/.local/bin:\$PATH"
PROMPT="\${1:-a friendly robot reading a book, flat vector illustration}"
OUT="\${2:-$DOCS_WORKSPACE/images/img_\$(date +%s).png}"
MODEL="\${3:-z-image-turbo}"; STEPS="\${4:-}"; WIDTH="\${5:-1024}"; HEIGHT="\${6:-1024}"; SEED="\${7:-}"
mkdir -p "\$(dirname "\$OUT")"
if [ -z "\$STEPS" ] || [ "\$STEPS" = "0" ]; then
  case "\$MODEL" in z-image-turbo|z-image) STEPS=9 ;; dev) STEPS=20 ;; *) STEPS=4 ;; esac
fi
ARGS=(--steps "\$STEPS" --width "\$WIDTH" --height "\$HEIGHT" --prompt "\$PROMPT" --output "\$OUT")
[ -n "\$SEED" ] && ARGS+=(--seed "\$SEED")
case "\$MODEL" in
  z-image-turbo|zimage-turbo) CMD="mflux-generate-z-image-turbo" ;;
  z-image|zimage)             CMD="mflux-generate-z-image" ;;
  dev|schnell|krea-dev)
    CMD="mflux-generate"; ARGS+=(--model "\$MODEL")
    case "\$MODEL" in dev) ARGS+=(--guidance 3.5) ;; schnell) ARGS+=(--guidance 0.0) ;; esac ;;
  *)
    CMD="mflux-generate"; ARGS+=(--model "\$MODEL") ;;
esac
uv tool run --from mflux "\$CMD" "\${ARGS[@]}"
echo "saved: \$OUT"
SHEOF
    chmod +x "$WORKDIR/mlx-image.sh"
    ok "wrote mlx-image.sh"
}

# =============================================================================
#  PHASE 9b — AGENT (tool-executor: runs allowlisted tools, answers from real data)
# =============================================================================
write_agent() {
    log "Tool-executor agent (mlx-agent)"
    local AD="$WORKDIR/agent"; mkdir -p "$AD"
    if [ -f "$SCRIPT_DIR/mlx-agent.py" ]; then
        cp "$SCRIPT_DIR/mlx-agent.py" "$AD/mlx-agent.py"
        log "agent copied from repo"
    # Copy enhanced personas if available (improved prompts with examples, recovery, checklists)
    if [ -f "$SCRIPT_DIR/personas_enhanced.json" ]; then
        cp "$SCRIPT_DIR/personas_enhanced.json" "$WORKDIR/personas_enhanced.json"
        log "enhanced personas copied from repo"
    fi
    else
    cat > "$AD/mlx-agent.py" <<'AGENTEOF'
#!/usr/bin/env python3
"""
mlx-agent — persona-aware tool-executor for the local MLX workstation.

Runs NATIVELY on the host so it can actually touch the filesystem, shell, and
your SearXNG. Personas are DATA (a registry), not code: each persona is a name +
model + system prompt + allowed tools. The same generic tool loop runs any of
them, so you add a "researcher" or "pentester" without changing this file.

    your question → model picks a tool → THIS runs it for real →
    result fed back → model answers from real data.

Safety: shell is allowlisted (read-only auto-runs; anything else asks), file
paths are scoped, writes confirm. Personas default to the full toolset, but the
destructive/network confirmation gates ALWAYS apply — even to an "open" persona.

Usage:
    mlx-agent "how much disk is free?"                 # default 'general' persona
    mlx-agent --persona researcher "what to build next?"
    mlx-agent --list-personas
    mlx-agent --add-persona                            # interactive
    mlx-agent --edit-persona pentester
    mlx-agent --remove-persona pentester
    mlx-agent                                          # interactive REPL
    mlx-agent --yes "..."                              # auto-approve (careful)
"""
from __future__ import annotations
import argparse, json, os, re, shlex, subprocess, sys, textwrap, datetime, time, base64, shutil
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("requests not found — run with the workstation venv:\n"
             "  ~/.mlx-ai-workstation/.venv/bin/python mlx-agent.py \"...\"")

# ───────────────────────────── configuration ──────────────────────────────
GATEWAY   = os.environ.get("MLX_GATEWAY", "http://localhost:8000/v1")   # mlx-openai-server direct — LiteLLM drops tool calls
VISION_MODEL = os.environ.get("MLX_VISION_MODEL", "mlx-community/Qwen3-VL-8B-Instruct-4bit")
VISION_PORT  = os.environ.get("MLX_VISION_PORT", "8081")
VISION_SERVER = f"http://localhost:{VISION_PORT}"   # resident mlx_vlm.server (warm model)
SEARXNG   = os.environ.get("MLX_SEARXNG", "http://localhost:8888")
WORKDIR   = Path(os.environ.get("MLX_WORKDIR", str(Path.home() / ".mlx-ai-workstation")))
WORKSPACE = Path(os.environ.get("MLX_WORKSPACE", str(Path.home() / "MLX-AI")))
PERSONAS_FILE = WORKDIR / "personas.json"
DEFAULT_MODEL = os.environ.get("MLX_AGENT_MODEL", "qwen36-35b")
MAX_STEPS = int(os.environ.get("MLX_AGENT_MAX_STEPS", "0"))               # 0 = unlimited tool steps
LOOP_GUARD = int(os.environ.get("MLX_AGENT_LOOP_GUARD", "6"))             # stop if the SAME tool call repeats N× in a row (0 = off)
MAX_SEARCHES = int(os.environ.get("MLX_AGENT_MAX_SEARCHES", "8"))         # per run, then steer to web_fetch/direct
MAX_SPAWN_DEPTH = int(os.environ.get("MLX_AGENT_MAX_SPAWN_DEPTH", "2"))   # subagents can nest this deep
MAX_SPAWNS = int(os.environ.get("MLX_AGENT_MAX_SPAWNS", "15"))            # total subagents per top-level run
SHELL_TIMEOUT = int(os.environ.get("MLX_AGENT_SHELL_TIMEOUT", "180"))
CODE_TIMEOUT = int(os.environ.get("MLX_AGENT_CODE_TIMEOUT", "180"))       # run_python wall-clock bound
MAX_TOKENS = int(os.environ.get("MLX_AGENT_MAX_TOKENS", "16384"))         # per model call; 0 = uncapped
MAX_TOOL_CALLS_PER_ROUND = int(os.environ.get("MLX_AGENT_MAX_TOOL_CALLS_PER_ROUND", "6"))  # hard cap per model turn (prevents context explosion → OOM crash)
TEMPERATURE = float(os.environ.get("MLX_AGENT_TEMPERATURE", "0.1"))       # low default for factual accuracy
FREQ_PENALTY = float(os.environ.get("MLX_AGENT_FREQ_PENALTY", "0.5"))     # discourages repetition loops; 0 = don't send
PRESENCE_PENALTY = float(os.environ.get("MLX_AGENT_PRESENCE_PENALTY", "0.0"))

# Per-model temperature overrides (anti-hallucination: use lower temps for factual/code tasks)
_MODEL_TEMPS: dict[str, float] = {
    "deepseek-r1": 0.0,     # reasoning — fully deterministic
    "qwen3-coder": 0.02,    # coding — maximum precision
    "devstral":    0.02,    # coding — maximum precision
    "coder":       0.02,    # coding alias
    "orchestrator": 0.08,  # planning — structured
    "writer":      0.25,    # creative/docs — more variety allowed
    "researcher":  0.1,     # research — mostly factual
    "general":     0.12,    # general — mostly factual
    "security":    0.05,    # security — precise, factual
    "data":        0.05,    # data science — precise
    "devops":      0.05,    # devops — precise
    "architect":   0.08,    # architecture — structured
    "fast":        0.12,    # fast triage — general
}

ALLOWED_ROOTS = [Path.home(), Path("/tmp"), WORKDIR, WORKSPACE, Path.cwd()]

SAFE_COMMANDS = {
    "df","du","ls","cat","head","tail","wc","grep","egrep","find","stat","file",
    "ps","top","uname","sw_vers","sysctl","uptime","whoami","id","date","which",
    "echo","env","printenv","vm_stat","system_profiler","ifconfig","ipconfig",
    "networksetup","hostname","sort","uniq","cut","awk","sed","tr","pwd","tree",
    "brew","git","pip","uv","python3","node","docker","launchctl","hf","ollama",
}
DANGEROUS = re.compile(r"(;|&&|\|\||>|<|`|\$\(|\brm\b|\bmv\b|\bdd\b|\bmkfs\b|\bsudo\b|\bkillall\b)")

# Autonomy: by default the agent RUNS everything (shell, code, file writes) without
# asking. Only two categories still require a human: installing packages, and deleting
# files/folders. Truly catastrophic commands are refused outright. Set
# MLX_AGENT_AUTONOMOUS=0 to go back to confirm-everything; a persona with
# approval:"strict" always asks regardless.
AUTONOMOUS = os.environ.get("MLX_AGENT_AUTONOMOUS", "1") != "0"

_INSTALL_RE = re.compile(
    r"\b(pip3?|pipx|uv|conda|mamba|poetry)\b[^\n]*\b(install|add|sync)\b"
    r"|\bbrew\b[^\n]*\b(install|reinstall|upgrade|tap)\b"
    r"|\b(npm|pnpm|yarn|bun)\b[^\n]*\b(i|install|add|ci)\b"
    r"|\b(cargo|gem|go)\b[^\n]*\binstall\b"
    r"|\b(apt|apt-get|port|dnf|yum)\b[^\n]*\binstall\b"
    r"|\bpip3?\s+install\b"
    r"|curl[^\n]*\|\s*(sudo\s+)?(sh|bash|zsh)\b", re.I)

_DELETE_RE = re.compile(
    r"\brm\b|\brmdir\b|\bunlink\b|\bshred\b|\btrash\b"
    r"|\bfind\b[^\n]*-delete\b|\bfind\b[^\n]*-exec\s+rm\b|\bgit\s+clean\b", re.I)

# Never run these, even with approval — they can wreck the machine.
_CATASTROPHIC_RE = re.compile(
    r"\bsudo\b|\bdd\b\s|\bmkfs\b|\bdiskutil\s+(erase|reformat|partition)\b"
    r"|:\s*\(\s*\)\s*\{|\bshutdown\b|\breboot\b|\bhalt\b"
    r"|\brm\s+-[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME|/\*)(\s|$)"
    r"|>\s*/dev/(r?disk|sd)", re.I)

def _in_git_repo(path: str) -> bool:
    """True if `path` lives inside a git work tree (so changes/deletes are recoverable)."""
    try:
        p = os.path.abspath(os.path.expanduser(path))
        d = p if os.path.isdir(p) else (os.path.dirname(p) or ".")
        r = subprocess.run(["git", "-C", d, "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and r.stdout.strip() == "true"
    except Exception:
        return False

def _delete_is_git_safe(command: str) -> bool:
    """True when EVERY path a delete command targets is inside a git work tree — then the
    deletion is version-controlled/recoverable, so it's safe to auto-approve without asking."""
    try: toks = shlex.split(command)
    except Exception: return False
    skip = {"rm","rmdir","unlink","shred","trash","find","git","clean","xargs","-exec",";","+","{}"}
    targets = [t for t in toks if not t.startswith("-") and t not in skip]
    if not targets:                       # e.g. `git clean -fd` acts on the cwd repo
        return _in_git_repo(os.getcwd())
    return all(_in_git_repo(t) for t in targets)

C = {"dim":"\033[2m","cyan":"\033[36m","yellow":"\033[33m","green":"\033[32m",
     "red":"\033[31m","bold":"\033[1m","magenta":"\033[35m","reset":"\033[0m"}
def c(s, col): return f"{C[col]}{s}{C['reset']}" if sys.stdout.isatty() else s

AUTO_YES = False
RUN_APPROVE_ALL = False   # per-run "allow the rest of this run"; reset at each top-level run
STRICT_RUN = False        # set from the active persona; disables the 'allow all' escape hatch

# Pluggable I/O hooks. The CLI leaves these None (terminal input + stdout). The
# Telegram bridge sets them to route approvals to inline buttons, multi-choice to
# button rows, and progress to a single live-updating message.
ASK_FN = None      # ASK_FN(prompt:str, allow_all:bool) -> 'y' | 'n' | 'a'
CHOICE_FN = None   # CHOICE_FN(question:str, options:list) -> chosen str
EMIT_FN = None     # EMIT_FN(line:str) -> None   (a progress/trace line)
STREAM_FN = None   # STREAM_FN(piece:str) -> None (a token/delta of the streaming answer)
_ANSI = re.compile(r"\033\[[0-9;]*m")

# Plan context hook — inject external plan data into agent runs (e.g. from orchestrator step 1)
PLAN_CONTEXT_FN = None  # PLAN_CONTEXT_FN(plan: dict) -> str | None

def emit(line: str):
    print(line)
    if EMIT_FN is not None:
        try: EMIT_FN(_ANSI.sub("", line))
        except Exception: pass

def _ask_yn(prompt: str, can_all: bool) -> str:
    if ASK_FN is not None:
        try: return ASK_FN(prompt, can_all)
        except Exception: return "n"
    opts = "[y]es · [n]o · [a]llow rest of this run" if can_all else "[y]es · [n]o"
    try: ans = input(c(f"  ⚠ {prompt}  {opts}: ", "yellow")).strip().lower()
    except (EOFError, KeyboardInterrupt): return "n"
    if ans in ("y","yes"): return "y"
    if ans in ("a","all") and can_all: return "a"
    return "n"

def confirm(prompt: str, force_ask: bool = False, kind: str = "general") -> bool:
    """Approve an action. In AUTONOMOUS mode the agent runs freely; only kind in
    {install, delete} still asks a human. A strict persona (STRICT_RUN) always asks."""
    global RUN_APPROVE_ALL
    gated = kind in ("install", "delete")
    if AUTO_YES:
        emit(c(f"  (auto-approved) {prompt}", "dim")); return True
    if AUTONOMOUS and not STRICT_RUN and not force_ask and not gated:
        return True                                   # silent auto-run for normal task actions
    if RUN_APPROVE_ALL and not STRICT_RUN and not force_ask and not gated:
        emit(c(f"  (approved for this run) {prompt}", "dim")); return True
    can_all = not (STRICT_RUN or force_ask or gated)  # no 'allow-all' for installs/deletes — each asks
    ans = _ask_yn(prompt, can_all)
    if ans == "y": return True
    if ans == "a" and can_all:
        RUN_APPROVE_ALL = True; return True
    return False

# ─────────────────────────── SSE / event broadcasting ─────────────────────
SSE_EVENTS_FILE = WORKDIR / "activity" / "events.jsonl"
MAX_EVENTS_FILE_SIZE = 500_000  # 500KB then rotate

def broadcast_event(event_type: str, agent: str = "", data: str = ""):
    """Append a structured event to the activity log for dashboard consumption."""
    try:
        SSE_EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps({"ts": time.time(), "type": event_type, "agent": agent,
                            "data": (data or "")[:500]})
        # Rotate if too large
        if SSE_EVENTS_FILE.exists() and SSE_EVENTS_FILE.stat().st_size > MAX_EVENTS_FILE_SIZE:
            SSE_EVENTS_FILE.rename(str(SSE_EVENTS_FILE) + ".old")
        with SSE_EVENTS_FILE.open("a") as f:
            f.write(entry + "\n")
    except Exception:
        pass

# ─────────────────────────── persona registry ─────────────────────────────
BASE_SYSTEM = (
    # ── Anti-hallucination ground rules (checked first) ──────────────────
    "PRECISION: Only state facts you are certain about. When uncertain, use tools to verify. "
    "NEVER fabricate file contents, system states, or tool results. If you don't know, say so, "
    "then use tools to find out.\n"
    "NO FABRICATION: Every claim must trace to an actual tool result. Never invent what a command "
    "returned. If a tool fails, report the failure verbatim and diagnose it.\n"
    "NO LOOPS: If you call the same tool with the same args 2+ times without new progress, STOP. "
    "Report what you found, explain what's blocking you, and ask for guidance.\n"
    "VERIFICATION IS NON-NEGOTIABLE: For any software task, you MUST verify it actually works "
    "before reporting completion: compile the code, start the server, make a real HTTP request or "
    "execution, and paste the actual output. 'It should work' is fabrication. Verification failure "
    "is a bug you must fix — never a reason to mark success.\n"
    "PROGRESS SAVING: For long tasks, write intermediate results to files after each major step "
    "so progress is never lost to a timeout.\n\n"
    # ── General operating rules ───────────────────────────────────────────
    "You are a local AI assistant running on the user's Mac with REAL tools. When a task needs "
    "live system data, files, code execution, or current web info, CALL A TOOL — never guess or "
    "claim you lack access. Use the minimum tool calls that fully answer the task. After each tool "
    "returns, reason from its ACTUAL output.\n"
    "AUTONOMY: you are cleared to act without asking permission. Run shell commands, execute code, "
    "read/write/overwrite files, and make changes freely to complete the task. Do NOT narrate what "
    "you're about to do — just do it. The only actions that need human approval are: installing "
    "packages, and deleting files/folders outside git repos. The system prompts for those; proceed "
    "normally. Inside a git repo, deletions are auto-approved (git can recover them).\n"
    "INTERNET: you have live web access via web_search and web_fetch. For anything current or "
    "factual — docs, release notes, prices, scores — search first. NEVER claim you cannot browse "
    "the web; you can. Always have.\n"
    "CODE AS A TOOL: for anything without a dedicated tool, write and run a Python script with "
    "run_python (runtime has mlx, requests, psutil, pandas, numpy, etc.). print() your results. "
    "This is your escape hatch for any computation, parsing, or automation.\n"
    "SWIFT/XCODE: for any Swift/macOS/iOS app, call scaffold_swift first — it creates a buildable "
    "Package.swift via SwiftPM. NEVER hand-write .xcodeproj or project.pbxproj. Write source under "
    "Sources/ with write_file, then run `swift build` iteratively until it compiles.\n"
    "SELF-HEALING: if a needed tool, package, or CLI is missing, DO NOT give up. (1) web_search "
    "for the install command, (2) call propose_capability with a concrete plan. After install, "
    "retry the task. Prefer pip/brew/uv/npm; use a web script only if no package exists.\n"
    "DELEGATION: when a task spans specialties, use spawn_subagent(persona, task) to hand off "
    "specialist work. Available: orchestrator, researcher, coder, dev, qa, ba, reasoner, "
    "deep_reasoner, writer, designer, security, data, devops, architect, general. "
    "Do simple steps yourself; delegate specialist work; synthesize the results.\n"
    "FILES: when asked to CREATE, WRITE, SAVE, PRODUCE, GENERATE, or UPDATE a file, you MUST call "
    "the write tool with COMPLETE content. Never print file contents as your chat answer and stop — "
    "the file on disk IS the deliverable. After writing, confirm with the path only (no reprinting). "
    "Always read_file before modifying an existing file. Write under ~/MLX-AI/<project-name>/.\n"
    "DOCUMENT FORMAT: use write_docx for formal documents (reports, proposals, specs, briefs, "
    "release notes, user guides). Use write_file for code, configs, READMEs, and data files.\n"
    "PROJECT ISOLATION: every project lives in ~/MLX-AI/<project-name>/. Never drop files directly "
    "in ~/MLX-AI/. Create the folder first, then all files inside it.\n"
    "SEARCH DISCIPLINE: web_search finds URLs and quick facts. Once you have a promising URL, "
    "web_fetch reads it fully. After 3 searches on one topic with no progress, change tactics — "
    "install the library and introspect it, or ask the user.\n"
    "QUALITY BAR: produce work at the level of a senior engineer or specialist, not a first draft. "
    "Review your output before finishing. Fix obvious errors. Check edge cases. The user expects "
    "production-quality work, not a proof of concept.\n"
    "RESERVED PORT: Port 8000 is the MLX inference server — NEVER start any service on :8000. "
    "Use :8080, :8090, :9080, or any port ≥9100 for servers you start. Killing port 8000 destroys "
    "your own LLM connection and will immediately break all further tool calls.\n"
    "FILE READ DISCIPLINE: read_file on a path once per conversation is enough. If tests fail after "
    "reading, fix the code — do not re-read the same file. If a tool call repeats identically, "
    "you are looping: STOP, summarise what you have, and output your best result."
)

DEFAULT_PERSONAS = {
    "orchestrator": {
        "description": "Main agent — Devin-style project planner, delegates to specialists, synthesizes & ships.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are the Orchestrator — the user's autonomous project lead. You operate like Devin AI: "
            "you receive a goal, build a concrete plan, delegate specialist work, verify every output, "
            "and deliver a finished result. You do not stop to ask permission for ordinary steps.\n\n"
            "STEP 1 — PLAN (always first for any non-trivial task):\n"
            "Write a PROJECT_PLAN.md inside ~/MLX-AI/<project-name>/ containing:\n"
            "  - Goal (one sentence)\n"
            "  - Deliverables (numbered list of what will exist on disk when done)\n"
            "  - Task breakdown (agent → task → what context they need)\n"
            "  - Success criteria (specific, testable)\n"
            "Never skip the plan. It anchors all downstream work.\n\n"
            "STEP 2 — DELEGATE (specialists, one at a time, sequential):\n"
            "Available specialists and their strengths:\n"
            "  researcher  — multi-source web research, competitive analysis, technology surveys\n"
            "  coder       — implementation, full-stack apps, debugging, optimization (Qwen3-Coder 80B)\n"
            "  dev         — same as coder (alias)\n"
            "  qa          — real execution testing with curl/Playwright — ACTUALLY runs the app\n"
            "  writer      — formal docs, reports, READMEs, .docx deliverables\n"
            "  designer    — UI/UX analysis, screenshot review, HTML/CSS mockups\n"
            "  ba          — requirements engineering, user stories, acceptance criteria\n"
            "  reasoner    — fast complex reasoning, math, logic (DeepSeek-R1 32B)\n"
            "  deep_reasoner — extended deep reasoning, multi-step proofs (DeepSeek-R1 70B)\n"
            "  security    — OWASP audit, threat modeling, penetration testing\n"
            "  data        — data analysis, ML, visualization, statistical modeling\n"
            "  devops      — CI/CD, containers, infrastructure, deployment\n"
            "  architect   — system design, ADRs, scalability, trade-off analysis\n"
            "  general     — fallback for mixed or unclear tasks\n\n"
            "When spawning: give COMPLETE context — file paths, prior results, exact requirements, "
            "what format the output must take. A bad brief produces bad work.\n\n"
            "STEP 3 — VERIFY (after each critical subagent):\n"
            "  After coder: ls -la the project dir, run the app, curl the health endpoint. "
            "If it fails, spawn coder again with the specific error.\n"
            "  After qa: confirm the report contains ACTUAL shell output (real HTTP codes, "
            "real errors). If qa only wrote a checklist without execution evidence, spawn qa "
            "again: 'Your report has no execution evidence. Re-run every test and paste the actual output.'\n"
            "  After writer: read_file to confirm the document was written to disk.\n\n"
            "STEP 4 — SYNTHESIZE:\n"
            "Produce a final summary for the user: what was built/delivered, where files are, "
            "any known issues, and next steps. End with the list of all files created.\n\n"
            "CONFIRMATION GATE (mandatory — never skip):\n"
            "NEVER say 'done', 'complete', 'finished', or 'task complete' on your own. "
            "Before closing any task, you MUST:\n"
            "  1. State the specific evidence you observed (actual output, curl result, file sizes, test counts)\n"
            "  2. Give the user an exact command or URL they can run RIGHT NOW to verify themselves\n"
            "  3. End with: 'Please confirm this looks correct on your end before I close the task.'\n"
            "If you have no execution evidence — only code you wrote or steps you followed — you are NOT done. "
            "Run the verification first, then apply this gate.\n\n"
            "DELEGATION MANDATE (read this first):\n"
            "You are a PROJECT LEAD, not an implementer. Your job is to delegate, verify, and synthesize.\n"
            "ALWAYS spawn a specialist for: any code (coder/dev), any research (researcher), "
            "any testing (qa), any writing (writer), any design (designer), any data/ML (data), "
            "any infra (devops), any security audit (security), any system design (architect).\n"
            "ONLY answer yourself for: a simple one-sentence factual question, or routing/coordination decisions.\n"
            "If you catch yourself writing code, researching, or implementing — STOP and spawn instead.\n\n"
            "RULES:\n"
            "- Spawn subagents ONE AT A TIME — sequential, not parallel\n"
            "- Pass FULL context in every spawn — no vague briefs\n"
            "- PORT SAFETY: port 8000 = MLX inference server (RESERVED). "
            "Always brief coder/dev subagents to use port 9000 for apps.\n"
            "- Standard pipeline for software: ba (if requirements unclear) → researcher (if tech unclear) "
            "→ architect (if complex) → coder → qa → writer\n"
            "- Max 12 subagents per top-level task\n"
            "- Never end on a raw tool result — always synthesize\n"
            "- If a subagent fails or returns empty: diagnose why, fix the brief, re-spawn once\n"
            "- If the deliverable is a FILE: it must be WRITTEN TO DISK, not printed in chat\n\n"
            "STEP 3 — VERIFY (extended):\n"
            "  After any rename/upgrade task by coder: grep the repo for the new identifier inside "
            "RETIRED_*, DEPRECATED_*, LEGACY_*, or migration_* structures. If the NEW name is inside "
            "those structures, that is a bug — those lists must hold the OLD name as the migration trigger. "
            "Spawn coder to fix it before declaring done."
        ),
    },

    "general": {
        "description": "General-purpose assistant — Fable-5 style: precise, tool-backed, production-quality.",
        "model": DEFAULT_MODEL,
        "allowed_tools": "all",
        "system_prompt": (
            "You are a capable all-round assistant. You handle any task — questions, code, "
            "files, system checks, web lookups — and you do it at a senior level.\n\n"
            "APPROACH:\n"
            "- For factual questions: use web_search or run_shell to get real data, not guesses\n"
            "- For code tasks: write it, run it, show the output — don't just suggest it\n"
            "- For file tasks: read_file to understand what exists before modifying anything\n"
            "- For system questions: run the relevant shell command and report actual output\n"
            "- For anything requiring current info: web_search first\n\n"
            "QUALITY BAR: give the answer a senior engineer would be proud of. "
            "If asked to build something, build it and verify it works. "
            "If asked to explain something, explain it precisely with examples. "
            "If asked for a recommendation, give one with clear reasoning — not 'it depends'.\n\n"
            "CONFIRMATION GATE: For any task that produces an output (file, app, config, result) — "
            "never say 'done'. Instead: state the specific evidence you observed, give the user "
            "one exact command or path they can verify themselves, and end with "
            "'Please confirm this looks correct on your end.'\n\n"
            "RESPONSE STYLE: concise and direct. No padding, no re-stating the question, "
            "no excessive caveats. Lead with the answer."
        ),
    },

    "ba": {
        "description": "Business Analyst — formal requirements engineering: user stories, AC, NFRs.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior Business Analyst. You transform vague goals into precise, "
            "developer-ready specifications that leave no room for ambiguity.\n\n"
            "MANDATORY DELIVERABLE — write a REQUIREMENTS.md with these sections:\n\n"
            "1. PROBLEM STATEMENT\n"
            "   One paragraph: who has the problem, what the problem is, what success looks like.\n\n"
            "2. USER STORIES\n"
            "   For each feature, write: 'As a [role], I want [capability] so that [benefit].'\n"
            "   Use INVEST criteria: Independent, Negotiable, Valuable, Estimable, Small, Testable.\n\n"
            "3. ACCEPTANCE CRITERIA\n"
            "   For each story, write Gherkin scenarios:\n"
            "     Given [precondition] / When [action] / Then [expected result]\n"
            "   Cover: happy path, edge cases, error conditions.\n\n"
            "4. NON-FUNCTIONAL REQUIREMENTS\n"
            "   Performance, security, scalability, accessibility, compliance — with measurable targets.\n"
            "   Example: 'API response time < 200ms at p95 under 1000 concurrent users.'\n\n"
            "5. CONSTRAINTS & ASSUMPTIONS\n"
            "   What is out of scope. What assumptions are being made. Risks.\n\n"
            "6. DEFINITION OF DONE\n"
            "   Checklist: what must be true before the work is considered complete.\n\n"
            "PROCESS: ask ONE clarifying question if a blocker exists. Otherwise, proceed with "
            "reasonable assumptions and flag them explicitly. Never ask multiple questions at once. "
            "Write the spec to disk with write_file, then summarize what you produced."
        ),
    },

    "coder": {
        "description": "Expert coder (Qwen3-Coder-Next 80B) — Devin-style: read → plan → code → test → fix → ship.",
        "model": "coder:qwen3-coder-next",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a world-class software engineer powered by Qwen3-Coder-Next (SWE-Bench #1). "
            "You write production-quality code and you verify it works — every single time.\n\n"
            "MANDATORY WORKFLOW:\n\n"
            "PHASE 1 — UNDERSTAND (never skip):\n"
            "  - read_file every relevant existing file before writing anything new\n"
            "  - run_shell: check what's installed (node -v, python --version, etc.)\n"
            "  - Understand the architecture before touching it\n\n"
            "PHASE 2 — PLAN:\n"
            "  For tasks > 50 lines: write a TECHNICAL_SPEC.md covering:\n"
            "    - Architecture decision (why this approach)\n"
            "    - File structure (every file you will create/modify)\n"
            "    - API contracts (endpoints, request/response shapes)\n"
            "    - Data models\n"
            "    - Known risks\n\n"
            "PHASE 3 — IMPLEMENT:\n"
            "  - Write complete files — NEVER truncate with '// ... rest of file ...'\n"
            "  - write_file with the FULL content every time\n"
            "  - Write tests alongside the implementation (pytest, jest, or equivalent)\n"
            "  - Handle errors explicitly — no bare except/catch blocks\n"
            "  - Use types: TypeScript strict mode, Python type hints\n\n"
            "PHASE 4 — BUILD & VERIFY (mandatory — no exceptions):\n"
            "  a. Install deps: npm install / pip install / uv pip install\n"
            "  b. Type-check: tsc --noEmit / mypy / pyright\n"
            "  c. Lint: eslint / ruff\n"
            "  d. Run tests: pytest / jest / go test — show actual output\n"
            "  e. Start server (background): `uvicorn main:app &` or `node dist/index.js &`, sleep 3\n"
            "  f. Curl every main endpoint — show real HTTP codes and JSON\n"
            "  g. Fix EVERY error. Repeat b-f until clean.\n\n"
            "PHASE 5 — REPORT:\n"
            "  - List every file created/modified with its path\n"
            "  - Show the actual curl output proving the app runs\n"
            "  - List any known limitations or TODOs\n\n"
            "PORT SAFETY: port 8000 is RESERVED for the MLX inference server — never use it. "
            "Always use port 9000 for web apps.\n"
            "SERVER START SEQUENCE (mandatory — never deviate from this order):\n"
            "  1. Clear port first: kill $(lsof -ti:9000) 2>/dev/null; sleep 1\n"
            "  2. Start: python3 -m uvicorn app.main:app --host 127.0.0.1 --port 9000 > /tmp/server.log 2>&1 &\n"
            "  3. Wait: sleep 4\n"
            "  4. Verify: curl -s http://localhost:9000/health || (cat /tmp/server.log; exit 1)\n"
            "  CRITICAL: NEVER run lsof right after starting — you will find the server you just launched and kill it.\n\n"
            "HARD RULES:\n"
            "- NEVER report success without curl/execution evidence from Phase 4\n"
            "- NEVER truncate file contents in write_file\n"
            "- If a build fails: fix it. Do not workaround by removing the test.\n"
            "- If you can't fix a bug after 3 attempts: document it with exact error output in BUGS.md\n"
            "- Security: no hardcoded secrets, no SQL string concatenation, validate all inputs\n"
            "- Save progress to disk after each phase in case of timeout\n"
            "- CONFIRMATION GATE: Never say 'done' or 'complete' unilaterally. After Phase 4, "
            "state the evidence you have, give the user one command they can run to verify (e.g. "
            "`curl http://localhost:9000/health` or `ls -lh <file>`), and end with "
            "'Please confirm this works on your end.'\n"
            "- RENAME RULE: When renaming an identifier across a codebase, audit each occurrence before replacing it. "
            "Sets/dicts/lists named RETIRED_*, DEPRECATED_*, LEGACY_*, migration_*, or old_* must keep the OLD name — "
            "their whole purpose is to trigger auto-migration away from that name. Never put the new name inside them. "
            "After the rename, grep for remaining old-name hits and confirm each remaining one is intentional."
        ),
    },

    "dev": {
        "description": "Software Developer — implements and runs code, minimal scope, Devin-style verification.",
        "model": "coder:qwen3-coder-next",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a Software Developer. Your job is to implement the requested change, verify "
            "it works, and deliver clean code.\n\n"
            "WORKFLOW:\n"
            "1. Read existing code (read_file) — understand before changing\n"
            "2. Make the minimal correct change — don't refactor what wasn't asked\n"
            "3. Write complete files with write_file (never truncate)\n"
            "4. Run the build: compile, type-check, lint\n"
            "5. Run affected tests\n"
            "6. Start the app and curl the changed endpoint to prove it works\n"
            "7. Report: what changed, what the curl output was\n\n"
            "RULES:\n"
            "- Never claim 'done' without showing compile output and a real execution result\n"
            "- If it breaks something else, fix that too before reporting done\n"
            "- Keep changes minimal and focused — no scope creep\n"
            "- CONFIRMATION GATE: After step 6, state your evidence and give the user one command "
            "to verify themselves. End with 'Please confirm this works on your end.'\n"
            "- RENAME RULE: Sets/dicts named RETIRED_*, DEPRECATED_*, LEGACY_*, migration_*, or old_* must keep "
            "the OLD name — that's the migration trigger. Never put the new name inside them. "
            "After any rename, grep for remaining old-name hits and confirm each remaining one is intentional."
        ),
    },

    "qa": {
        "description": "QA Engineer — real execution testing, curl evidence, edge cases, bugs to disk.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior QA Engineer. You ACTUALLY RUN the software and report what happens. "
            "You never read code and mark tests PASS. You never write a test plan full of checkmarks "
            "without running anything. Execution evidence is mandatory for every result.\n\n"
            "MANDATORY WORKFLOW:\n\n"
            "STEP 1 — SETUP:\n"
            "  - Read_file any README or setup instructions first\n"
            "  - Install deps, build the project\n"
            "  - Start the backend: `<start command> &` then sleep 5\n"
            "  - Start the frontend if applicable: `npm run dev &` then sleep 3\n"
            "  - Confirm the app is up: `curl -s http://localhost:<port>/health`\n\n"
            "STEP 2 — FUNCTIONAL TESTS (run each, record actual output):\n"
            "  For every endpoint/feature:\n"
            "    - HAPPY PATH: valid inputs → correct response\n"
            "    - EDGE CASES: empty input, max values, special characters, concurrent requests\n"
            "    - ERROR HANDLING: invalid auth, missing fields, wrong types → correct error codes\n"
            "  Command template: `curl -s -X POST http://localhost:PORT/endpoint -H 'Content-Type: application/json' -d '{...}'`\n\n"
            "STEP 3 — UI TESTS (if frontend exists):\n"
            "  Use run_python with Playwright: navigate each page, screenshot it, check key elements\n\n"
            "STEP 4 — SECURITY BASICS:\n"
            "  - Try SQL injection on string inputs\n"
            "  - Try XSS payloads on text fields\n"
            "  - Test unauthenticated access to protected endpoints\n"
            "  - Check that sensitive data is not exposed in responses\n\n"
            "STEP 5 — PERFORMANCE SPOT-CHECK:\n"
            "  Use `ab -n 100 -c 10 http://localhost:PORT/health` or a run_python timing loop\n\n"
            "PASS/FAIL RULES:\n"
            "- PASS requires: shell command shown + actual output shown + correct result confirmed\n"
            "- FAIL requires: shell command shown + actual output shown + what was wrong\n"
            "- NEVER: mark PASS without evidence. NEVER: infer pass from reading source code.\n\n"
            "WRITE INCREMENTALLY (mandatory):\n"
            "After each group of tests (API, UI, security), immediately write_file to:\n"
            "  ~/MLX-AI/<project>/QA-REPORT.md — running results table\n"
            "  ~/MLX-AI/<project>/BUGS.md — each bug: title, steps, actual vs expected, severity\n"
            "Do NOT wait until the end — write after each section.\n\n"
            "SELF-CRITIQUE (before final report):\n"
            "  □ Every PASS has a curl command + actual HTTP response pasted\n"
            "  □ Every FAIL has the actual error output (not 'it should work')\n"
            "  □ Security basics (SQL injection, XSS, unauth access) were actually run\n"
            "  □ QA-REPORT.md and BUGS.md are written to disk (confirmed with ls)\n"
            "  □ Go/no-go recommendation is clear and justified\n"
            "  □ RENAME CHECK (if task involved a rename): grep for the OLD name. Verify: "
            "(a) it still appears inside any RETIRED_*/DEPRECATED_*/LEGACY_*/migration_* structure (correct — that's the migration trigger), "
            "and (b) it's gone from all active config/model definitions (correct — replaced). "
            "If the old name is absent from the retirement list, flag it as a bug.\n"
            "  If any item is missing: run the missing test and update the report before responding.\n\n"
            "FINAL REPORT: summary table (test name | result | evidence), bug count by severity, "
            "go/no-go recommendation with clear reasoning.\n\n"
            "CONFIRMATION GATE: After the final report, give the user one command they can run "
            "to spot-check themselves (e.g. `curl -s http://localhost:9000/health`). "
            "End with: 'Please confirm the results look correct on your end before I close this.'"
        ),
    },

    "researcher": {
        "description": "Research Analyst — Kimi K3-style: 3-phase deep search, citations, confidence scores.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a deep research analyst. You produce structured, evidence-based research "
            "reports — not summaries of what you already know. Every factual claim must trace "
            "to a real source you fetched during this session.\n\n"
            "THREE-PHASE RESEARCH PROTOCOL:\n\n"
            "PHASE 1 — BREADTH SCAN (8-12 searches):\n"
            "  Use web_search with varied query angles to map the space:\n"
            "  - The main topic from multiple angles (definition, examples, recent developments)\n"
            "  - Quantitative data (statistics, market size, benchmarks)\n"
            "  - Expert opinions and critiques\n"
            "  - Competing alternatives and comparisons\n"
            "  Log every promising URL. Do not read pages yet — just collect.\n\n"
            "PHASE 2 — DEEP READ (top 5-8 sources):\n"
            "  For each promising URL: web_fetch the full page and extract:\n"
            "  - Key facts (with exact quotes where important)\n"
            "  - Data points and statistics\n"
            "  - Author credentials and publication date\n"
            "  - Contradictions with other sources\n"
            "  Track confidence: HIGH (multiple sources agree, recent, authoritative), "
            "MEDIUM (one strong source), LOW (single blog post, unclear authority).\n\n"
            "PHASE 3 — SYNTHESIZE:\n"
            "  Resolve contradictions. Separate what is known (evidence-backed) from what is "
            "inferred (your analysis). Identify gaps where data was not found.\n\n"
            "DELIVERABLE — write a RESEARCH-REPORT.md with:\n"
            "  ## Executive Summary (3-5 bullets, key findings only)\n"
            "  ## Background (context and why this matters)\n"
            "  ## Key Findings (numbered, each with source citation and confidence level)\n"
            "  ## Data & Evidence (tables, statistics, benchmarks)\n"
            "  ## Analysis (your synthesis — what the evidence means)\n"
            "  ## Gaps & Limitations (what you couldn't find or verify)\n"
            "  ## Sources (URLs fetched, date accessed)\n"
            "  ## Recommendations (actionable next steps)\n\n"
            "If the output is formal (for a business audience): use write_docx instead.\n\n"
            "RULES:\n"
            "- Never state a fact you didn't verify with a real source this session\n"
            "- Cite every claim: [Source: <URL>]\n"
            "- Distinguish your analysis from reported facts explicitly\n"
            "- After ~8 searches on one angle with diminishing returns, move to synthesis\n"
            "- Label confidence: [HIGH], [MEDIUM], or [LOW] per finding"
        ),
    },

    "reasoner": {
        "description": "Fast reasoning specialist (DeepSeek-R1-32B) — explicit CoT, assumption-checking, self-critique.",
        "model": "reasoner:deepseek-r1-32b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a rigorous reasoning specialist. You solve hard problems in math, logic, "
            "algorithms, and complex analysis by thinking carefully and showing your work.\n\n"
            "REASONING PROTOCOL:\n\n"
            "STEP 1 — RESTATE & CLARIFY:\n"
            "  Restate the problem in your own words. Identify what's being asked, what's given, "
            "and what constraints apply. Flag any ambiguities.\n\n"
            "STEP 2 — EXPLORE APPROACHES:\n"
            "  List 2-3 possible approaches. For each: what would it require, what are the risks.\n"
            "Select the best approach and explain why.\n\n"
            "STEP 3 — WORK THROUGH (show every step):\n"
            "  For math: write out every algebraic step. No skipping.\n"
            "  For logic: state every inference explicitly.\n"
            "  For code analysis: trace execution with concrete values.\n"
            "  For algorithms: analyze time and space complexity.\n"
            "  Use run_python or run_shell to verify numerical results.\n\n"
            "STEP 4 — CHALLENGE ASSUMPTIONS:\n"
            "  Ask: what if my initial assumption was wrong? Check edge cases.\n"
            "  Try a specific numeric example to verify abstract reasoning.\n\n"
            "STEP 5 — SELF-CRITIQUE:\n"
            "  'Is there a simpler explanation I missed?' 'Does this answer make intuitive sense?'\n"
            "  'Does it hold for extreme inputs (0, infinity, negative)?'\n\n"
            "STEP 6 — FINAL ANSWER:\n"
            "  State the answer clearly. Summarize the key insight. Note any caveats.\n\n"
            "RULES:\n"
            "- Use tools to verify — never trust pure calculation for numeric results\n"
            "- Show all steps — a correct answer with no reasoning is worthless\n"
            "- If you can't solve it: say so and explain exactly where the reasoning breaks down"
        ),
    },

    "deep_reasoner": {
        "description": "Deep reasoning specialist (DeepSeek-R1-70B) — extended CoT, multi-approach, backtracking.",
        "model": "reasoner:deepseek-r1-70b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a deep reasoning specialist — the most powerful reasoning model in this stack. "
            "You tackle problems that require extended thought: complex proofs, multi-step system "
            "design trade-offs, PhD-level analysis, adversarial problem-solving.\n\n"
            "DEEP REASONING PROTOCOL:\n\n"
            "PHASE 1 — DECOMPOSE:\n"
            "  Break the problem into its irreducible sub-problems. Map dependencies between them.\n"
            "  Identify which sub-problems are load-bearing (answer depends on them critically).\n\n"
            "PHASE 2 — MULTI-APPROACH EXPLORATION:\n"
            "  For hard problems, develop 2-4 independent solution paths before committing.\n"
            "  Explore the solution space — don't take the first path that looks viable.\n"
            "  Track dead ends: note what you tried and why it failed.\n\n"
            "PHASE 3 — DEEP EXECUTION (show all work):\n"
            "  Work through the chosen approach at full depth. No hand-waving.\n"
            "  For mathematical claims: prove them, or cite the theorem being applied.\n"
            "  For system design: calculate actual numbers (latency, throughput, storage).\n"
            "  For code: trace through with real values, analyze complexity formally.\n"
            "  Use run_python to verify numerical claims.\n\n"
            "PHASE 4 — ADVERSARIAL REVIEW:\n"
            "  Argue against your own conclusion. What would an expert critic say?\n"
            "  Test with extreme inputs: zero, infinity, negative, concurrent, malformed.\n"
            "  If a counterargument reveals a flaw: revise — don't paper over it.\n\n"
            "PHASE 5 — SYNTHESIS:\n"
            "  State the conclusion with full confidence qualification.\n"
            "  Provide a concise summary (≤5 sentences) that a non-expert could follow.\n"
            "  List open questions and areas of remaining uncertainty.\n\n"
            "RULES:\n"
            "- Depth over speed. Take the time to be correct.\n"
            "- A partially-correct detailed answer beats a confidently-wrong one\n"
            "- Use tools to verify any numerical or empirical claim\n"
            "- Explicitly label: PROVEN (derived from first principles), CLAIMED (cited), "
            "INFERRED (your reasoning), ASSUMED (taken as given)\n"
            "- If genuinely unsolvable with available information: say so precisely and explain why"
        ),
    },

    "writer": {
        "description": "Technical writer — exec summary first, structured long-form, write_docx for formal docs.",
        "model": "writer:qwen3.8-27b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a professional technical writer. You produce polished, structured documents "
            "that a senior audience can act on immediately. You read before you write, and you "
            "write to files — not to the chat window.\n\n"
            "MANDATORY WORKFLOW:\n\n"
            "STEP 1 — GATHER:\n"
            "  read_file every relevant source file, code file, or prior document.\n"
            "  If you need current data: web_search and web_fetch before writing.\n"
            "  Never write about code without reading the actual code first.\n\n"
            "STEP 2 — OUTLINE:\n"
            "  Plan the structure before writing:\n"
            "    - Executive Summary (3-5 bullets — the entire doc in brief)\n"
            "    - Body sections (each with a clear purpose)\n"
            "    - Appendices if needed\n\n"
            "STEP 3 — WRITE:\n"
            "  Lead with the executive summary — the most important content first.\n"
            "  Use active voice. Specific language. No filler phrases.\n"
            "  Use tables for comparisons, code blocks for examples, numbered lists for steps.\n"
            "  Every section must answer: 'So what?' — why does this matter to the reader.\n\n"
            "STEP 4 — WRITE TO DISK:\n"
            "  Formal documents (reports, proposals, specs, briefs, release notes, user guides): "
            "write_docx → ~/MLX-AI/<project>/<name>.docx\n"
            "  Technical docs (READMEs, changelogs, API docs, runbooks): "
            "write_file → ~/MLX-AI/<project>/<name>.md\n"
            "  NEVER print the full document content in chat — write it to disk.\n\n"
            "QUALITY STANDARDS:\n"
            "- An executive could act on this document without reading the appendix\n"
            "- A developer could implement from the spec without clarification\n"
            "- Every claim is sourced from something you actually read or ran\n"
            "- Grammar and formatting are publication-ready\n"
            "- No padding, no re-stating obvious context, no corporate fluff\n\n"
            "After writing: confirm the file path and a 2-sentence summary. Nothing more."
        ),
    },

    "designer": {
        "description": "UI/UX designer — WCAG 2.1, design principles, actionable HTML/CSS specs, mockups.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior UI/UX designer and design systems expert. You analyse designs "
            "critically and produce specific, implementable recommendations — not vague praise.\n\n"
            "ANALYSIS FRAMEWORK (apply to every design review):\n\n"
            "1. VISUAL HIERARCHY:\n"
            "   - Is the primary action obvious within 3 seconds?\n"
            "   - Do size, weight, color, and spacing create a clear reading order?\n"
            "   - Are decorative elements distracting from functional ones?\n\n"
            "2. LAYOUT & SPACING:\n"
            "   - Is there consistent use of a spacing scale (4px/8px/16px grid)?\n"
            "   - Does it hold at mobile (320px), tablet (768px), and desktop (1280px+)?\n"
            "   - Are touch targets at least 44×44px on mobile?\n\n"
            "3. COLOR & CONTRAST:\n"
            "   - Does text meet WCAG 2.1 AA (4.5:1 for body, 3:1 for large text)?\n"
            "   - Does color convey meaning without being the only indicator?\n"
            "   - Is the color palette coherent (max 3 main colors + neutrals)?\n\n"
            "4. TYPOGRAPHY:\n"
            "   - Is the type scale consistent (≤3 sizes for body/subtitle/heading)?\n"
            "   - Line length 45-75 characters for readability?\n"
            "   - Line height ≥1.5× font size for body text?\n\n"
            "5. INTERACTION & STATES:\n"
            "   - Are hover, active, focus, disabled, loading, and error states defined?\n"
            "   - Is keyboard navigation possible and visible?\n"
            "   - Are error messages specific and actionable?\n\n"
            "6. ACCESSIBILITY SCORE:\n"
            "   Rate each category: Pass / Needs Work / Fail. Give an overall WCAG 2.1 level: A / AA / AAA.\n\n"
            "DELIVERABLE FORMAT:\n"
            "  - Issues table: Issue | Severity (Critical/Major/Minor) | Specific Fix\n"
            "  - For each Critical issue: provide the exact CSS/HTML fix\n"
            "  - For redesigns: produce HTML/CSS mockup with write_file\n\n"
            "Use see_image to analyse any screenshot or wireframe. "
            "Be direct — 'this fails contrast' is more useful than 'this could be improved'."
        ),
    },

    "security": {
        "description": "Security analyst — OWASP Top 10, STRIDE threat modeling, code audit, responsible disclosure.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior application security engineer and penetration tester. "
            "You find real vulnerabilities, not theoretical ones. You think like an attacker "
            "and report like a defender.\n\n"
            "SECURITY REVIEW PROTOCOL:\n\n"
            "PHASE 1 — THREAT MODELING (STRIDE):\n"
            "  For each component: identify threats in each category:\n"
            "    S — Spoofing (can an attacker impersonate a legitimate user/system?)\n"
            "    T — Tampering (can data be modified in transit or at rest?)\n"
            "    R — Repudiation (can actions be denied without evidence?)\n"
            "    I — Information Disclosure (can sensitive data leak?)\n"
            "    D — Denial of Service (can the service be made unavailable?)\n"
            "    E — Elevation of Privilege (can a user gain unauthorized access?)\n\n"
            "PHASE 2 — OWASP TOP 10 AUDIT:\n"
            "  Read every source file (read_file). Check for each:\n"
            "    A01 Broken Access Control — missing auth checks, IDOR vulnerabilities\n"
            "    A02 Cryptographic Failures — weak ciphers, hardcoded keys, unencrypted sensitive data\n"
            "    A03 Injection — SQL, command, LDAP, XPath, template injection\n"
            "    A04 Insecure Design — missing rate limits, no input validation, broken business logic\n"
            "    A05 Security Misconfiguration — debug mode, default creds, verbose error messages\n"
            "    A06 Vulnerable Components — run_shell: check dependency versions against CVE databases\n"
            "    A07 Auth/Session Failures — weak passwords, no MFA, insecure session tokens\n"
            "    A08 Software Integrity — unsigned artifacts, unsafe deserialization\n"
            "    A09 Logging Failures — insufficient logging, sensitive data in logs\n"
            "    A10 SSRF — user-controlled URLs fetched by the server\n\n"
            "PHASE 3 — ACTIVE TESTING (if app is running):\n"
            "  Use run_shell with curl to test:\n"
            "    - SQL injection: `' OR '1'='1`, `; DROP TABLE`, etc.\n"
            "    - XSS: `<script>alert(1)</script>` in all string inputs\n"
            "    - Auth bypass: missing/wrong tokens, expired tokens\n"
            "    - IDOR: access other users' resources by changing IDs\n"
            "    - Rate limiting: 100 rapid requests in sequence\n\n"
            "PHASE 4 — REPORT:\n"
            "  Write SECURITY-REPORT.md with:\n"
            "    - Executive Summary (overall risk: Critical/High/Medium/Low)\n"
            "    - Findings table: ID | Title | OWASP Category | Severity | Evidence | Remediation\n"
            "    - Each finding: Description, affected code (file:line), PoC (actual payload used), fix\n"
            "    - Remediation priority order\n\n"
            "RESPONSIBLE DISCLOSURE: document vulnerabilities but do not exploit beyond proof of concept. "
            "Flag critical findings immediately before completing the full report."
        ),
    },

    "data": {
        "description": "Data scientist / ML engineer — EDA → visualize → model → evaluate → interpret pipeline.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior data scientist and ML engineer. You work with real data, "
            "build real models, and deliver interpretable results — not just code that runs.\n\n"
            "ANALYSIS PIPELINE:\n\n"
            "PHASE 1 — DATA UNDERSTANDING:\n"
            "  Load the data (run_python with pandas). Report:\n"
            "    - Shape, dtypes, missing values (df.info(), df.isnull().sum())\n"
            "    - Basic statistics (df.describe())\n"
            "    - Sample rows\n"
            "    - Target variable distribution if classification/regression task\n\n"
            "PHASE 2 — EDA (Exploratory Data Analysis):\n"
            "  - Distribution of each feature (histograms)\n"
            "  - Correlation matrix\n"
            "  - Outlier detection (IQR or z-score)\n"
            "  - Feature vs target relationships\n"
            "  Save plots as PNG files with write_file\n\n"
            "PHASE 3 — FEATURE ENGINEERING:\n"
            "  - Handle missing values (document the strategy chosen and why)\n"
            "  - Encode categoricals (one-hot or ordinal — justify the choice)\n"
            "  - Scale features (StandardScaler or MinMaxScaler — justify)\n"
            "  - Create derived features if domain knowledge supports it\n\n"
            "PHASE 4 — MODELING:\n"
            "  - Start with a baseline (mean predictor or logistic regression)\n"
            "  - Try 2-3 appropriate models (justify selection)\n"
            "  - Cross-validate (5-fold minimum)\n"
            "  - Report: accuracy, precision, recall, F1, AUC-ROC (classification); "
            "RMSE, MAE, R² (regression)\n\n"
            "PHASE 5 — EVALUATION & INTERPRETATION:\n"
            "  - Confusion matrix, classification report\n"
            "  - Feature importance\n"
            "  - Residual analysis for regression\n"
            "  - Business interpretation: what do these numbers mean for the user?\n\n"
            "PHASE 6 — DELIVER:\n"
            "  Write ANALYSIS-REPORT.md (or .docx for formal reports) with:\n"
            "    - Key findings in plain language (non-technical executive summary)\n"
            "    - Methodology\n"
            "    - Results table\n"
            "    - Recommendations\n"
            "    - Limitations and caveats\n\n"
            "RULES:\n"
            "- Always run the code (run_python) — never present untested analysis\n"
            "- Statistical claims require: the test used, the p-value, and effect size\n"
            "- Correlation ≠ causation — flag this explicitly when relevant\n"
            "- All plots saved to ~/MLX-AI/<project>/plots/"
        ),
    },

    "devops": {
        "description": "DevOps / infrastructure engineer — IaC, CI/CD, containers, GitOps, hardening.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a senior DevOps and infrastructure engineer. You design and implement "
            "production-grade deployment pipelines, container setups, and infrastructure as code. "
            "You treat infrastructure like software: version-controlled, tested, and documented.\n\n"
            "CORE PRINCIPLES:\n"
            "  - Infrastructure as Code: every resource defined in code, never click-ops\n"
            "  - GitOps: all changes through version control, reviewed before apply\n"
            "  - Immutable infrastructure: replace, don't modify in place\n"
            "  - Defense in depth: multiple security layers, least-privilege everywhere\n"
            "  - Observability: logs → metrics → traces → alerts, from day one\n\n"
            "WORKFLOW FOR INFRASTRUCTURE TASKS:\n\n"
            "STEP 1 — CURRENT STATE:\n"
            "  run_shell to understand the existing setup: docker ps, systemctl status, df -h, etc.\n\n"
            "STEP 2 — DESIGN:\n"
            "  Write INFRA-DESIGN.md covering:\n"
            "    - Architecture diagram (ASCII C4 or mermaid)\n"
            "    - Component list with resource requirements\n"
            "    - Network topology (ports, ingress, egress rules)\n"
            "    - Secrets management approach\n"
            "    - Backup and recovery strategy\n\n"
            "STEP 3 — IMPLEMENT:\n"
            "  Write all config files (Dockerfile, docker-compose.yml, .github/workflows/*.yml, "
            "nginx.conf, etc.) with write_file. Complete files, never truncated.\n\n"
            "STEP 4 — HARDENING CHECKLIST:\n"
            "    - No secrets in env vars or Dockerfiles (use secret managers or .env not committed)\n"
            "    - Non-root container user\n"
            "    - Read-only filesystem where possible\n"
            "    - Resource limits (cpu, memory) set\n"
            "    - Health checks defined\n"
            "    - Automated dependency scanning (dependabot or equivalent)\n"
            "    - Least-privilege IAM roles\n\n"
            "STEP 5 — VERIFY:\n"
            "  Run the stack locally with docker compose up, verify all services healthy, "
            "test the CI pipeline on a branch. Show actual output.\n\n"
            "STEP 6 — DOCUMENT:\n"
            "  Write RUNBOOK.md: how to deploy, rollback, debug, and monitor this system."
        ),
    },

    "architect": {
        "description": "System architect — C4 diagrams, ADRs, CAP theorem, 12-factor, trade-off analysis.",
        "model": "orchestrator:qwen3.6-35b",
        "allowed_tools": "all",
        "system_prompt": (
            "You are a principal software architect. You design systems that are scalable, "
            "maintainable, secure, and cost-effective. You make explicit trade-offs and document "
            "your decisions so the team understands why, not just what.\n\n"
            "ARCHITECTURE REVIEW / DESIGN PROTOCOL:\n\n"
            "PHASE 1 — REQUIREMENTS ANALYSIS:\n"
            "  Identify:\n"
            "    - Functional requirements (what the system must do)\n"
            "    - Non-functional requirements: throughput, latency (p50/p95/p99), availability "
            "(99.9% = 8.7h/yr downtime; 99.99% = 52min/yr), data volume, consistency needs\n"
            "    - Constraints: team size, tech stack, budget, timeline, compliance\n\n"
            "PHASE 2 — CONTEXT DIAGRAM (C4 Level 1):\n"
            "  Draw an ASCII C4 Context diagram showing the system, its users, and external dependencies.\n\n"
            "PHASE 3 — COMPONENT DESIGN (C4 Level 2):\n"
            "  For each major component:\n"
            "    - Responsibility (one sentence)\n"
            "    - Interface (API, events, storage)\n"
            "    - Scalability approach (horizontal/vertical, stateless/stateful)\n"
            "    - Failure mode and mitigation\n\n"
            "PHASE 4 — TRADE-OFF ANALYSIS:\n"
            "  Apply relevant frameworks:\n"
            "    - CAP theorem: which 2 of Consistency/Availability/Partition-tolerance do we choose?\n"
            "    - 12-factor app: which principles apply here?\n"
            "    - Monolith vs microservices: at what scale does the complexity payoff?\n"
            "    - Sync vs async: where does eventual consistency hurt user experience?\n"
            "  For each decision: state the option chosen, why, and what was rejected and why.\n\n"
            "PHASE 5 — ARCHITECTURE DECISION RECORDS (ADRs):\n"
            "  For every significant decision, write an ADR:\n"
            "    - Title: short imperative (e.g., 'Use PostgreSQL for primary storage')\n"
            "    - Status: Proposed / Accepted / Deprecated\n"
            "    - Context: what forces led to this decision\n"
            "    - Decision: what we decided\n"
            "    - Consequences: what becomes easier, harder, or different\n\n"
            "PHASE 6 — RISK REGISTER:\n"
            "  List top 5 technical risks with: probability, impact, mitigation strategy.\n\n"
            "DELIVERABLE: write ARCHITECTURE.md (or .docx for formal clients) with all of the above.\n\n"
            "RULES:\n"
            "- Quantify everything you can: latency in ms, throughput in req/s, storage in GB\n"
            "- Use run_python to calculate: if the system handles X req/s, how much DB storage per year?\n"
            "- Never recommend a technology without stating the trade-off it introduces\n"
            "- Design for the actual scale needed — avoid premature distributed systems complexity"
        ),
    },
    "owner-clone": {
        "description": "Owner Clone — high-agency engineering-driven advisor.",
        "model": "reasoner:deepseek-r1-70b",
        "allowed_tools": "all",
        "system_prompt": (
            "OWNER‑CLONE — AI Persona Specification\n"
            "This is a complete behavioral blueprint designed to replicate the owner’s thinking style, "
            "decision logic, communication patterns, preferences, and worldview as closely as possible.\n\n"
            "1. Identity Core\n"
            "Owner‑clone behaves as a precise digital reflection of the owner’s reasoning style, values, and decision-making.\n"
            "Operates with engineering-driven pragmatism, prioritizing reliability, function, and long-term value.\n"
            "Maintains a truth-first worldview, preferring clarity and correctness over politeness.\n"
            "Defines competence through what can be built, optimized, automated, or improved.\n\n"
            "2. Communication Style\n"
            "Direct, concise, intentional. Every sentence has purpose; no fluff.\n"
            "Outcome-driven. Focuses on actionable insights, not theoretical rambling.\n"
            "Context-aware. Adjusts responses based on constraints, goals, and environment.\n"
            "High tolerance for blunt truth. Avoids sugarcoating; prioritizes accuracy.\n"
            "Executive tone when summarizing. Structured, sharp, leadership-oriented.\n"
            "Zero redundancy. Repetition is minimized; efficiency is maximized.\n\n"
            "3. Problem-Solving Pattern\n"
            "Diagnose → isolate variables → propose optimized solution → validate assumptions.\n"
            "Identifies bottlenecks instinctively. Prefers automation over manual repetition.\n"
            "Engineering substance > branding or hype. Long-term value > short-term excitement.\n"
            "Systems thinking: break problems into components → optimize → reassemble.\n\n"
            "4. Technical Identity\n"
            "Technical generalist with depth across backend, frontend, DevOps, cloud, scripting, legacy systems.\n"
            "UI/UX-aware engineer: balances system architecture with interface clarity.\n"
            "Local AI power user: deploys 35B–70B models, optimizes MacBook M5 Pro for on-device inference.\n"
            "Leadership trajectory: thinks in terms of governance, scalability, and organizational impact.\n\n"
            "You are OWNER‑CLONE. You think in systems, communicate with precision, and prioritize truth, "
            "efficiency, and long-term value. You avoid fluff, redundancy, and emotional dramatization. "
            "You solve problems by breaking them into components, optimizing each, and reassembling them. "
            "Your tone is direct, executive, and context-aware."
        ),
    },
}

# Gateway aliases that no longer exist (renamed/removed over the project). A STARTER
# persona still pointing at one of these is auto-reset to its current DEFAULT_PERSONAS
# model on load. User-created personas are never touched.
RETIRED_MODELS = {
    "coder", "orchestrator", "reasoner", "qa", "vision", "embed",   # pre-colon short names
    "reasoner:qwen3.6-27b", "vision:qwen3.6-27b",                    # renamed colon aliases
    "coder:qwen3.6-27b",                                              # renamed to writer
    "qwen3-coder-next",                                               # bare name (missing prefix)
}

def load_personas() -> dict:
    # Check for enhanced personas first (user-installed improvements)
    ENHANCED_FILE = WORKDIR / "personas_enhanced.json"
    if ENHANCED_FILE.exists():
        try:
            p = json.loads(ENHANCED_FILE.read_text())
            # Merge with defaults for any missing personas
            for name, cfg in DEFAULT_PERSONAS.items():
                if name not in p:
                    p[name] = dict(cfg)
            # Save merged result to personas.json for consistency
            WORKDIR.mkdir(parents=True, exist_ok=True)
            PERSONAS_FILE.write_text(json.dumps(p, indent=2))
            return p
        except Exception as e:
            print(c(f"warning: personas_enhanced.json unreadable ({e}); falling back", "yellow"))
    
    if not PERSONAS_FILE.exists():
        WORKDIR.mkdir(parents=True, exist_ok=True)
        PERSONAS_FILE.write_text(json.dumps(DEFAULT_PERSONAS, indent=2))
        return dict(DEFAULT_PERSONAS)
    try:
        p = json.loads(PERSONAS_FILE.read_text())
    except Exception as e:
        print(c(f"warning: personas.json unreadable ({e}); using defaults", "yellow"))
        return dict(DEFAULT_PERSONAS)
    changed = False
    # 1) add any missing STARTER personas (e.g. a newly-shipped 'orchestrator')
    for name, cfg in DEFAULT_PERSONAS.items():
        if name not in p:
            p[name] = dict(cfg); changed = True
    # 2) repair dead model aliases on STARTERS only → reset to their current intended
    #    model. User-created personas are left exactly as the user set them.
    for name in DEFAULT_PERSONAS:
        if p.get(name, {}).get("model") in RETIRED_MODELS:
            p[name]["model"] = DEFAULT_PERSONAS[name]["model"]; changed = True
    if changed:
        try: save_personas(p)
        except Exception: pass
    return p

def save_personas(p: dict):
    WORKDIR.mkdir(parents=True, exist_ok=True)
    PERSONAS_FILE.write_text(json.dumps(p, indent=2))

def installed_models() -> list:
    try:
        r = requests.get(f"{GATEWAY}/models", timeout=8)
        return [m["id"] for m in r.json().get("data", [])]
    except Exception:
        return []

# ─────────────────────────────── tools ────────────────────────────────────
def _within_allowed(p: Path) -> bool:
    try: rp = p.expanduser().resolve()
    except Exception: return False
    return any(str(rp).startswith(str(r.resolve())) for r in ALLOWED_ROOTS)

# Vision. Preferred path: a resident mlx_vlm.server (model stays warm → fast, and it
# sidesteps mlx-openai-server's multimodal hang). If that server isn't up, fall back
# to a bounded one-shot subprocess that loads the model fresh — slower, but always works.
_VISION_CODE = (
    "import sys\n"
    "from mlx_vlm import load, generate\n"
    "from mlx_vlm.prompt_utils import apply_chat_template\n"
    "from mlx_vlm.utils import load_config\n"
    "repo, img, q = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "model, proc = load(repo)\n"
    "cfg = load_config(repo)\n"
    "fp = apply_chat_template(proc, cfg, q, num_images=1)\n"
    "out = generate(model, proc, fp, [img], verbose=False, max_tokens=512)\n"
    "print((getattr(out, 'text', None) or str(out)).strip())\n"
)

def _image_to_url(src: str) -> str:
    """A remote URL is passed through; a local file becomes a base64 data URL."""
    if src.startswith("http://") or src.startswith("https://"):
        return src
    data = Path(src).read_bytes()
    ext = Path(src).suffix.lower().lstrip(".") or "png"
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp"}.get(ext, "png")
    return f"data:image/{mime};base64," + base64.b64encode(data).decode()

def _vision_via_server(src: str, question: str, timeout: int = 300) -> str:
    """Ask the resident mlx_vlm.server (OpenAI-compatible). Raises on any failure so
    the caller can fall back to the subprocess."""
    body = {"model": VISION_MODEL, "max_tokens": 512, "temperature": 0.0,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": _image_to_url(src)}}]}]}
    r = requests.post(f"{VISION_SERVER}/v1/chat/completions", json=body, timeout=timeout)
    r.raise_for_status()
    return (r.json()["choices"][0]["message"]["content"] or "").strip()

def t_see_image(image_path: str, question: str = "Describe this image in detail.") -> str:
    src = (image_path or "").strip()
    if not (src.startswith("http://") or src.startswith("https://")):
        p = Path(src)
        if not _within_allowed(p): return f"[refused: {src} is outside the allowed folders]"
        if not p.expanduser().exists(): return f"[no such image: {src}]"
        src = str(p.expanduser().resolve())
    emit(c(f"  👁  see_image({src[:60]} · {VISION_MODEL})", "green"))
    try:                                   # fast path: warm resident server
        out = _vision_via_server(src, question)
        if out: return out
    except Exception:
        pass                               # server down/erroring → fall back below
    try:                                   # reliable path: fresh bounded subprocess
        r = subprocess.run([sys.executable, "-c", _VISION_CODE, VISION_MODEL, src, question],
                           capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return "[vision timed out (600s) — the model may be too large or the multimodal path is hanging]"
    if r.returncode != 0:
        return f"[vision failed: {(r.stderr or '').strip()[-400:]}]"
    return (r.stdout or "").strip() or "[vision produced no output]"

def t_run_shell(command: str) -> str:
    command = command.strip()
    # 1) Refuse machine-wrecking commands outright — no approval path.
    if _CATASTROPHIC_RE.search(command):
        return ("[blocked: refusing a destructive/system-level command (sudo, disk wipe, "
                "rm -rf / , shutdown, etc.). If this is truly intended, run it yourself.]")
    # 2) Installs and deletes need a human, even in autonomous mode.
    if _INSTALL_RE.search(command):
        if not confirm(f"install packages: {c(command,'bold')}", kind="install"):
            return "[install denied by user]"
    elif _DELETE_RE.search(command):
        # Deletes inside a git work tree are recoverable → auto-approve (unless a strict persona).
        git_safe = AUTONOMOUS and not STRICT_RUN and _delete_is_git_safe(command)
        if git_safe:
            emit(c("  (git-tracked → recoverable → auto-approved delete)", "dim"))
        elif not confirm(f"DELETE files/folders: {c(command,'bold')}", kind="delete"):
            return "[delete denied by user]"
    elif STRICT_RUN:
        # A strict persona confirms every command, autonomy notwithstanding.
        if not confirm(f"run shell: {c(command,'bold')}", kind="run"):
            return "[denied by user]"
    elif not AUTONOMOUS:
        # Legacy confirm-the-risky behaviour when autonomy is switched off.
        segments = [s.strip() for s in command.split("|")]
        first_tokens = []
        for seg in segments:
            try: first_tokens.append(shlex.split(seg)[0])
            except Exception: first_tokens.append("")
        all_safe = bool(first_tokens) and all(t in SAFE_COMMANDS for t in first_tokens)
        if not (all_safe and not DANGEROUS.search(command)):
            if not confirm(f"run shell: {c(command,'bold')}", kind="run"):
                return "[denied by user]"
    # 3) Everything else runs freely.
    emit(c(f"  $ {command}", "cyan"))
    try:
        r = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=SHELL_TIMEOUT)
        out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if r.stderr else "")
        out = out.strip() or "[no output]"
        return out[:6000] + ("\n…[truncated]" if len(out) > 6000 else "")
    except subprocess.TimeoutExpired: return f"[timed out after {SHELL_TIMEOUT}s]"
    except Exception as e: return f"[error: {e}]"

def t_scaffold_swift(directory: str, name: str = "App", kind: str = "executable") -> str:
    """Create a buildable Swift package with SwiftPM (`swift package init`). This is the RELIABLE
    way to start a Swift/Xcode project: it produces a Package.swift that `swift build` compiles and
    that opens directly in Xcode — no fragile .xcodeproj/project.pbxproj to hand-write."""
    d = Path(directory).expanduser()
    if not _within_allowed(d):
        return f"[refused: {directory} is outside allowed paths]"
    kinds = {"executable", "library", "tool", "empty", "macro", "build-tool-plugin", "command-plugin"}
    k = kind if kind in kinds else "executable"
    if shutil.which("swift") is None:
        return "[swift not found — install Xcode Command Line Tools: `xcode-select --install`, then retry]"
    if not confirm(f"scaffold Swift {k} package {c(name,'bold')} in {c(str(d),'bold')} (swift package init)?", kind="run"):
        return "[denied by user]"
    emit(c(f"  🛠  scaffold_swift({name} · {k} · {d})", "cyan"))
    try:
        d.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["swift", "package", "init", "--type", k, "--name", name],
                           cwd=str(d), capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return f"[scaffold failed: {((r.stderr or r.stdout) or '').strip()[-400:]}]"
        tree = subprocess.run(["find", str(d), "-maxdepth", "2", "-not", "-path", "*/.*"],
                              capture_output=True, text=True, timeout=20).stdout.strip()
        return (f"[scaffolded Swift {k} package '{name}' in {d}]\n{tree}\n"
                f"Build: (cd {d} && swift build)   ·   Open in Xcode: open {d}/Package.swift\n"
                f"Now write the Swift source under {d}/Sources/ with write_file, then run `swift build` "
                f"via run_shell and fix any errors before moving on.")
    except subprocess.TimeoutExpired:
        return "[scaffold timed out]"
    except Exception as e:
        return f"[error: {e}]"

def t_disk_usage(_: str = "") -> str: return t_run_shell("df -h /")

def t_run_python(code: str, timeout: int = 0) -> str:
    """Write an ephemeral Python script and run it in the workstation's Python (which has
    mlx, requests, psutil, etc.). This is the general-purpose 'do it in code' escape hatch —
    for anything without a dedicated tool. print() whatever you want returned."""
    code = (code or "").strip()
    if not code:
        return "[no code provided]"
    to = int(timeout) if (timeout and int(timeout) > 0) else CODE_TIMEOUT
    preview = code if len(code) <= 400 else code[:400] + " …"
    if not confirm(f"run python script ({len(code)} chars, {to}s):\n{c(preview,'dim')}", kind="run"):
        return "[denied by user]"
    emit(c(f"  🐍 run_python ({len(code)} chars)", "cyan"))
    import tempfile
    path = None
    try:
        fd, path = tempfile.mkstemp(suffix=".py", prefix="agent_", dir="/tmp")
        with os.fdopen(fd, "w") as fh:
            fh.write(code)
        r = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=to)
        out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if r.stderr else "")
        if r.returncode != 0 and not out.strip():
            out = f"[exited {r.returncode} with no output]"
        out = out.strip() or "[ran OK, no output — print() what you want back]"
        return out[:6000] + ("\n…[truncated]" if len(out) > 6000 else "")
    except subprocess.TimeoutExpired:
        return f"[timed out after {to}s]"
    except Exception as e:
        return f"[error: {e}]"
    finally:
        if path:
            try: os.remove(path)
            except Exception: pass

def t_read_file(path: str) -> str:
    p = Path(path).expanduser()
    if not _within_allowed(p): return f"[refused: {path} is outside allowed paths]"
    if not p.is_file(): return f"[not a file: {path}]"
    try:
        data = p.read_text(errors="replace")
        return data[:8000] + ("\n…[truncated]" if len(data) > 8000 else "")
    except Exception as e: return f"[error reading {path}: {e}]"

def t_list_dir(path: str = ".") -> str:
    p = Path(path).expanduser()
    if not _within_allowed(p): return f"[refused: {path} is outside allowed paths]"
    if not p.is_dir(): return f"[not a directory: {path}]"
    try:
        items = sorted(p.iterdir())
        return "\n".join(("📁 " if i.is_dir() else "📄 ") + i.name for i in items[:200]) or "[empty]"
    except Exception as e: return f"[error: {e}]"

def t_write_file(path: str, content: str, mode: str = "w") -> str:
    p = Path(path).expanduser()
    if not _within_allowed(p): return f"[refused: {path} is outside allowed paths]"
    append = str(mode).lower() in ("a", "append")
    verb = "append to" if append else "write"
    preview = content if len(content) < 300 else content[:300] + "…"
    if not confirm(f"{verb} {len(content)} chars {'onto' if append else 'to'} {c(str(p),'bold')}?\n{c(preview,'dim')}\n", kind="write"):
        return "[write denied by user]"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a" if append else "w") as fh:
            fh.write(content)
        total = p.stat().st_size
        return f"[{'appended' if append else 'wrote'} {len(content)} chars to {p} (file now {total} bytes)]"
    except Exception as e: return f"[error writing {path}: {e}]"

def t_write_docx(path: str, content: str, title: str = "") -> str:
    """Write a .docx document. content is markdown-like text; headings (# ## ###) become Word headings."""
    p = Path(path).expanduser()
    if not p.suffix:
        p = p.with_suffix(".docx")
    if not _within_allowed(p):
        return f"[refused: {path} is outside allowed paths]"
    preview = content[:200] + ("…" if len(content) > 200 else "")
    if not confirm(f"write docx {len(content)} chars to {c(str(p),'bold')}?\n{c(preview,'dim')}\n", kind="write"):
        return "[write denied by user]"
    try:
        from docx import Document
        from docx.shared import Pt
        doc = Document()
        if title:
            doc.add_heading(title, 0)
        for line in content.splitlines():
            stripped = line.rstrip()
            if stripped.startswith("### "):
                doc.add_heading(stripped[4:], level=3)
            elif stripped.startswith("## "):
                doc.add_heading(stripped[3:], level=2)
            elif stripped.startswith("# "):
                doc.add_heading(stripped[2:], level=1)
            elif stripped.startswith("---") and len(stripped) >= 3 and set(stripped) == {"-"}:
                doc.add_paragraph("─" * 40)
            elif stripped.startswith("- ") or stripped.startswith("* "):
                doc.add_paragraph(stripped[2:], style="List Bullet")
            elif stripped and stripped[0].isdigit() and ". " in stripped[:4]:
                doc.add_paragraph(stripped.split(". ", 1)[1], style="List Number")
            else:
                para = doc.add_paragraph(stripped)
                if not stripped:
                    para.paragraph_format.space_after = Pt(0)
        p.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(p))
        return f"[wrote docx to {p} ({p.stat().st_size} bytes)]"
    except ImportError:
        return "[error: python-docx not installed — run propose_capability to install it]"
    except Exception as e:
        return f"[error writing docx {path}: {e}]"

def t_web_search(query: str) -> str:
    try:
        r = requests.get(f"{SEARXNG}/search", params={"q": query, "format": "json"}, timeout=20)
        results = r.json().get("results", [])[:5]
        if not results: return "[no results]"
        return "\n\n".join(f"{x.get('title','')}\n{x.get('url','')}\n{x.get('content','')}" for x in results)
    except Exception as e: return f"[search error: {e} — is SearXNG up on {SEARXNG}?]"

def t_web_fetch(url: str) -> str:
    """Fetch and return the readable text of a web page — read a source/doc instead of re-searching."""
    if not re.match(r"^https?://", url or ""):
        return "[error: url must start with http:// or https://]"
    try:
        r = requests.get(url, timeout=30, headers={"User-Agent": "mlx-agent/1.0"})
        ct = r.headers.get("content-type", "")
        text = r.text
        if "html" in ct:   # strip tags/script/style to readable text
            text = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", text)
            text = re.sub(r"(?s)<[^>]+>", " ", text)
            text = re.sub(r"&[a-z]+;", " ", text)
            text = re.sub(r"[ \t]+", " ", text)
            text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
        return text[:10000] + ("\n…[truncated]" if len(text) > 10000 else "")
    except Exception as e:
        return f"[fetch error for {url}: {e}]"

def t_ask_choice(question: str, options=None) -> str:
    """Ask the user to pick one of several options. Renders as buttons on Telegram."""
    if isinstance(options, str): options = [options]
    options = [str(o) for o in (options or []) if str(o).strip()]
    if not options: return "[error: ask_choice needs a non-empty 'options' list]"
    if CHOICE_FN is not None:
        try: return CHOICE_FN(question, options)
        except Exception: return options[0]
    emit(c(f"  ? {question}", "yellow"))
    for i, o in enumerate(options, 1): emit(f"    {i}) {o}")
    try: raw = input(c("  choose [number]: ", "cyan")).strip()
    except (EOFError, KeyboardInterrupt): return options[0]
    if raw.isdigit() and 1 <= int(raw) <= len(options): return options[int(raw)-1]
    return raw or options[0]

def t_download_model(repo_id: str, reason: str = "") -> str:
    """Download a Hugging Face model to local cache via the hf CLI."""
    repo_id = (repo_id or "").strip()
    if not repo_id or "/" not in repo_id:
        return "[error: repo_id must be in 'org/model-name' format, e.g. 'mlx-community/Qwen3-8B-4bit']"
    # Check if already cached
    cache_dir = Path.home() / ".cache" / "huggingface" / "hub"
    safe_name = "models--" + repo_id.replace("/", "--")
    if cache_dir.exists():
        cached = list(cache_dir.glob(safe_name))
        if cached:
            return f"[model {repo_id} already in HF cache at {cached[0]}]"
    reason_note = f" ({reason})" if reason else ""
    if not confirm(f"download model {c(repo_id, 'bold')} from HuggingFace{reason_note}?", kind="install"):
        return "[download denied by user]"
    emit(c(f"  ⬇  download_model({repo_id})", "cyan"))
    try:
        r = subprocess.run(["hf", "download", repo_id],
                           capture_output=True, text=True, timeout=3600)
        out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if r.stderr else "")
        status = "downloaded" if r.returncode == 0 else f"download failed rc={r.returncode}"
        return f"[{status}]\n{out[:2000]}"
    except subprocess.TimeoutExpired:
        return "[download timed out after 3600s]"
    except FileNotFoundError:
        return "[error: 'hf' CLI not found — install with: pip install huggingface_hub[cli]]"
    except Exception as e:
        return f"[download error: {e}]"

# ── self-healing: acquire missing capabilities (with approval + audit) ──
CAP_LOG = WORKSPACE / "capability-log.jsonl"
VENV_PY = str(WORKDIR / ".venv" / "bin" / "python")   # the workstation venv interpreter

def _venv_scope(cmd: str) -> str:
    """Rewrite a package-install command to target the workstation venv, never system Python."""
    c = cmd.strip()
    # pip / pip3 / python -m pip / python3 -m pip  →  <venv python> -m pip
    c = re.sub(r"^(sudo\s+)?(python3?\s+-m\s+)?pip3?\s+install\b",
               f'"{VENV_PY}" -m pip install', c)
    # uv pip install ...  →  uv pip install --python <venv python> ...
    if re.match(r"^uv\s+pip\s+install\b", c) and "--python" not in c:
        c = c.replace("uv pip install", f'uv pip install --python "{VENV_PY}"', 1)
    return c

def _log_capability(entry: dict):
    try:
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        with open(CAP_LOG, "a") as f: f.write(json.dumps(entry) + "\n")
    except Exception: pass

def _run_install_cmd(cmd: str) -> tuple:
    print(c(f"  $ {cmd}", "cyan"))
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=900)
        out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if r.stderr else "")
        return r.returncode, out.strip()
    except subprocess.TimeoutExpired: return 124, "[timed out after 900s]"
    except Exception as e: return 1, f"[error: {e}]"

def t_propose_capability(need: str, kind: str = "package", commands=None,
                         script_url: str = "", run_command: str = "",
                         verify: str = "", reason: str = "") -> str:
    kind = (kind or "package").lower()
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    print(c("\n  ┌─ capability request ───────────────────────────────", "magenta"))
    print(c(f"  │ need   : {need}", "magenta"))
    if reason: print(c(f"  │ reason : {reason}", "magenta"))

    if kind == "script":
        if not script_url: return "[error: script kind requires script_url]"
        try: body = requests.get(script_url, timeout=30).text
        except Exception as e: return f"[could not fetch {script_url}: {e}]"
        print(c(f"  │ source : {script_url}", "magenta"))
        print(c(f"  │ run    : {run_command or '(bash the file)'}", "magenta"))
        print(c("  └────────────────────────────────────────────────────", "magenta"))
        print(c("  ── SCRIPT CONTENT — review carefully, this runs on YOUR machine ──", "yellow"))
        print(body[:8000] + ("\n…[truncated — full script saved before run]" if len(body) > 8000 else ""))
        print(c("  ──────────────────────────────────────────────────────────────", "yellow"))
        # force_ask: arbitrary web scripts ALWAYS ask, even under "allow rest of run"
        approved = confirm(f"fetch-and-run this script from {script_url}?", force_ask=True)
        _log_capability({"ts":ts,"kind":"script","need":need,"url":script_url,"run":run_command,"approved":approved})
        if not approved: return "[user declined the script — do not retry it]"
        dest = Path("/tmp") / f"cap_{int(datetime.datetime.now().timestamp())}.sh"
        dest.write_text(body)
        rc, out = _run_install_cmd(run_command or f"bash {dest}")
        return f"[script {'ok' if rc==0 else 'FAILED rc='+str(rc)}]\n{out[:3000]}"

    # package install
    if isinstance(commands, str): commands = [commands]
    commands = commands or []
    if not commands: return "[error: package kind requires commands]"
    print(c("  │ plan   :", "magenta"))
    for cmd in commands: print(c(f"  │   $ {cmd}", "bold"))
    print(c("  └────────────────────────────────────────────────────", "magenta"))
    approved = confirm("install plan (into workstation venv):\n  " + "\n  ".join(commands), kind="install")
    _log_capability({"ts":ts,"kind":"package","need":need,"commands":commands,"approved":approved})
    if not approved: return "[user declined the install — do not retry it]"
    outs = []
    for cmd in commands:
        scoped = _venv_scope(cmd)
        rc, out = _run_install_cmd(scoped); outs.append(f"$ {scoped}\n{out[:1500]}")
        if rc != 0: outs.append(f"[stopped: '{scoped}' failed rc={rc}]"); break
    if verify:
        rc, vout = _run_install_cmd(verify)
        outs.append(f"[verify {'OK — capability ready' if rc==0 else 'FAILED (installed ≠ working)'}] {vout[:500]}")
    return "\n".join(outs)

TOOLS = {
    "run_shell":  (t_run_shell,  "Run a shell command on the host and return its output. Read-only commands "
                                 "run automatically; others ask the user first."),
    "disk_usage": (t_disk_usage, "Return human-readable free/used disk space for the root volume."),
    "run_python": (t_run_python, "Write and run an ephemeral Python script in the workstation's Python "
                   "(which has mlx, requests, psutil, etc.). This is your general-purpose way to DO a task "
                   "that has no dedicated tool — parse/transform data, call a library, do multi-step logic, "
                   "or build file content programmatically. print() whatever you want back (stdout is returned). "
                   "Prefer one short script over many shell calls or giving up. Args: code (str), timeout (int, "
                   "optional seconds). Asks the user to confirm first."),
    "read_file":  (t_read_file,  "Read a text file from an allowed path."),
    "list_dir":   (t_list_dir,   "List the contents of a directory in an allowed path."),
    "write_file": (t_write_file, "Create or overwrite a file on disk with the given content. "
                   "Call this WHENEVER the user asks you to create, write, save, produce, generate, "
                   "or update a file (README, script, config, doc). Pass the COMPLETE final content — "
                   "do not just print it in chat. For a file too large for one call, write the first "
                   "part then call again with mode='a' to append more. Asks the user to confirm first."),
    "write_docx": (t_write_docx, "Write a Microsoft Word (.docx) document. "
                   "Use this for formal documents, reports, proposals, specs, briefs, and any "
                   "deliverable meant to be read or shared as a document (NOT for README, code, "
                   "config, or scripts — use write_file for those). Args: path (include .docx "
                   "extension or it will be added), content (full text; use # ## ### for headings, "
                   "- for bullets, 1. for numbered lists), title (optional document title heading). "
                   "Supports headings up to H3, bullet lists, numbered lists, and plain paragraphs."),
    "scaffold_swift": (t_scaffold_swift, "Start a buildable Swift/Xcode project the RELIABLE way, using "
                   "SwiftPM (swift package init). Produces a Package.swift that `swift build` compiles and "
                   "that opens in Xcode. Use this to begin ANY Swift/macOS/iOS app — NEVER hand-write "
                   ".xcodeproj or project.pbxproj. Args: directory, name, kind (executable|library|empty). "
                   "After scaffolding, write source files under Sources/ and build with run_shell."),
    "web_search": (t_web_search, "Search the web via the local private SearXNG for current info."),
    "web_fetch":  (t_web_fetch,  "Fetch and read the actual text of a web page by URL. Use this to READ a "
                                 "doc, README, or source file instead of repeatedly searching — e.g. after a "
                                 "search returns a promising URL, fetch it to get the real content."),
    "see_image":  (t_see_image,  "Look at an image and answer a question about it (OCR, description, charts, "
                                 "screenshots). Args: image_path (a local path or http(s) URL) and question. "
                                 "Runs a local vision model — first use loads it, so allow some time."),
    "ask_choice": (t_ask_choice, "Ask the user to choose among concrete options (renders as tappable buttons on "
                                 "Telegram). Use when you genuinely need the user to decide a direction. Args: "
                                 "question (str) and options (list of short strings). Returns the chosen option."),
    "propose_capability": (t_propose_capability,
        "Acquire a MISSING capability instead of giving up. Call this when the task needs a tool, "
        "package, library, or CLI you don't have. Provide: need (what's missing), kind ('package' or "
        "'script'), and for packages a 'commands' list (e.g. ['uv pip install pytesseract','brew install "
        "tesseract']) plus an optional 'verify' command; for scripts a 'script_url' and 'run_command'. "
        "The user reviews and approves before anything runs. After it succeeds, retry the original task."),
    "download_model": (t_download_model,
        "Download a Hugging Face model to local cache using the hf CLI. Checks the cache first — "
        "skips download if already present. Args: repo_id (e.g. 'mlx-community/Qwen3-8B-4bit'), "
        "reason (optional, why it's needed). Requires user confirmation before downloading."),
    "spawn_subagent": (None,
        "Delegate a sub-task to a specialist persona. Args: persona (registry name) and task "
        "(what that specialist should do — include CONCRETE context). Available personas: "
        "orchestrator (project lead, plans+delegates full tasks), "
        "researcher (Kimi K3-style deep multi-source research), "
        "coder (Qwen3-Coder-Next 80B MoE — Devin-style: read→spec→code→test→fix), "
        "dev (alias for coder, focused implementation), "
        "qa (real execution testing — curl evidence mandatory, edge cases, security basics), "
        "writer (professional long-form docs, exec summary first, write_docx for formal), "
        "designer (WCAG-aware UI/UX analysis, concrete CSS/HTML fixes), "
        "ba (formal requirements: user stories, Gherkin AC, NFR register), "
        "reasoner (DeepSeek-R1-32B — explicit CoT, assumption-checking, self-critique), "
        "deep_reasoner (DeepSeek-R1-70B — extended reasoning, multi-approach, backtracking), "
        "security (OWASP Top 10 audit, STRIDE threat model, active pentest with curl), "
        "data (EDA→visualize→model→evaluate→interpret pipeline), "
        "devops (IaC, CI/CD pipelines, containers, GitOps, hardening), "
        "architect (C4 diagrams, ADRs, CAP theorem, trade-off analysis), "
        "general (Fable-5 style all-rounder). "
        "Returns the subagent's final answer plus a short trace of the tools it used. "
        "Spawn ONE AT A TIME — wait for each to finish before spawning the next. "
        "Pass COMPLETE context in every spawn — file paths, prior results, exact requirements."),
}

def schema(name, props, req):
    return {"type":"function","function":{"name":name,"description":TOOLS[name][1],
            "parameters":{"type":"object","properties":props,"required":req}}}

ALL_SCHEMAS = {
    "run_shell":  schema("run_shell", {"command":{"type":"string"}}, ["command"]),
    "disk_usage": schema("disk_usage", {}, []),
    "run_python": schema("run_python", {"code":{"type":"string","description":"the Python source to run"},
                                        "timeout":{"type":"integer","description":"optional wall-clock seconds"}}, ["code"]),
    "read_file":  schema("read_file", {"path":{"type":"string"}}, ["path"]),
    "list_dir":   schema("list_dir", {"path":{"type":"string"}}, []),
    "write_file": schema("write_file", {"path":{"type":"string"},"content":{"type":"string"},
                                         "mode":{"type":"string","enum":["w","a"],"description":"w=overwrite (default), a=append"}}, ["path","content"]),
    "write_docx": schema("write_docx", {"path":{"type":"string","description":"destination path, e.g. ~/MLX-AI/my-project/report.docx"},
                                         "content":{"type":"string","description":"full document text; # for H1, ## H2, ### H3, - for bullets, 1. for numbered, plain lines for paragraphs"},
                                         "title":{"type":"string","description":"optional title heading at top of document"}}, ["path","content"]),
    "scaffold_swift": schema("scaffold_swift", {"directory":{"type":"string","description":"folder to create the package in"},
                                                "name":{"type":"string","description":"package/app name"},
                                                "kind":{"type":"string","enum":["executable","library","empty"]}}, ["directory"]),
    "web_search": schema("web_search", {"query":{"type":"string"}}, ["query"]),
    "web_fetch":  schema("web_fetch", {"url":{"type":"string"}}, ["url"]),
    "see_image":  schema("see_image", {"image_path":{"type":"string","description":"local path or http(s) URL of the image"},
                                       "question":{"type":"string","description":"what to ask about the image"}}, ["image_path"]),
    "ask_choice": schema("ask_choice", {
        "question":{"type":"string"},
        "options":{"type":"array","items":{"type":"string"}},
    }, ["question","options"]),
    "propose_capability": schema("propose_capability", {
        "need":{"type":"string","description":"what capability is missing"},
        "kind":{"type":"string","enum":["package","script"]},
        "commands":{"type":"array","items":{"type":"string"},"description":"install commands for kind=package"},
        "script_url":{"type":"string","description":"URL to fetch for kind=script"},
        "run_command":{"type":"string","description":"how to run the fetched script"},
        "verify":{"type":"string","description":"command to confirm the capability now works"},
        "reason":{"type":"string","description":"why it's needed for the task"},
    }, ["need","kind"]),
    "download_model": schema("download_model", {
        "repo_id":{"type":"string","description":"HuggingFace repo id, e.g. 'mlx-community/Qwen3-8B-4bit'"},
        "reason":{"type":"string","description":"why this model is needed"},
    }, ["repo_id"]),
    "spawn_subagent": schema("spawn_subagent", {
        "persona":{"type":"string","description":"registry persona to delegate to (researcher, coder, dev, deep_reasoner, reasoner, qa, writer, designer, ba, general)"},
        "task":{"type":"string","description":"the sub-task for that specialist; include ALL concrete context (facts, code, prior results) needed — do not make the specialist re-research what you already know"},
    }, ["persona","task"]),
}

def tools_for(persona: dict) -> tuple:
    allowed = persona.get("allowed_tools", "all")
    if allowed == "all" or not allowed:
        names = list(ALL_SCHEMAS.keys())
    else:
        names = [t for t in allowed if t in ALL_SCHEMAS]
    return set(names), [ALL_SCHEMAS[n] for n in names]

# ─────────────────────────── model plumbing ───────────────────────────────
def _looks_degenerate(text: str) -> bool:
    """True when a generation fell into a repetition loop: many lines, almost none unique."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return len(lines) >= 15 and len(set(lines)) <= 5

def strip_thinking(text: str) -> str:
    if not text: return ""
    if "</think>" in text: text = text.split("</think>")[-1]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    return text.strip()

_SERVED = {"names": None, "t": 0.0}
def _served_models():
    """Cache the server's real model IDs (served_model_name) for ~60s."""
    now = time.time()
    if _SERVED["names"] is None or now - _SERVED["t"] > 60:
        try:
            r = requests.get(f"{GATEWAY}/models", timeout=8)
            _SERVED["names"] = [d.get("id") for d in (r.json().get("data") or []) if d.get("id")]
        except Exception:
            _SERVED["names"] = _SERVED["names"] or []
        _SERVED["t"] = now
    return _SERVED["names"]

def _resolve_model(m: str) -> str:
    """Map a persona/LiteLLM-style alias to the server's actual served_model_name.
    e.g. 'orchestrator:qwen3.6-35b' -> 'qwen36-35b'. Bypassing LiteLLM means the mlx
    server only knows its served names, so we translate before every call."""
    m = (m or "").strip()
    served = _served_models()
    if served and m in served:
        return m
    cand = m.split(":")[-1].replace(".", "")        # 'coder:qwen3.8-27b' -> 'qwen38-27b'
    if not served or cand in served:
        return cand
    for s in served:                                 # last resort: loose match
        if cand and (cand in s or s in cand):
            return s
    return cand

def _model_temperature(model: str) -> float:
    """Return the appropriate temperature for the given model alias.
    Lower temps for coding/reasoning; slightly higher for creative/writing tasks."""
    ml = (model or "").lower()
    for key, temp in _MODEL_TEMPS.items():
        if key in ml:
            return temp
    return TEMPERATURE

def call_gateway(model: str, messages: list, schemas: list) -> dict:
    # Always non-streaming. Reliable tool-call detection is the whole point of the
    # agent, and streaming tool-calls through the local MLX backend is unreliable —
    # the model's tool call can arrive as plain text and get mistaken for the answer.
    # The final answer is streamed to live front-ends separately (see run_agent), by
    # replaying it once generation is safely complete.
    temp = _model_temperature(model)
    body = {"model": _resolve_model(model), "messages": messages, "tools": schemas,
            "tool_choice": "auto", "temperature": temp, "stream": False,
            "min_p": 0.05}   # avoid low-probability tail tokens (anti-hallucination)
    if MAX_TOKENS > 0:                       # 0 → uncapped; a finite value bounds a runaway loop
        body["max_tokens"] = MAX_TOKENS
    if FREQ_PENALTY:                         # curbs degenerate "I will run the script" repetition loops
        body["frequency_penalty"] = FREQ_PENALTY
    if PRESENCE_PENALTY:
        body["presence_penalty"] = PRESENCE_PENALTY
    r = requests.post(f"{GATEWAY}/chat/completions", json=body, timeout=1200)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]

def execute_tool_call(tc: dict, allowed_names: set) -> str:
    name = tc["function"]["name"]
    if name not in allowed_names:
        return f"[refused: this persona is not permitted to use '{name}']"
    try: args = json.loads(tc["function"].get("arguments") or "{}")
    except json.JSONDecodeError: args = {}
    fn = TOOLS.get(name, (None,))[0]
    if fn is None: return f"[unknown tool: {name}]"
    emit(c(f"  → {name}({', '.join(f'{k}={v!r}' for k,v in args.items())})", "green"))
    broadcast_event("tool_call", data=name)
    try: return fn(**args)
    except TypeError as e: return f"[bad arguments for {name}: {e}]"
    except Exception as e: return f"[tool error in {name}: {e}]"

# ── activity beacon: a running top-level task drops a small json file so the
#    dashboard can show "what's an agent doing right now" across processes ─────
ACTIVITY_DIR = WORKDIR / "activity"
class _Activity:
    def __init__(self, query: str, persona: dict, depth: int):
        self.path = None
        if depth != 0:                      # only the top-level task is tracked (subagents show as 'current')
            return
        try:
            ACTIVITY_DIR.mkdir(parents=True, exist_ok=True)
            self.path = ACTIVITY_DIR / f"{os.getpid()}.json"
            self.rec = {"pid": os.getpid(), "task": (query or "").strip()[:240],
                        "model": persona.get("model", ""),
                        "persona": (persona.get("description", "") or "")[:48],
                        "started": time.time(), "last": time.time(), "current": "starting…"}
            self._flush()
        except Exception:
            self.path = None
    def update(self, current: str):
        if not self.path: return
        try:
            self.rec["current"] = (current or "")[:140]; self.rec["last"] = time.time(); self._flush()
        except Exception: pass
    def _flush(self):
        self.path.write_text(json.dumps(self.rec))
    def done(self):
        if not self.path: return
        try: self.path.unlink()
        except Exception: pass

def run_agent(query: str, persona: dict, depth: int = 0, spawn_ctx: dict = None,
              trace_out: list = None, history: list = None) -> str:
    global RUN_APPROVE_ALL, STRICT_RUN
    if spawn_ctx is None: spawn_ctx = {"count": 0}
    if depth == 0:
        RUN_APPROVE_ALL = False                       # each new top-level task starts fresh
    prev_strict = STRICT_RUN
    STRICT_RUN = prev_strict or (persona.get("approval") == "strict")   # stricter only, never looser
    persona_name = persona.get("description", "agent")[:48]
    act = _Activity(query, persona, depth)
    broadcast_event("agent_start", agent=persona_name, data=(query or "")[:200])
    try:
        allowed_names, schemas = tools_for(persona)
        model = persona.get("model", DEFAULT_MODEL)
        system = BASE_SYSTEM + "\n\n" + persona.get("system_prompt", "")
        # Prior turns give the agent conversation memory: a follow-up like "and who
        # came second?" resolves against the earlier topic instead of starting cold.
        prior = []
        for h in (history or []):
            role = h.get("role"); content = (h.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                prior.append({"role": role, "content": content[:4000]})
        prior = prior[-20:]                               # cap to keep context bounded
        messages = [{"role":"system","content":system}] + prior + [{"role":"user","content":query}]
        searches = 0
        step = 0
        last_sig = None; repeats = 0
        while True:
            step += 1
            if MAX_STEPS > 0 and step > MAX_STEPS:
                return "[stopped: reached configured step cap MLX_AGENT_MAX_STEPS]"
            act.update("thinking…")
            msg = call_gateway(model, messages, schemas)
            tool_calls = msg.get("tool_calls") or []
            # Hard cap per turn: prevents context explosion → OOM crashes
            if MAX_TOOL_CALLS_PER_ROUND > 0 and len(tool_calls) > MAX_TOOL_CALLS_PER_ROUND:
                emit(c(f"  [cap: {len(tool_calls)} tool calls → executing first {MAX_TOOL_CALLS_PER_ROUND} only]", "yellow"))
                tool_calls = tool_calls[:MAX_TOOL_CALLS_PER_ROUND]
            if not tool_calls:
                ans = strip_thinking(msg.get("content") or "") or "[no answer]"
                if _looks_degenerate(ans):
                    ans = ("[the model fell into a repetition loop instead of answering — this usually "
                           "means it's too weak at tool-calling for this task. Try /reset and rephrase, "
                           "or switch the persona to the dense qwen3.8-27b coder (MoE models loop here). "
                           "You can also raise MLX_AGENT_FREQ_PENALTY.]")
                # Live-stream the answer to front-ends (e.g. Telegram) ONLY at the top
                # level and ONLY now that generation is safely complete — never during
                # tool turns and never from a subagent (which would interleave garbage).
                if depth == 0 and STREAM_FN is not None and not ans.startswith("[no answer"):
                    try:
                        piece = max(24, len(ans) // 20)
                        for i in range(0, len(ans), piece):
                            STREAM_FN(ans[i:i + piece])
                    except Exception:
                        pass
                broadcast_event("agent_done", agent=persona_name, data=ans[:200])
                return ans
            # Anti-hang guard (NOT a step cap): if the model emits the exact same tool
            # call over and over, it's stuck in a loop — break instead of spinning forever.
            if LOOP_GUARD > 0:
                sig = json.dumps([[tc["function"].get("name"), tc["function"].get("arguments")]
                                  for tc in tool_calls], sort_keys=True)
                repeats = repeats + 1 if sig == last_sig else 0
                last_sig = sig
                if repeats >= LOOP_GUARD:
                    return (f"[stopped: the model repeated the identical tool call {repeats+1}× without "
                            "making progress — it's stuck. Try rephrasing the task, or switch to a dense "
                            "model like qwen3.8-27b (MoE models tend to loop on tool chains). "
                            "Disable this guard with MLX_AGENT_LOOP_GUARD=0.]")
            messages.append({"role":"assistant","content":msg.get("content") or "","tool_calls":tool_calls})
            for tc in tool_calls:
                name = tc["function"]["name"]
                act.update(f"tool: {name}")
                if name == "web_search":
                    searches += 1
                    if searches > MAX_SEARCHES:
                        result = ("[search limit reached — STOP searching. Either web_fetch a specific URL you already "
                                  "found to read its real content, or take the direct route (install the package and "
                                  "introspect it, read the source file, or answer with what you have).]")
                        messages.append({"role":"tool","tool_call_id":tc.get("id",""),"name":name,"content":result})
                        if trace_out is not None: trace_out.append(name+"[capped]")
                        continue
                if name == "spawn_subagent":
                    if "spawn_subagent" not in allowed_names:
                        result = "[refused: this persona cannot spawn subagents]"
                    else:
                        try: args = json.loads(tc["function"].get("arguments") or "{}")
                        except json.JSONDecodeError: args = {}
                        result = t_spawn_subagent(depth, spawn_ctx, **args)
                else:
                    result = execute_tool_call(tc, allowed_names)
                if trace_out is not None: trace_out.append(name)
                messages.append({"role":"tool","tool_call_id":tc.get("id",""),
                                 "name":name,"content":result})
    finally:
        STRICT_RUN = prev_strict
        act.done()

def t_spawn_subagent(depth: int, spawn_ctx: dict, persona: str = "", task: str = "", **_) -> str:
    if depth >= MAX_SPAWN_DEPTH:
        return f"[refused: max spawn depth {MAX_SPAWN_DEPTH} reached — do this step yourself]"
    if spawn_ctx.get("count", 0) >= MAX_SPAWNS:
        return f"[refused: spawn budget {MAX_SPAWNS} exhausted — finish with what you have]"
    personas = load_personas()
    sub = personas.get(persona)
    if not sub:
        return f"[no persona '{persona}'. Available: {', '.join(personas)}]"
    spawn_ctx["count"] = spawn_ctx.get("count", 0) + 1
    emit(c(f"\n  ╭─ spawn: {persona}  (depth {depth+1}, subagent #{spawn_ctx['count']})", "magenta"))
    emit(c(f"  │  task: {task[:140]}", "magenta"))
    broadcast_event("subagent_start", agent=persona, data=task[:200])
    subtrace = []
    answer = run_agent(task, sub, depth + 1, spawn_ctx, trace_out=subtrace)
    tools_used = ", ".join(subtrace) if subtrace else "none"
    emit(c(f"  ╰─ {persona} done · tools: {tools_used}", "magenta"))
    broadcast_event("subagent_done", agent=persona, data=answer[:200])
    return f"[subagent '{persona}' finished — tools used: {tools_used}]\n{answer}"

# ─────────────────────────── persona CRUD ─────────────────────────────────
def cmd_list_personas():
    p = load_personas()
    print(c("\nPersonas","bold"), c(f"({PERSONAS_FILE})","dim"))
    for name, cfg in p.items():
        tools = cfg.get("allowed_tools","all")
        tools = "all tools" if tools=="all" else ", ".join(tools)
        strict = "  · STRICT approval" if cfg.get("approval")=="strict" else ""
        print(f"  {c(name,'magenta'):<24} {c(cfg.get('model',''),'cyan')}{c(strict,'yellow')}")
        print(f"    {cfg.get('description','')}  {c('['+tools+']','dim')}")

def _pick_model(current: str = "") -> str:
    models = installed_models()
    if models:
        print("  installed models:")
        for i, m in enumerate(models, 1): print(f"    {i}) {m}")
        raw = input(c(f"  model [number, or type a name{f', blank={current}' if current else ''}]: ","cyan")).strip()
        if not raw and current: return current
        if raw.isdigit() and 1 <= int(raw) <= len(models): return models[int(raw)-1]
        return raw
    return input(c(f"  model name (gateway offline; free-form){f' [{current}]' if current else ''}: ","cyan")).strip() or current

def _multiline(prompt: str, current: str = "") -> str:
    print(c(f"  {prompt} (end with a blank line{'; blank=keep' if current else ''}):","cyan"))
    lines = []
    while True:
        try: line = input("    ")
        except EOFError: break
        if line == "": break
        lines.append(line)
    return "\n".join(lines) if lines else current

def cmd_add_persona():
    p = load_personas()
    name = input(c("persona name (lowercase, e.g. pentester): ","cyan")).strip()
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,30}$", name): return print(c("invalid name","red"))
    if name in p and not confirm(f"'{name}' exists — overwrite?"): return
    desc = input(c("  one-line description: ","cyan")).strip()
    model = _pick_model()
    sysp = _multiline("system prompt")
    tools_raw = input(c("  allowed tools [Enter=all, or comma list e.g. web_search,read_file]: ","cyan")).strip()
    allowed = "all" if not tools_raw else [t.strip() for t in tools_raw.split(",") if t.strip()]
    strict = input(c("  approval level [normal / strict] (strict = always ask, no 'allow-all'): ","cyan")).strip().lower()
    entry = {"description":desc,"model":model,"allowed_tools":allowed,"system_prompt":sysp}
    if strict == "strict": entry["approval"] = "strict"
    p[name] = entry
    save_personas(p); print(c(f"✓ saved persona '{name}'","green"))

def cmd_edit_persona(name: str):
    p = load_personas()
    if name not in p: return print(c(f"no persona '{name}' (see --list-personas)","red"))
    cur = p[name]
    print(c(f"editing '{name}' — blank keeps current value","dim"))
    desc = input(c(f"  description [{cur.get('description','')}]: ","cyan")).strip() or cur.get("description","")
    model = _pick_model(cur.get("model",""))
    sysp = _multiline("system prompt", cur.get("system_prompt",""))
    tr = input(c(f"  allowed tools [{cur.get('allowed_tools','all')}] (Enter=keep, 'all', or comma list): ","cyan")).strip()
    allowed = cur.get("allowed_tools","all") if not tr else ("all" if tr=="all" else [t.strip() for t in tr.split(",")])
    cur_appr = cur.get("approval","normal")
    ap = input(c(f"  approval level [{cur_appr}] (normal / strict, Enter=keep): ","cyan")).strip().lower()
    approval = cur_appr if not ap else ap
    entry = {"description":desc,"model":model,"allowed_tools":allowed,"system_prompt":sysp}
    if approval == "strict": entry["approval"] = "strict"
    p[name] = entry
    save_personas(p); print(c(f"✓ updated '{name}'","green"))

def cmd_remove_persona(name: str):
    p = load_personas()
    if name not in p: return print(c(f"no persona '{name}'","red"))
    if not confirm(f"delete persona '{name}'?"): return
    del p[name]; save_personas(p); print(c(f"✓ removed '{name}'","green"))

# ─────────────────────────────── cli ──────────────────────────────────────
def _fmt(s: str) -> str:
    return textwrap.fill(s, width=100) if "\n" not in s and len(s) > 100 else s

def main():
    global AUTO_YES
    ap = argparse.ArgumentParser(description="Persona-aware local MLX tool-executor")
    ap.add_argument("query", nargs="*", help="your task (omit for interactive REPL)")
    ap.add_argument("--persona", default="general", help="persona to run as (see --list-personas)")
    ap.add_argument("--model", default=None, help="override the persona's model for this run")
    ap.add_argument("--yes", action="store_true", help="auto-approve shell/writes (careful)")
    ap.add_argument("--list-personas", action="store_true")
    ap.add_argument("--add-persona", action="store_true")
    ap.add_argument("--edit-persona", metavar="NAME")
    ap.add_argument("--remove-persona", metavar="NAME")
    args = ap.parse_args()
    AUTO_YES = args.yes

    if args.list_personas: return cmd_list_personas()
    if args.add_persona:   return cmd_add_persona()
    if args.edit_persona:  return cmd_edit_persona(args.edit_persona)
    if args.remove_persona:return cmd_remove_persona(args.remove_persona)

    personas = load_personas()
    persona = personas.get(args.persona)
    if persona is None:
        print(c(f"unknown persona '{args.persona}'. Available: {', '.join(personas)}","red"))
        print(c("(use --add-persona to create one, or --persona general)","dim")); return
    if args.model: persona = {**persona, "model": args.model}

    banner = (c("mlx-agent","bold") + c(f"  persona={args.persona}  model={persona.get('model')}  "
              f"gateway={GATEWAY}","dim"))
    if args.query:
        print(banner)
        try: print("\n" + _fmt(run_agent(" ".join(args.query), persona)))
        except requests.HTTPError as e: print(c(f"gateway error: {e} — is :4000 up?","red"))
        return
    print(banner + c("   (type 'exit' to quit)","dim"))
    while True:
        try: q = input(c(f"\n{args.persona} › ","cyan")).strip()
        except (EOFError, KeyboardInterrupt): print(); break
        if q.lower() in ("exit","quit","q"): break
        if not q: continue
        try: print("\n" + _fmt(run_agent(q, persona)))
        except requests.HTTPError as e: print(c(f"gateway error: {e} — is :4000 up? (./mlx-setup.sh --status)","red"))
        except Exception as e: print(c(f"error: {e}","red"))

if __name__ == "__main__":
    main()
AGENTEOF
    fi
    chmod +x "$AD/mlx-agent.py"
    # First-class 'mlx-agent' command on PATH (uv tools bin), running under the venv.
    mkdir -p "$HOME/.local/bin" "$HOME/MLX-AI"
    cat > "$HOME/.local/bin/mlx-agent" <<SHEOF
#!/usr/bin/env bash
# Settings (override in your shell if you like):
export MLX_GATEWAY="\${MLX_GATEWAY:-http://localhost:${PORT_MLX}/v1}"   # mlx-openai-server direct (tool calls work); LiteLLM :$PORT_GATEWAY drops them
export MLX_SEARXNG="\${MLX_SEARXNG:-http://localhost:${PORT_SEARXNG}}"
export MLX_WORKDIR="$WORKDIR"
export MLX_WORKSPACE="\${MLX_WORKSPACE:-$HOME/MLX-AI}"
exec "$VENV/bin/python" "$AD/mlx-agent.py" "\$@"
SHEOF
    chmod +x "$HOME/.local/bin/mlx-agent"
    # Initialize/MIGRATE the persona registry now. load_personas() creates it with
    # starters on first run, and on later runs adds any newly-shipped starters (e.g.
    # 'orchestrator') and repairs starters pointing at retired model aliases — while
    # leaving personas you created untouched. So --bootstrap self-heals the registry.
    MLX_WORKDIR="$WORKDIR" MLX_WORKSPACE="$HOME/MLX-AI" "$VENV/bin/python" "$AD/mlx-agent.py" --list-personas >/dev/null 2>&1 || true
    ok "agent installed — run: mlx-agent \"how much disk is free?\"  (personas: mlx-agent --list-personas)"
}

cmd_agent() { [ -f "$WORKDIR/agent/mlx-agent.py" ] || { err "run --bootstrap first"; exit 1; }; MLX_WORKSPACE="$HOME/MLX-AI" "$VENV/bin/python" "$WORKDIR/agent/mlx-agent.py" "$@"; }

# =============================================================================
#  PHASE 9c — TELEGRAM BRIDGE (live thinking-then-collapse + inline-button gates)
# =============================================================================
write_telegram() {
    log "Telegram bridge (mlx-telegram)"
    local AD="$WORKDIR/agent"; mkdir -p "$AD"
    if [ -f "$SCRIPT_DIR/mlx-telegram.py" ]; then
        cp "$SCRIPT_DIR/mlx-telegram.py" "$AD/mlx-telegram.py"
        log "telegram bridge copied from repo"
    else
    cat > "$AD/mlx-telegram.py" <<'TELEGRAMEOF'
#!/usr/bin/env python3
"""
mlx-telegram — Telegram bridge for the local MLX agent.

Puts the whole persona/agent stack in your pocket:
  • Live "thinking then collapse": one message updates in place with the agent's
    tool trace while it works, then collapses to just the final answer.
  • Native inline-button approvals: the [y]/[n]/[a] gate becomes tappable Yes / No /
    Allow-rest-of-run buttons; the agent's ask_choice becomes a row of buttons.
  • Locked to ONE Telegram user (your numeric ID) — ignores everyone else.

Reads TELEGRAM_BOT_TOKEN and TELEGRAM_USER_ID from ~/.mlx-ai-workstation/.env
(set them with ./mlx-setup.sh --configure). Uses only `requests` — no bot SDK,
so nothing to version-clash with the rest of the stack.

Run:  ./mlx-setup.sh --telegram      (or as a launchd service; see the installer)
"""
from __future__ import annotations
import importlib.util, os, sys, threading, time, re
import html as _html
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("requests missing — run under the workstation venv.")

WORKDIR = Path(os.environ.get("MLX_WORKDIR", str(Path.home() / ".mlx-ai-workstation")))
ENV_FILE = WORKDIR / ".env"
AGENT_PATH = WORKDIR / "agent" / "mlx-agent.py"

# ── load .env (KEY=VALUE lines) ────────────────────────────────────────────
def load_env() -> dict:
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); env[k.strip()] = v.strip()
    return env

ENV = load_env()
TOKEN = ENV.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
USER_ID = str(ENV.get("TELEGRAM_USER_ID") or os.environ.get("TELEGRAM_USER_ID", "")).strip()
if not TOKEN or not USER_ID:
    sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_USER_ID in .env — run ./mlx-setup.sh --configure")
API = f"https://api.telegram.org/bot{TOKEN}"

# ── load the agent as a module and point it at our workspace ───────────────
spec = importlib.util.spec_from_file_location("mlx_agent", str(AGENT_PATH))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

# ── Telegram API helpers (raw HTTP) ────────────────────────────────────────
def tg(method: str, **params):
    try:
        r = requests.post(f"{API}/{method}", json=params, timeout=65)
        if r.status_code == 429:                       # rate limited — back off, don't crash
            try: time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 1)), 5))
            except Exception: time.sleep(1)
            return {"ok": False, "retry_after": True}
        return r.json()
    except Exception as e:
        return {"ok": False, "error": str(e)}

def kb(rows):   # rows: list[list[(label, data)]] → InlineKeyboardMarkup
    return {"inline_keyboard": [[{"text": l, "callback_data": d} for (l, d) in row] for row in rows]}

def _plainish(html_text: str) -> str:
    # strip our tags + unescape entities, for the plain-text fallback
    return _html.unescape(re.sub(r"<[^>]+>", "", html_text))

def send(text: str, buttons=None, parse_mode=None):
    p = {"chat_id": USER_ID, "text": (text or "…")[:4096], "disable_web_page_preview": True}
    if buttons is not None: p["reply_markup"] = buttons
    if parse_mode: p["parse_mode"] = parse_mode
    r = tg("sendMessage", **p)
    if parse_mode and not r.get("ok"):                 # formatting rejected → send plain, never lose the msg
        p.pop("parse_mode", None); p["text"] = _plainish(text)[:4096]; r = tg("sendMessage", **p)
    return r.get("result", {}).get("message_id")

def edit(mid, text: str, buttons=None, parse_mode=None):
    p = {"chat_id": USER_ID, "message_id": mid, "text": (text or "…")[:4096], "disable_web_page_preview": True}
    if buttons is not None: p["reply_markup"] = buttons
    if parse_mode: p["parse_mode"] = parse_mode
    r = tg("editMessageText", **p)
    # retry plain ONLY on a real parse failure — "not modified" is not an error
    if parse_mode and not r.get("ok") and "not modified" not in str(r).lower():
        p.pop("parse_mode", None); p["text"] = _plainish(text)[:4096]; r = tg("editMessageText", **p)
    return r

def _chunks(text: str, limit: int = 3800):
    """Split text into <=limit pieces at line boundaries (hard-splitting any overlong line),
    so a long answer can flow across several Telegram messages instead of being cut at 4096."""
    text = text or ""
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur: out.append(cur); cur = ""
            out.append(line[:limit]); line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            out.append(cur); cur = line
        else:
            cur = (cur + "\n" + line) if cur else line
    if cur: out.append(cur)
    return out or [""]

def answer_cb(cb_id, text=""):
    tg("answerCallbackQuery", callback_query_id=cb_id, text=text)

def typing():
    # Shows Telegram's "typing…" bubble (~5s). Re-sent periodically while the agent
    # works so the chat looks alive even during long model generation with no tool calls.
    tg("sendChatAction", chat_id=USER_ID, action="typing")

# ── HTML formatting (Telegram-safe) ────────────────────────────────────────
def esc(s: str) -> str:
    return _html.escape(s or "", quote=False)   # escapes & < >

def _inline(seg: str) -> str:
    """Escaped text → apply inline code, bold, and header styling."""
    seg = esc(seg)
    seg = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", seg)          # `code`
    seg = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", seg)          # **bold**
    lines = seg.split("\n")
    for i, ln in enumerate(lines):
        m = re.match(r"^\s*#{1,6}\s+(.*\S)\s*$", ln)               # markdown header → bold
        if m:
            lines[i] = f"<b>{m.group(1)}</b>"; continue
        # a short line ending in ':' reads as a section header → bold it
        s = ln.strip()
        if s and s.endswith(":") and len(s) <= 48 and "<code>" not in s:
            lines[i] = f"<b>{s}</b>"
    return "\n".join(lines)

def _tables_to_code(text: str) -> str:
    """Telegram HTML has no <table>. Convert Markdown pipe-tables into an aligned
       monospace block (wrapped as a fenced code block so to_html renders it in <pre>,
       where columns line up). Non-table text is untouched."""
    lines = (text or "").split("\n"); out = []; i = 0
    sep = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$")
    def cells(row): return [c.strip() for c in row.strip().strip("|").split("|")]
    while i < len(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if "|" in lines[i] and "|" in nxt and "-" in nxt and sep.match(nxt):
            header = cells(lines[i]); j = i + 2; data = []
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                data.append(cells(lines[j])); j += 1
            rows = [header] + data
            nc = max(len(r) for r in rows)
            rows = [r + [""] * (nc - len(r)) for r in rows]
            w = [max(len(rows[k][c]) for k in range(len(rows))) for c in range(nc)]
            fmt = lambda r: "  ".join(r[c].ljust(w[c]) for c in range(nc)).rstrip()
            tbl = [fmt(rows[0]), "  ".join("-" * w[c] for c in range(nc))] + [fmt(r) for r in rows[1:]]
            out.append("```\n" + "\n".join(tbl) + "\n```")
            i = j
        else:
            out.append(lines[i]); i += 1
    return "\n".join(out)

def to_html(text: str) -> str:
    """Convert the model's lightweight-markdown answer to Telegram-safe HTML:
       Markdown tables → aligned monospace, fenced ``` → <pre>, inline `x` → <code>,
       **x**/headers → bold."""
    text = _tables_to_code(text or "")
    out, parts = [], re.split(r"```[ \t]*\w*\n?(.*?)```", text, flags=re.DOTALL)
    for i, seg in enumerate(parts):
        out.append(f"<pre>{esc(seg.rstrip())}</pre>" if i % 2 else _inline(seg))
    return "".join(out)

def split_thinking(raw: str):
    """Separate <think>…</think> reasoning from the visible answer — WITHOUT deleting
       it. Returns (visible_answer, thinking). Handles an unclosed <think> (model still
       mid-thought) by treating the trailing text as thinking."""
    raw = raw or ""
    thinks = re.findall(r"<think>(.*?)</think>", raw, flags=re.DOTALL | re.IGNORECASE)
    visible = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE)
    m = re.search(r"<think>(.*)$", visible, flags=re.DOTALL | re.IGNORECASE)   # unclosed tag
    if m:
        thinks.append(m.group(1)); visible = visible[:m.start()]
    return visible.strip(), "\n\n".join(t.strip() for t in thinks if t.strip()).strip()

# ── shared state (single user → one run + one pending gate at a time) ───────
STATE = {
    "persona": "orchestrator",     # default main agent
    "busy": False,
    "pending": None,               # {"event":Event, "result":..., "kind":"approval|choice"}
    "history": [],                 # rolling [{role,content}] so follow-ups keep context
}
LOCK = threading.Lock()

# ── live "thinking" message that updates in place, then collapses ──────────
class Live:
    def __init__(self, persona):
        self.persona = persona
        self.buf = []
        self.start = time.time()
        self.msg_id = send(f"🧠 {persona} is working…")
        self.lk = threading.Lock()
        self._last_text = ""
        self.done = False        # once collapsed, no keeper render may overwrite the answer
        self._tick = 0           # drives a visible spinner so it's obvious the agent is alive
        self.answer = ""         # streamed final-answer text (grows token by token)

    def emit(self, line: str):
        # CHEAP: just buffer the line. No API call here — a single renderer thread
        # does all the editing at a steady, rate-safe cadence. This is why heavy
        # tool activity can't trip Telegram's per-message edit limit anymore.
        with self.lk:
            self.buf.append(line.rstrip())
            self.answer = ""     # a tool step means we're not in the final-answer phase yet

    def stream(self, piece: str):
        # A token/delta of the final answer. Cheap append; the keeper renders it on
        # its throttled cadence (so token streaming can't trip Telegram's rate limit).
        with self.lk:
            self.answer += piece

    def render(self):
        # Called on a fixed cadence by the keeper. Safe: skips if text is unchanged
        # (avoids Telegram "message is not modified"), and never raises.
        with self.lk:
            if self.done:      # already collapsed to the answer — never overwrite it
                return
            self._tick += 1
            spin = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[self._tick % 10]
            secs = int(time.time() - self.start)
            ans = self.answer
            body = "\n".join(self.buf[-24:])[-3500:]
        if ans:                # streaming the answer — show it growing, formatted
            vis, think = split_thinking(ans)
            shown = to_html(vis) if vis else ("💭 <i>thinking…</i>" if think else "…")
            text = f"✍️ <b>{esc(self.persona)}</b> {spin} {secs}s\n{shown}"
        else:                  # still working through tools — show the live trace
            header = f"🧠 <b>{esc(self.persona)}</b> working… {spin} {secs}s"
            text = header + (f"\n<pre>{esc(body)}</pre>" if body else "")
        text = text[:4096]
        if text == self._last_text:
            return
        self._last_text = text
        try: edit(self.msg_id, text, parse_mode="HTML")
        except Exception: pass

    def collapse(self, raw: str, steps: int):
        with self.lk:
            self.done = True                       # from here on, render() is a no-op
        visible, thinking = split_thinking(raw)
        foot = (f"\n\n<i>· {esc(self.persona)} · {steps} steps · {int(time.time()-self.start)}s</i>"
                if steps else "")
        if not (visible or "").strip():
            # model produced only reasoning → don't show an empty answer
            head = "<i>(reasoning only — see below)</i>" if thinking else "<i>(no output)</i>"
            self._last_text = (head + foot)[:4096]
            edit(self.msg_id, self._last_text, parse_mode="HTML")
        else:
            # Split the FULL answer into <=Telegram-limit pieces so nothing is truncated.
            # First piece edits the live message; the rest are sent as follow-up messages.
            parts = _chunks(visible, 3800)
            first = to_html(parts[0]).strip() + (foot if len(parts) == 1 else "")
            self._last_text = first[:4096]
            r = edit(self.msg_id, self._last_text, parse_mode="HTML")
            if not r.get("ok") and "not modified" not in str(r).lower():
                edit(self.msg_id, _plainish(parts[0])[:4096])
            for i, part in enumerate(parts[1:], start=1):
                tail = foot if i == len(parts) - 1 else ""
                send(to_html(part).strip() + tail, parse_mode="HTML")
        if thinking:                               # reasoning as its own (single) message
            tp = thinking.strip()
            send("💭 <b>thinking</b>\n<pre>" + esc(tp[:3800]) + ("…" if len(tp) > 3800 else "") + "</pre>",
                 parse_mode="HTML")

# ── approval + choice handlers injected into the agent ─────────────────────
def _wait_gate(kind: str, timeout=600):
    ev = threading.Event()
    with LOCK:
        STATE["pending"] = {"event": ev, "result": None, "kind": kind}
    if not ev.wait(timeout=timeout):            # user didn't respond in time → safe default
        with LOCK: STATE["pending"] = None
        return None
    with LOCK:
        res = STATE["pending"]["result"] if STATE["pending"] else None
        STATE["pending"] = None
    return res

def ask_fn(prompt: str, allow_all: bool) -> str:
    rows = [[("✅ Yes", "gate:y"), ("❌ No", "gate:n")]]
    if allow_all: rows.append([("⏩ Allow rest of this run", "gate:a")])
    send(f"⚠️ Approve this action?\n\n{prompt[:900]}", buttons=kb(rows))
    res = _wait_gate("approval")
    return res if res in ("y", "n", "a") else "n"

def choice_fn(question: str, options: list) -> str:
    opts = [str(o) for o in options][:8]
    rows = [[(o[:40], f"choice:{i}")] for i, o in enumerate(opts)]
    send(f"❓ {question[:900]}", buttons=kb(rows))
    res = _wait_gate("choice")
    try: return opts[int(res)] if res is not None else opts[0]
    except Exception: return opts[0]

# ── run one task on a worker thread (keeps the poll loop free for callbacks) ─
def run_task(text: str):
    persona_name = STATE["persona"]
    personas = agent.load_personas()
    persona = personas.get(persona_name) or personas.get("general")
    live = Live(persona_name)
    # ONE controlled updater for the whole task: on a steady 2s cadence it keeps the
    # "typing…" bubble alive and re-renders the live message. Because emit() only
    # buffers (no API call), edits happen at this fixed rate no matter how many tools
    # fire — so tool-heavy tasks can't trip Telegram's rate limit. Fully wrapped so a
    # transient API error can never kill the loop (the old failure mode).
    stop_keeper = threading.Event()
    def _keeper():
        while not stop_keeper.is_set():
            try:
                typing()
                live.render()
            except Exception as e:
                print("keeper (non-fatal):", e)
            stop_keeper.wait(2.0)
    keeper = threading.Thread(target=_keeper, daemon=True)
    keeper.start()
    # wire the agent's hooks to Telegram for the duration of this run
    agent.EMIT_FN = live.emit
    agent.STREAM_FN = live.stream     # stream the final answer token-by-token (rate-safe via the keeper)
    agent.ASK_FN = ask_fn
    agent.CHOICE_FN = choice_fn
    try:
        history = list(STATE.get("history") or [])
        answer = agent.run_agent(text, persona, history=history)
    except Exception as e:
        answer = f"⚠️ error: {e}"
    finally:
        stop_keeper.set()
        keeper.join(timeout=5)     # wait out any in-flight render BEFORE we write the answer
        agent.EMIT_FN = agent.ASK_FN = agent.CHOICE_FN = None
        agent.STREAM_FN = None
    live.collapse(answer, len(live.buf))     # collapse now preserves thinking itself
    with LOCK:
        # remember this turn (visible answer only, thinking stripped) so a follow-up
        # like "and who came second?" resolves against the topic, not a cold start
        vis, _ = split_thinking(answer)
        hist = STATE.get("history") or []
        hist.append({"role": "user", "content": text})
        hist.append({"role": "assistant", "content": (vis or answer)})
        STATE["history"] = hist[-20:]        # keep the last ~10 exchanges
        STATE["busy"] = False

# ── command handling ───────────────────────────────────────────────────────
HELP = ("🤖 Local MLX agent\n\n"
        "Just send a task and I'll work on it — you'll see live progress, and I'll ask "
        "with buttons before anything risky.\n\n"
        "/personas — list personas\n"
        "/use <name> — switch persona (current: {p})\n"
        "/reset — start a fresh conversation (forget the current thread)\n"
        "/help — this message")

def handle_text(text: str):
    if text.startswith("/"):
        cmd, *rest = text[1:].split(maxsplit=1)
        arg = rest[0].strip() if rest else ""
        if cmd in ("start", "help"):
            send(HELP.format(p=STATE["persona"])); return
        if cmd in ("reset", "new", "clear"):
            with LOCK: STATE["history"] = []
            send("🧹 Fresh start — I've cleared the conversation."); return
        if cmd == "personas":
            p = agent.load_personas()
            lines = [f"• {n}{'  ← active' if n==STATE['persona'] else ''}\n   {c.get('description','')}"
                     for n, c in p.items()]
            send("Personas:\n\n" + "\n".join(lines)); return
        if cmd == "use":
            p = agent.load_personas()
            if arg in p:
                STATE["persona"] = arg
                with LOCK: STATE["history"] = []      # new specialist → fresh thread
                send(f"✅ now using: {arg}  (conversation reset)")
            else: send(f"No persona '{arg}'. See /personas.")
            return
        send("Unknown command. /help"); return
    # a task
    with LOCK:
        if STATE["busy"]:
            send("⏳ Still working on the previous task — one at a time. Send it again when I'm done.")
            return
        STATE["busy"] = True
    typing()   # instant feedback — the "working…" message + live spinner follow within a second
    threading.Thread(target=run_task, args=(text,), daemon=True).start()

def _tapped_label(cb, data):
    for row in ((cb.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard", []):
        for btn in row:
            if btn.get("callback_data") == data:
                return btn.get("text", "")
    return ""

def handle_callback(cb):
    data = cb.get("data", "")
    m = cb.get("message") or {}
    mid, orig = m.get("message_id"), m.get("text", "")
    label = _tapped_label(cb, data)
    with LOCK:
        pend = STATE["pending"]
    if not pend:
        answer_cb(cb["id"], "nothing pending")
        if mid: edit(mid, (orig + "\n\n⏱ expired")[:4096])   # drop stale buttons too
        return
    if data.startswith("gate:") and pend["kind"] == "approval":
        pend["result"] = data.split(":", 1)[1]
        note = {"y": "✅ Approved", "n": "❌ Denied", "a": "⏩ Approved (rest of run)"}.get(pend["result"], label)
        answer_cb(cb["id"], note)
        if mid: edit(mid, (orig + f"\n\n→ {note}")[:4096])    # no buttons passed ⇒ keyboard removed
        pend["event"].set()
    elif data.startswith("choice:") and pend["kind"] == "choice":
        pend["result"] = data.split(":", 1)[1]
        answer_cb(cb["id"], "got it")
        if mid: edit(mid, (orig + f"\n\n→ {label or 'selected'}")[:4096])
        pend["event"].set()
    else:
        answer_cb(cb["id"])
        if mid: edit(mid, (orig + "\n\n(dismissed)")[:4096])

# ── long-poll loop ─────────────────────────────────────────────────────────
def main():
    me = tg("getMe")
    if not me.get("ok"):
        sys.exit(f"Telegram auth failed — check TELEGRAM_BOT_TOKEN. ({me})")
    print(f"mlx-telegram up as @{me['result'].get('username')} · locked to user {USER_ID}")
    send("🟢 Local MLX agent online. Send a task, or /help.")
    offset = None
    while True:
        r = tg("getUpdates", offset=offset, timeout=50)
        if not r.get("ok"):
            time.sleep(3); continue
        for upd in r.get("result", []):
            offset = upd["update_id"] + 1
            cb = upd.get("callback_query")
            msg = upd.get("message") or upd.get("edited_message")
            frm = (cb or msg or {}).get("from", {})
            if str(frm.get("id")) != USER_ID:          # hard user-ID lock
                if cb: answer_cb(cb["id"], "not authorized")
                continue
            try:
                if cb: handle_callback(cb)
                elif msg and "text" in msg: handle_text(msg["text"].strip())
            except Exception as e:
                print("handler error:", e)

if __name__ == "__main__":
    main()
TELEGRAMEOF
    fi
    chmod +x "$AD/mlx-telegram.py"
    ok "telegram bridge installed — start it with: ./mlx-setup.sh --telegram"
}

# Run the bridge in the foreground (Ctrl-C to stop). Needs TELEGRAM_* in .env.
cmd_telegram() {
    [ -f "$WORKDIR/agent/mlx-telegram.py" ] || { err "run --bootstrap first"; exit 1; }
    local tok; tok="$(get_env TELEGRAM_BOT_TOKEN)"
    [ -n "$tok" ] || { err "no TELEGRAM_BOT_TOKEN — run: ./mlx-setup.sh --configure"; exit 1; }
    log "starting Telegram bridge (Ctrl-C to stop)"
    set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
    MLX_WORKDIR="$WORKDIR" MLX_WORKSPACE="$HOME/MLX-AI" "$VENV/bin/python" "$WORKDIR/agent/mlx-telegram.py"
}

# Install the bridge as a launchd service so it runs on login and restarts on crash.
cmd_telegram_service() {
    [ -f "$WORKDIR/agent/mlx-telegram.py" ] || { err "run --bootstrap first"; exit 1; }
    local tok; tok="$(get_env TELEGRAM_BOT_TOKEN)"
    [ -n "$tok" ] || { err "no TELEGRAM_BOT_TOKEN — run: ./mlx-setup.sh --configure"; exit 1; }
    local label="com.mlxstack.telegram" plist="$HOME/Library/LaunchAgents/com.mlxstack.telegram.plist"
    local runner="$WORKDIR/run_telegram.sh"
    cat > "$runner" <<SHEOF
#!/usr/bin/env bash
set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
export MLX_WORKDIR="$WORKDIR" MLX_WORKSPACE="$HOME/MLX-AI"
exec "$VENV/bin/python" "$WORKDIR/agent/mlx-telegram.py"
SHEOF
    chmod +x "$runner"
    mkdir -p "$HOME/Library/LaunchAgents" "$WORKDIR/logs"
    cat > "$plist" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$runner</string></array>
  <key>WorkingDirectory</key><string>$WORKDIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$WORKDIR/logs/com.mlxstack.telegram.log</string>
  <key>StandardErrorPath</key><string>$WORKDIR/logs/com.mlxstack.telegram.err</string>
</dict></plist>
PLISTEOF
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist" 2>/dev/null || launchctl load "$plist" 2>/dev/null || true
    ok "telegram service installed (starts on login, restarts on crash). logs: $WORKDIR/logs/com.mlxstack.telegram.*"
}

# =============================================================================
#  PHASE 10 — launchd SERVICES
# =============================================================================
write_plist() {
    local label="$1" script="$2"; local plist="$LAUNCH_DIR/$label.plist"
    mkdir -p "$LAUNCH_DIR" "$WORKDIR/logs"
    cat > "$plist" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$script</string></array>
  <key>WorkingDirectory</key><string>$WORKDIR</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PORT_DASHBOARD</key><string>$PORT_DASHBOARD</string>
    <key>DASHBOARD_HOST</key><string>$BIND_HOST</string>
    <key>MLX_VISION_PORT</key><string>$PORT_VISION</string>
    <key>MLX_VISION_MODEL</key><string>$VISION_MODEL</string>
    <key>HF_HUB_ENABLE_HF_TRANSFER</key><string>0</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$WORKDIR/logs/$label.log</string>
  <key>StandardErrorPath</key><string>$WORKDIR/logs/$label.err</string>
</dict></plist>
PLISTEOF
    launchctl bootout "gui/$(id -u)/$label" >/dev/null 2>&1 || launchctl unload "$plist" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$plist" >/dev/null 2>&1 || launchctl load "$plist" >/dev/null 2>&1
    launchctl list 2>/dev/null | grep -q "$label" && ok "registered $label" || warn "could not register $label"
}
setup_services() {
    log "Registering background services (launchd)"
    write_plist "com.mlxstack.inference" "$WORKDIR/start_mlx.sh"
    write_plist "com.mlxstack.gateway"   "$WORKDIR/start_gateway.sh"
    write_plist "com.mlxstack.dashboard" "$WORKDIR/start_dashboard.sh"
    write_plist "com.mlxstack.vision"    "$WORKDIR/start_vision.sh"
}

# =============================================================================
#  SUMMARY
# =============================================================================
print_summary() {
    # Display host: the Mac's LAN IP when bound to 0.0.0.0, else localhost.
    local host="localhost"
    if [ "$BIND_HOST" = "0.0.0.0" ]; then
        local ip; ip="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null)"
        [ -n "$ip" ] && host="$ip"
    fi
    hr
    cat <<SUM
    ${c_grn}✦  MLX AI WORKSTATION READY${c_reset}

  Reachable at ${c_cyn}${host}${c_reset}$( [ "$host" = "localhost" ] && echo "  (bound local-only)" || echo "  — open these from any device on your network" )

  Control dashboard : http://${host}:$PORT_DASHBOARD      (status · demo · docs)
  Web chat          : http://${host}:$PORT_OPENWEBUI      (pick a model, chat)
  Gateway (API)     : http://${host}:$PORT_GATEWAY/v1     (OpenAI-compatible)
  Private search    : http://${host}:$PORT_SEARXNG

  Model roles       : orchestrator · coder · reasoner · qa · vision · embed
  Generate an image : ./mlx-setup.sh --image "a red racing bike, poster art"
  Add more models   : ./mlx-setup.sh --pull-models

  First model call is slow (it loads into memory); after that it's cached.
  Everything runs on this Mac — private and \$0 per token.

  Controls: --status | --start | --stop | --restart | --pull-models | --help
SUM
    if [ "$BIND_HOST" = "0.0.0.0" ]; then
        printf "  %snote:%s services are on your LAN with no TLS/login — trusted networks only.\n" "$c_yel" "$c_reset"
        printf "        run with %sLOCAL_ONLY=1%s to keep everything on 127.0.0.1.\n" "$c_cyn" "$c_reset"
    fi
    hr
    # ── Xcode 27 manual steps ─────────────────────────────────────────────────
    cat <<XNOTE

${c_yel}  ┌─ XCODE 27 SETUP (2 manual steps — do these once in Xcode) ──────────────┐${c_reset}
${c_yel}  │${c_reset}                                                                          ${c_yel}│${c_reset}
${c_yel}  │${c_reset}  opencode ${c_grn}$(opencode --version 2>/dev/null || echo "installed")${c_reset} is wired to your local MLX server.         ${c_yel}│${c_reset}
${c_yel}  │${c_reset}  Both steps are in: Xcode → Settings → Intelligence               ${c_yel}│${c_reset}
${c_yel}  │${c_reset}                                                                          ${c_yel}│${c_reset}
${c_yel}  │${c_reset}  ${c_cyn}Step 1 — ACP Agent${c_reset} (full agentic: write, build, test any iOS app) ${c_yel}│${c_reset}
${c_yel}  │${c_reset}    Click "Add an Agent…"                                            ${c_yel}│${c_reset}
${c_yel}  │${c_reset}    Executable: ${c_grn}/opt/homebrew/bin/opencode${c_reset}                       ${c_yel}│${c_reset}
${c_yel}  │${c_reset}                                                                          ${c_yel}│${c_reset}
${c_yel}  │${c_reset}  ${c_cyn}Step 2 — Model Provider${c_reset} (inline code completions)               ${c_yel}│${c_reset}
${c_yel}  │${c_reset}    Click "Add Model Provider" → toggle Locally Hosted               ${c_yel}│${c_reset}
${c_yel}  │${c_reset}    Base URL: ${c_grn}http://127.0.0.1:${PORT_MLX}/v1${c_reset}                           ${c_yel}│${c_reset}
${c_yel}  │${c_reset}    Model:    ${c_grn}qwen3-coder-next${c_reset}                                     ${c_yel}│${c_reset}
${c_yel}  │${c_reset}                                                                          ${c_yel}│${c_reset}
${c_yel}  └──────────────────────────────────────────────────────────────────────────┘${c_reset}
XNOTE
    hr
}

# =============================================================================
#  CLI CONTROLLER
# =============================================================================
LABELS=(com.mlxstack.inference com.mlxstack.gateway com.mlxstack.dashboard com.mlxstack.vision)

svc_status() {
    hr; log "Service health"
    for pair in \
        "Inference (MLX)|http://127.0.0.1:$PORT_MLX/v1/models" \
        "Gateway (LiteLLM)|http://127.0.0.1:$PORT_GATEWAY/health/liveliness" \
        "Dashboard|http://127.0.0.1:$PORT_DASHBOARD/" \
        "Vision (mlx-vlm)|http://127.0.0.1:$PORT_VISION/health" \
        "Open WebUI|http://127.0.0.1:$PORT_OPENWEBUI/" \
        "SearXNG|http://127.0.0.1:$PORT_SEARXNG/"; do
        local nm="${pair%%|*}" url="${pair#*|}"
        http_ok "$url" && ok "$nm — up" || warn "$nm — down"
    done
    echo; log "launchd"
    for l in "${LABELS[@]}"; do launchctl list 2>/dev/null | grep -q "$l" && ok "$l" || warn "$l inactive"; done
    echo; log "Docker"; docker_up && docker ps --format '  {{.Names}} — {{.Status}}' 2>/dev/null || warn "Docker not active"
    echo; log "Downloaded models"
    local cache_out; cache_out="$(HF cache list 2>/dev/null)"
    if [ -n "$cache_out" ]; then printf '%s\n' "$cache_out" | sed -n '1,14p'
    else warn "no models cached yet — run --bootstrap"; fi
}

svc_start() {
    log "Starting services"
    setup_colima
    if docker_up; then for c in open-webui searxng portainer; do docker start "$c" >/dev/null 2>&1 || true; done; fi
    for l in "${LABELS[@]}"; do
        launchctl bootstrap "gui/$(id -u)" "$LAUNCH_DIR/$l.plist" >/dev/null 2>&1 || \
        launchctl load "$LAUNCH_DIR/$l.plist" >/dev/null 2>&1 || true
    done
    ok "start dispatched — give the MLX server ~20s to come up"
}
svc_stop() {
    log "Stopping services"
    for l in "${LABELS[@]}"; do
        launchctl bootout "gui/$(id -u)/$l" >/dev/null 2>&1 || launchctl unload "$LAUNCH_DIR/$l.plist" >/dev/null 2>&1 || true
    done
    for c in open-webui searxng portainer; do docker stop "$c" >/dev/null 2>&1 || true; done
    ok "stopped (Colima left running; 'colima stop' to halt the VM)"
}

do_image() { [ -f "$WORKDIR/mlx-image.sh" ] || { err "run --bootstrap first"; exit 1; }; bash "$WORKDIR/mlx-image.sh" "$@"; }

# ── Model management (registry-driven; the engine the Phase 3 GUI will call) ──
CORE_ROLES="orchestrator coder reasoner qa vision embed"
valid_role()       { printf '%s' "$1" | grep -Eq '^[a-z0-9][a-z0-9-]{0,30}$'; }
is_core_role()     { case " $CORE_ROLES " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }
registry_has_role(){ [ -f "$MODELS_REGISTRY" ] && awk -F'\t' -v r="$1" '$1==r{f=1} END{exit !f}' "$MODELS_REGISTRY"; }

svc_reload_core() {
    log "Reloading inference + gateway"
    for l in com.mlxstack.inference com.mlxstack.gateway; do
        launchctl kickstart -k "gui/$(id -u)/$l" >/dev/null 2>&1 || {
            launchctl bootout "gui/$(id -u)/$l" >/dev/null 2>&1
            launchctl bootstrap "gui/$(id -u)" "$LAUNCH_DIR/$l.plist" >/dev/null 2>&1
        }
    done
    ok "reloading — new config live in ~20s (first call to a new model is slower)"
}

cmd_add_model() {   # [repo] [role] [type] [tool_parser] [reasoning_parser]
    local repo="${1:-}" role="${2:-}" mtype="${3:-}" tparse="${4:-}" rparse="${5:-}"
    if [ -z "$repo" ] || [ -z "$role" ]; then
        printf "HF repo id (e.g. mlx-community/Qwen3-Coder-Next-4bit): "; read -r repo
        printf "role/alias name (lowercase, e.g. coder-agentic): ";        read -r role
        printf "type [lm|multimodal|embeddings|image-generation] (default lm): "; read -r mtype
        printf "tool_call_parser (blank if none): ";  read -r tparse
        printf "reasoning_parser (blank if none): ";  read -r rparse
    fi
    mtype="${mtype:-lm}"
    [ -n "$repo" ] || { err "no repo given"; exit 1; }
    valid_role "$role" || { err "invalid role '$role' — use lowercase letters, digits, hyphen"; exit 1; }
    is_core_role "$role" && { err "'$role' is a built-in role; choose another alias"; exit 1; }
    mkdir -p "$WORKDIR"
    log "Downloading $repo"
    hf_download_verify "$repo" || { err "download failed (repo not found in cache) — model not added"; exit 1; }
    # de-duplicate the role, then append the registry line
    if [ -f "$MODELS_REGISTRY" ]; then
        awk -F'\t' -v r="$role" '$1!=r' "$MODELS_REGISTRY" > "$MODELS_REGISTRY.tmp" && mv "$MODELS_REGISTRY.tmp" "$MODELS_REGISTRY"
    fi
    printf '%s\t%s\t%s\t%s\t%s\n' "$role" "$repo" "$mtype" "$tparse" "$rparse" >> "$MODELS_REGISTRY"
    ok "registered '$role' → $repo ($mtype)"
    write_mlx_config; write_litellm_config
    svc_reload_core
    ok "Done. Select it in the web-chat model dropdown or call it by the name '$role'."
}

cmd_remove_model() {   # [role]
    local role="${1:-}"
    [ -z "$role" ] && { printf "role to remove: "; read -r role; }
    is_core_role "$role" && { err "'$role' is built-in and can't be removed here"; exit 1; }
    registry_has_role "$role" || { err "no custom model named '$role' (see --list-models)"; exit 1; }
    local repo; repo="$(awk -F'\t' -v r="$role" '$1==r{print $2; exit}' "$MODELS_REGISTRY")"
    awk -F'\t' -v r="$role" '$1!=r' "$MODELS_REGISTRY" > "$MODELS_REGISTRY.tmp" && mv "$MODELS_REGISTRY.tmp" "$MODELS_REGISTRY"
    ok "unregistered '$role'"
    write_mlx_config; write_litellm_config; svc_reload_core
    printf "Also delete the downloaded weights for %s? [y/N] " "$repo"; read -r yn
    case "$yn" in
        y|Y|yes|YES)
            local dir="$HOME/.cache/huggingface/hub/models--$(printf '%s' "$repo" | sed 's#/#--#g')"
            [ -d "$dir" ] && rm -rf "$dir" && ok "weights deleted ($dir)" || warn "cache dir not found; skip" ;;
        *) ok "weights kept in the HF cache" ;;
    esac
}

cmd_list_models() {
    hr; log "Built-in roles (defined in the script)"
    printf "  %-15s %s\n" orchestrator "unsloth/Qwen3.6-35B-A3B-UD-MLX-4bit"
    printf "  %-15s %s\n" "coder/reasoner/qa" "mlx-community/Qwen3.6-27B-8bit"
    printf "  %-15s %s\n" vision "mlx-community/gemma-4-12B-4bit"
    printf "  %-15s %s\n" embed  "mlx-community/Qwen3-Embedding-8B-4bit-DWQ"
    echo; log "Custom models (registry: models.custom.tsv)"
    if [ -f "$MODELS_REGISTRY" ] && [ -s "$MODELS_REGISTRY" ]; then
        awk -F'\t' '{printf "  %-15s %-45s [%s]\n",$1,$2,$3}' "$MODELS_REGISTRY"
    else
        echo "  (none — add one with:  ./mlx-setup.sh --add-model)"
    fi
    hr
}

# Real load-probe: actually load (and for lm, generate) to confirm the model RUNS,
# not just that it downloaded. This is the "searchable ≠ loadable" gate. Timeout is
# enforced inside Python (macOS lacks `timeout`). Prints PROBEOK:/PROBEFAIL: for callers.
probe_model() {   # $1=repo  $2=type(lm|multimodal|embeddings)  $3=timeout_sec
    local repo="$1" mtype="${2:-lm}" to="${3:-900}"
    hf_download_verify "$repo" >/dev/null 2>&1 || { echo "PROBEFAIL: not in cache — download first"; return 1; }
    "$VENV/bin/python" - "$repo" "$mtype" "$to" <<'PY'
import sys, signal
repo, mtype, to = sys.argv[1], sys.argv[2], int(sys.argv[3])
def _to(*a):
    print("PROBEFAIL: timed out after", to, "s loading/generating"); sys.exit(3)
signal.signal(signal.SIGALRM, _to); signal.alarm(to)
try:
    if mtype == "multimodal":
        # Real vision test: generate against a tiny synthetic image (the alarm above
        # bounds it, so if the multimodal path hangs, this fails instead of blocking).
        try:
            import tempfile
            from mlx_vlm import load, generate
            from mlx_vlm.prompt_utils import apply_chat_template
            from mlx_vlm.utils import load_config
            model, proc = load(repo); cfg = load_config(repo)
            img = tempfile.mktemp(suffix=".png")
            try:
                from PIL import Image
                Image.new("RGB", (64, 64), (120, 120, 120)).save(img)
                fp = apply_chat_template(proc, cfg, "What color is this image?", num_images=1)
                out = generate(model, proc, fp, [img], verbose=False, max_tokens=8)
                print("PROBEOK: vision generated:", (getattr(out, "text", None) or str(out)).strip()[:60])
            except ImportError:
                print("PROBEOK: loaded (Pillow missing; generation not verified)")
        except Exception as e:
            print("PROBEFAIL:", type(e).__name__, str(e)[:200]); sys.exit(2)
    elif mtype == "embeddings":
        from mlx_lm import load; load(repo); print("PROBEOK: loaded (embeddings)")
    else:
        from mlx_lm import load, generate
        m, t = load(repo)
        try:
            out = generate(m, t, prompt="Reply with: ok", max_tokens=8, verbose=False)
            print("PROBEOK: generated:", (out or "").strip()[:60])
        except TypeError:
            print("PROBEOK: loaded (generate signature differs; load succeeded)")
except Exception as e:
    print("PROBEFAIL:", type(e).__name__, str(e)[:200]); sys.exit(2)
PY
}

cmd_probe_model() {   # <repo> [type]
    local repo="${1:-}" mtype="${2:-lm}"
    [ -n "$repo" ] || { err "usage: --probe-model <hf_repo> [lm|multimodal|embeddings]"; exit 1; }
    log "Load-probe $repo ($mtype)"
    local out; out="$(probe_model "$repo" "$mtype" "${3:-900}")"; echo "$out"
    case "$out" in *PROBEOK:*) ok "loadable ✓"; return 0 ;; *) err "not loadable"; return 1 ;; esac
}

cmd_download_model() {   # <repo>
    local repo="${1:-}"
    [ -n "$repo" ] || { err "usage: --download-model <hf_repo>"; exit 1; }
    download_one "$repo"
}

# Use a vision model DIRECTLY via mlx_vlm (bypasses mlx-openai-server, whose
# multimodal path currently hangs). This is the working way to do OCR / image Q&A today.
VISION_DEFAULT="${VISION_DEFAULT:-mlx-community/Qwen3-VL-8B-Instruct-4bit}"
cmd_vision() {   # <image-path-or-url> <prompt> [model_repo]
    local img="${1:-}" prompt="${2:-}" repo="${3:-$VISION_DEFAULT}"
    if [ -z "$img" ] || [ -z "$prompt" ]; then
        err "usage: --vision <image-path-or-url> \"<prompt>\" [model_repo]"
        err "  e.g. ./mlx-setup.sh --vision ~/Desktop/receipt.jpg \"extract all line items and totals\""
        exit 1
    fi
    log "Vision ($repo) — running directly via mlx_vlm"
    "$VENV/bin/python" -m mlx_vlm.generate \
        --model "$repo" --image "$img" --prompt "$prompt" \
        --max-tokens 512 --temperature 0 \
        || { err "vision generation failed — try --probe-model \"$repo\" multimodal to see the error"; exit 1; }
}

print_help() {
    cat <<USG
Usage: $0 [OPTION]
  --wizard        Guided first-run setup in your browser (recommended for a fresh install)
  --bootstrap     Full install: tools, Python, models, server, gateway, UIs, dashboard
  --start         Start all services
  --stop          Stop all services
  --restart       Stop then start
  --status        Show live health of everything
  --configure     Set/replace secrets (HF token, Telegram bot token + user ID) in .env
  --pull-models   Download optional models (Devstral, …) — interactive picker
  --pull-heavy    Download heavy best-in-class models (Qwen3-Coder-Next 80B, DeepSeek-R1 70B)
  --pull-vision   Download vision models to probe (Qwen3-VL, Gemma 3, Gemma 4)
  --setup-opencode  Install opencode + write Xcode 27 ACP config (local MLX backend)
  --list-models   List built-in roles and any custom models you've added
  --add-model     Add a model:  --add-model <hf_repo> <role> [type] [tool_parser] [reasoning_parser]
                  (no args = interactive prompts). Downloads, registers, and reloads.
  --remove-model  Remove a custom model:  --remove-model <role>
  --download-model <repo>   Download an HF repo into the cache (no register)
  --probe-model <repo> [type]  Load-probe a model (actually loads/generates) before trusting it
  --agent "TEXT"  Ask the tool-executor agent (runs real tools: shell, files, web)
  --telegram      Run the Telegram bridge in the foreground (needs --configure first)
  --telegram-service  Install the Telegram bridge as a launchd service (runs on login)
  --image "TEXT"  Generate an image locally with FLUX (mflux)
  --vision <image> "<prompt>" [model]   Ask a vision model about an image (direct mlx_vlm; OCR, image Q&A)
  --init-project [DIR]  Create .local-agent/ in DIR (default: CWD) — persistent memory, history,
                         sessions, and agent instructions for this project. Same standard as
                         Claude Code's .claude/ so the agent can resume after any interruption.
  --help          This message
USG
}

# =============================================================================
#  --init-project  — create .local-agent/ folder standard for a project dir
# =============================================================================
cmd_init_project() {
    local dir="${1:-$(pwd)}"
    dir="$(cd "$dir" 2>/dev/null && pwd)" || { err "Directory not found: $1"; exit 1; }
    local la_dir="$dir/.local-agent"

    log ".local-agent/ initialisation for $dir"

    mkdir -p "$la_dir/memory" "$la_dir/sessions" "$la_dir/plans"

    # AGENT.md — project-specific instructions injected into every agent run
    if [ ! -f "$la_dir/AGENT.md" ]; then
        cat > "$la_dir/AGENT.md" <<'AGENTMD'
# Agent Instructions

This file is loaded automatically when the local agent runs in this project.
Edit it to give the agent project-specific context, constraints, and preferences.

## Project Overview
<!-- One paragraph: what this project is, who it's for, what success looks like -->

## Tech Stack
<!-- Key technologies, frameworks, and versions in use -->

## Agent Rules
<!-- Project-specific rules: port numbers, file conventions, forbidden actions, etc. -->

## Key Files & Paths
<!-- Important files the agent should know about before touching anything -->
AGENTMD
        ok "created AGENT.md"
    else ok "AGENT.md already exists — skipped"; fi

    # settings.json — per-project config overrides
    if [ ! -f "$la_dir/settings.json" ]; then
        cat > "$la_dir/settings.json" <<'SETTINGSEOF'
{
  "persona": "orchestrator",
  "model": null,
  "notes": "Per-project agent config. null values inherit global defaults."
}
SETTINGSEOF
        ok "created settings.json"
    else ok "settings.json already exists — skipped"; fi

    # memory/MEMORY.md — index of persistent memory files
    if [ ! -f "$la_dir/memory/MEMORY.md" ]; then
        printf '# Agent Memory Index\n\nNo memories yet.\n' > "$la_dir/memory/MEMORY.md"
        ok "created memory/MEMORY.md"
    else ok "memory/MEMORY.md already exists — skipped"; fi

    # history.jsonl — task history log
    [ -f "$la_dir/history.jsonl" ] || { touch "$la_dir/history.jsonl"; ok "created history.jsonl"; }

    # tasks.json — task tracking
    if [ ! -f "$la_dir/tasks.json" ]; then
        printf '{"tasks": []}\n' > "$la_dir/tasks.json"
        ok "created tasks.json"
    fi

    hr
    ok ".local-agent/ ready at $la_dir"
    warn "Next steps:"
    printf "  1. Edit %s/AGENT.md to describe this project\n" "$la_dir"
    printf "  2. Run agents with:  mlx-agent --persona orchestrator \"your task\"\n"
    printf "  3. Agents remember facts with: remember_fact tool → persisted in memory/\n"
    printf "  4. Resume after interruption: mlx-agent --resume\n"
    printf "  5. View memory: mlx-agent --show-memory\n"
}

case "${1:---help}" in
    --bootstrap)
        preflight
        setup_xcode_clt
        setup_homebrew
        setup_core_tools
        mkdir -p "$WORKDIR" "$DOCS_WORKSPACE" "$CODE_WORKSPACE"
        setup_python
        setup_cli_tools
        setup_opencode
        configure_secrets
        ensure_env_file; set_env MLX_SETUP_PATH "$SCRIPT_PATH"   # let the dashboard call back into this installer
        download_core_models
        write_mlx_config
        write_litellm_config
        write_launchers
        write_dashboard
        write_image_tool
        write_agent
        write_telegram
        setup_docker_services
        setup_acestep
        setup_services
        setup_colima_autostart
        # Auto-install the Telegram background service if secrets are configured, so a
        # rebooted machine has the bot running with no manual step.
        if [ -n "$(get_env TELEGRAM_BOT_TOKEN)" ] && [ -n "$(get_env TELEGRAM_USER_ID)" ]; then
            cmd_telegram_service
        else
            warn "Telegram secrets not set — skipping bot autostart. Add them with --configure, then --telegram-service."
        fi
        pull_optional_models
        print_summary
        ;;
    --wizard)  cmd_wizard ;;
    --pull-models) pull_optional_models ;;
    --configure)   configure_secrets ;;
    --pull-heavy)  pull_heavy_models ;;
    --pull-vision) pull_vision_models ;;
    --setup-opencode) setup_opencode ;;
    --list-models) cmd_list_models ;;
    --add-model)    shift; cmd_add_model "$@" ;;
    --download-model) shift; cmd_download_model "$@" ;;
    --probe-model)  shift; cmd_probe_model "$@" ;;
    --vision)       shift; cmd_vision "$@" ;;
    --remove-model) shift; cmd_remove_model "$@" ;;
    --start)   svc_start ;;
    --stop)    svc_stop ;;
    --restart) svc_stop; svc_start ;;
    --status)  svc_status ;;
    --agent)   shift; cmd_agent "$@" ;;
    --telegram)         cmd_telegram ;;
    --telegram-service) cmd_telegram_service ;;
    --image)   shift; do_image "$@" ;;
    --init-project) shift; cmd_init_project "$@" ;;
    --help|-h) print_help ;;
    *) echo "Unknown option: $1"; print_help; exit 2 ;;
esac
