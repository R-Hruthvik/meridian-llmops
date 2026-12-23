#!/usr/bin/env bash
set -euo pipefail

# Meridian LLMOps - Unified Startup Script

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

# Color definitions
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

print_banner() {
    echo -e "${BLUE}"
    echo "============================================================"
    echo "         🚀 Meridian LLMOps Platform Launcher              "
    echo "============================================================"
    echo -e "${NC}"
}

print_help() {
    echo "Usage: ./start.sh [OPTION]"
    echo ""
    echo "Options:"
    echo "  --dev, -d        Start both backend (FastAPI :8000) and frontend (Vite :5173) in dev mode with hot reload (default)"
    echo "  --prod, -p       Build frontend (web/dist) and serve unified from FastAPI (:8000)"
    echo "  --build, -b      Build frontend and start server in production mode"
    echo "  --backend-only   Start only the FastAPI RAG engine backend (:8000)"
    echo "  --gateway-only   Start only the AI Gateway proxy (:8001)"
    echo "  --check-qdrant   Validate Qdrant backend configuration and exit"
    echo "  --help, -h       Show this help message"
    echo ""
    echo "Environment Variables:"
    echo "  PORT             Backend port (default: 8000)"
    echo "  GATEWAY_PORT     Gateway port (default: 8001; PORT is used when explicitly set)"
    echo "  HOST             Backend host (default: 0.0.0.0)"
    echo "  VITE_PORT        Frontend dev port (default: 5173)"
    echo ""
}

ensure_python_deps() {
    if command -v uv >/dev/null 2>&1; then
        if [ ! -f "$ROOT_DIR/.venv/bin/python" ]; then
            echo -e "${BLUE}Installing Python dependencies...${NC}"
            uv sync --frozen --no-dev
        elif ! "$ROOT_DIR/.venv/bin/python" -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
            echo -e "${BLUE}Installing Python dependencies...${NC}"
            uv sync --frozen --no-dev
        fi
    elif command -v python3 >/dev/null 2>&1; then
        if ! python3 -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
            echo -e "${YELLOW}Python dependencies may be missing; install them with 'uv sync --frozen --no-dev' or pip.${NC}"
        fi
    fi
}

ensure_frontend_deps() {
    if [ ! -d "$ROOT_DIR/web/node_modules" ]; then
        echo -e "${BLUE}Installing frontend dependencies...${NC}"
        npm --prefix web ci --no-audit --no-fund
    fi
}

# Read one key from a dotenv file (export prefix, whitespace, quotes, inline comments, CRLF).
dotenv_value_from() {
    local file="$1"
    local key="$2"
    local line name value
    if [ ! -f "$file" ]; then
        return 0
    fi
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in
            export[[:space:]]*)
                line="${line#export}"
                line="${line#"${line%%[![:space:]]*}"}"
                ;;
        esac
        case "$line" in
            *=*) ;;
            *) continue ;;
        esac
        name="${line%%=*}"
        name="${name%"${name##*[![:space:]]}"}"
        if [ "$name" != "$key" ]; then
            continue
        fi
        value="${line#*=}"
        value="${value#"${value%%[![:space:]]*}"}"
        case "$value" in
            \'*)
                value="${value#\'}"
                value="${value%%\'*}"
                ;;
            \"*)
                value="${value#\"}"
                value="${value%%\"*}"
                ;;
            *)
                value="${value%%#*}"
                value="${value%"${value##*[![:space:]]}"}"
                ;;
        esac
        printf '%s' "$value"
        return 0
    done < "$file"
    return 0
}

dotenv_value() {
    dotenv_value_from "$ROOT_DIR/.env" "$1"
}

# Match Settings.vector_backend: environment wins, then .env; server Qdrant is the default.
qdrant_backend() {
    local backend="${VECTOR_BACKEND:-}"
    if [ -z "$backend" ]; then
        backend="$(dotenv_value VECTOR_BACKEND)"
    fi
    printf '%s' "${backend:-qdrant}"
}

# Explicit external Qdrant config (env wins over .env). Settings default localhost:6333 is not "explicit".
qdrant_external_configured() {
    if [ -n "${QDRANT_HOST:-}" ] || [ -n "${QDRANT_PORT:-}" ]; then
        return 0
    fi
    if [ -n "$(dotenv_value QDRANT_HOST)" ] || [ -n "$(dotenv_value QDRANT_PORT)" ]; then
        return 0
    fi
    return 1
}

validate_qdrant_setup() {
    local backend
    backend="$(qdrant_backend)"
    if [ "$backend" = "qdrant_local" ]; then
        echo -e "${GREEN}Qdrant: embedded local backend (VECTOR_BACKEND=qdrant_local) — skipping Docker Compose and server health check.${NC}"
        return 0
    fi
    if qdrant_external_configured; then
        echo -e "${GREEN}Qdrant: external server configured via QDRANT_HOST/QDRANT_PORT — skipping Docker Compose requirement; preflight will verify reachability.${NC}"
        return 0
    fi
    if [ ! -f "$ROOT_DIR/docker-compose.yml" ]; then
        echo -e "${RED}Error: VECTOR_BACKEND=${backend} requires a server Qdrant, but docker-compose.yml is missing.${NC}" >&2
        echo -e "${YELLOW}Use embedded local Qdrant instead: export VECTOR_BACKEND=qdrant_local (optionally QDRANT_LOCAL_PATH=storage/qdrant).${NC}" >&2
        echo -e "${YELLOW}Or set QDRANT_HOST/QDRANT_PORT to a reachable external Qdrant server.${NC}" >&2
        return 1
    fi
    return 0
}

# Bring up Qdrant if Docker is available.
# `up -d` is idempotent: no-op if already running. Left running on exit (persistent data layer).
start_docker_stack() {
    if ! validate_qdrant_setup; then
        return 1
    fi
    if [ "$(qdrant_backend)" = "qdrant_local" ]; then
        return 0
    fi
    if qdrant_external_configured; then
        return 0
    fi
    if ! command -v docker >/dev/null 2>&1; then
        echo -e "${YELLOW}Docker not found — skipping Qdrant startup; the app preflight requires a reachable Qdrant instance.${NC}"
        return 0
    fi
    if ! docker compose ps >/dev/null 2>&1; then
        echo -e "${YELLOW}Docker daemon not running — skipping containers.${NC}"
        return 0
    fi
    echo -e "${BLUE}Starting Qdrant...${NC}"
    docker compose up -d qdrant || echo -e "${YELLOW}Qdrant could not be started; startup preflight will report how to fix it.${NC}"
}

preflight_app_dependencies() {
    echo -e "${BLUE}Checking Qdrant and embedding model availability...${NC}"
    $PYTHON_CMD - <<'PY'
import sys
import time
import urllib.error
import urllib.request

from packages.core.settings import get_settings

settings = get_settings()
if settings.vector_backend != "qdrant_local":
    url = f"http://{settings.qdrant_host}:{settings.qdrant_port}/healthz"
    last_error = None
    for attempt in range(15):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    break
        except (OSError, urllib.error.URLError) as error:
            last_error = error
        if attempt < 14:
            time.sleep(2)
    else:
        print(
            f"Qdrant is not reachable at {url} ({last_error}). Start it with `docker compose up -d qdrant`, "
            "set VECTOR_BACKEND=qdrant_local, or set QDRANT_HOST/QDRANT_PORT to a reachable instance.",
            file=sys.stderr,
        )
        sys.exit(1)

try:
    from services.ingestion.embedder import FastEmbedEmbedder

    FastEmbedEmbedder(
        settings.embedding_model,
        cache_path=settings.fastembed_cache_path,
        expected_dim=settings.qdrant_vector_dim,
    )
except Exception as error:
    print(
        f"Embedding model {settings.embedding_model!r} is unavailable or invalid in "
        f"{settings.fastembed_cache_path!r}: {error}. Check network access and model/cache settings, "
        "then rerun `./start.sh`.",
        file=sys.stderr,
    )
    sys.exit(1)
PY
}

# Parse Python executable
if [ -f "$ROOT_DIR/.venv/bin/python" ]; then
    PYTHON_CMD="$ROOT_DIR/.venv/bin/python"
elif command -v uv >/dev/null 2>&1; then
    PYTHON_CMD="uv run python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD="python3"
else
    echo -e "${RED}Error: Python 3 not found.${NC}"
    exit 1
fi

HOST="${HOST:-0.0.0.0}"
VITE_PORT="${VITE_PORT:-5173}"
MODE="dev"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dev|-d)
            MODE="dev"
            shift
            ;;
        --prod|-p|--build|-b)
            MODE="prod"
            shift
            ;;
        --backend-only)
            MODE="backend"
            shift
            ;;
        --gateway-only)
            MODE="gateway"
            shift
            ;;
        --check-qdrant)
            if validate_qdrant_setup; then
                exit 0
            else
                exit 1
            fi
            ;;
        --help|-h)
            print_banner
            print_help
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            print_help
            exit 1
            ;;
    esac
done

if [ "$MODE" = "gateway" ]; then
    GATEWAY_PORT="${GATEWAY_PORT:-${PORT:-8001}}"
fi
PORT="${PORT:-8000}"

# Auth keys: environment, then .env.local, then .env (shared project config).
# A key generated by this script is marked in .env.local and is a fallback only:
# it never shadows a key from .env. Production never reads .env.local.
# Read them before the mode checks so --prod sees keys that live only in .env.
PRODUCTION_KEYS=0
if [ "$MODE" = "prod" ] || [ "${APP_ENV:-development}" = "production" ]; then
    PRODUCTION_KEYS=1
fi

for _key_var in API_KEYS LITELLM_MASTER_KEY; do
    _key_val="${!_key_var:-}"
    _key_source="environment"
    if [ -z "$_key_val" ] && [ "$PRODUCTION_KEYS" = "0" ]; then
        _key_val="$(dotenv_value_from "$ROOT_DIR/.env.local" "$_key_var")"
        _key_source=".env.local"
        # A generated key is a fallback only. Inspect the first matching line: a
        # user-written line above it is an intentional override and must win.
        # Accept the same export prefix, indentation and spacing as dotenv_value_from.
        _first_key_line="$(grep -m1 -E "^[[:space:]]*(export[[:space:]]+)?${_key_var}[[:space:]]*=" "$ROOT_DIR/.env.local" 2>/dev/null || true)"
        case "$_first_key_line" in
            *"# generated by start.sh")
                _dotenv_val="$(dotenv_value "$_key_var")"
                if [ -n "$_dotenv_val" ]; then
                    _key_val="$_dotenv_val"
                    _key_source=".env"
                fi
                ;;
        esac
    fi
    if [ -z "$_key_val" ]; then
        _key_val="$(dotenv_value "$_key_var")"
        _key_source=".env"
    fi
    if [ -n "$_key_val" ]; then
        export "$_key_var=$_key_val"
        echo -e "${BLUE}${_key_var}: loaded from ${_key_source}${NC}"
    fi
done
unset _key_var _key_val _key_source _dotenv_val _first_key_line

# Production is explicit and must never fall back to generated local keys.
if [ "$PRODUCTION_KEYS" = "1" ]; then
    if [ "$MODE" = "dev" ] && [ "${APP_ENV:-}" = "production" ]; then
        echo -e "${RED}Error: APP_ENV=production cannot be used with --dev.${NC}"
        exit 1
    fi
    export APP_ENV=production
    if [ -z "${API_KEYS:-}" ] || [ -z "${LITELLM_MASTER_KEY:-}" ]; then
        echo -e "${RED}Error: API_KEYS and LITELLM_MASTER_KEY must be set for --prod.${NC}"
        exit 1
    fi
    if ! $PYTHON_CMD -c 'import json,os,sys; entries=json.loads(os.environ["API_KEYS"]); sys.exit(not (isinstance(entries,dict) and any(isinstance(item,dict) and item.get("role")=="admin" and isinstance(item.get("tenant"),str) and item["tenant"] for item in entries.values())))'; then
        echo -e "${RED}Error: API_KEYS must include an admin key with a tenant.${NC}"
        exit 1
    fi
else
    export APP_ENV="${APP_ENV:-development}"

    if [ -z "${API_KEYS:-}" ]; then
        DEV_API_KEY="$($PYTHON_CMD -c 'import secrets; print(secrets.token_urlsafe(32))')"
        API_KEYS="$($PYTHON_CMD -c 'import json,sys; print(json.dumps({sys.argv[1]: {"tenant":"default","role":"admin"}}, separators=(",",":")))' "$DEV_API_KEY")"
        umask 077
        local_env_tmp="$(mktemp "$ROOT_DIR/.env.local.XXXXXX")"
        if [ -f "$ROOT_DIR/.env.local" ]; then
            # Drop every API_KEYS variant (export/indented/spaced) plus any marked
            # generated LITELLM line, so repeated starts cannot accumulate duplicates.
            awk '
                /^[[:space:]]*(export[[:space:]]+)?API_KEYS[[:space:]]*=/ { next }
                /^[[:space:]]*(export[[:space:]]+)?LITELLM_MASTER_KEY[[:space:]]*=.*# generated by start\.sh$/ { next }
                { print }
            ' "$ROOT_DIR/.env.local" > "$local_env_tmp"
        fi
        printf 'API_KEYS=%s # generated by start.sh\n' "$API_KEYS" >> "$local_env_tmp"
        chmod 600 "$local_env_tmp"
        mv "$local_env_tmp" "$ROOT_DIR/.env.local"
        echo -e "${YELLOW}Generated a local development API key in .env.local (mode 600); no key was configured in the environment, .env.local or .env.${NC}"
        unset DEV_API_KEY
    fi
    export API_KEYS
    export LITELLM_MASTER_KEY="${LITELLM_MASTER_KEY:-sk-dev-$($PYTHON_CMD -c 'import secrets;print(secrets.token_urlsafe(24))')}"
fi

print_banner

# Skip compose/Qdrant checks for gateway-only mode; the gateway does not use Qdrant.
if [ "$MODE" != "gateway" ]; then
    start_docker_stack
    ensure_python_deps
    preflight_app_dependencies
fi

BACKEND_PID=""
FRONTEND_PID=""
FOREGROUND_PID=""
CLEANED_UP=0

# Run each child in its own process group so signals reach uvicorn's reloader and workers.
if command -v setsid >/dev/null 2>&1; then
    HAS_SETSID=1
else
    HAS_SETSID=0
    set -m
fi

launch_in_group() {
    if [ "$HAS_SETSID" = "1" ]; then
        exec setsid "$@"
    fi
    exec "$@"
}

kill_process_group() {
    local signal="$1" pid="$2"
    [ -n "$pid" ] || return 0
    kill "-$signal" -- "-$pid" 2>/dev/null || kill "-$signal" "$pid" 2>/dev/null || true
}

group_alive() {
    local pid="$1"
    [ -n "$pid" ] || return 1
    kill -0 -- "-$pid" 2>/dev/null || kill -0 "$pid" 2>/dev/null
}

# Trap function to clean up child processes on Ctrl+C / kill
cleanup() {
    if [ "$CLEANED_UP" = "1" ]; then
        return
    fi
    CLEANED_UP=1
    trap '' INT TERM
    echo -e "\n${YELLOW}Shutting down Meridian services...${NC}"
    local pids=("$BACKEND_PID" "$FRONTEND_PID" "$FOREGROUND_PID")
    local pid attempt alive
    for pid in "${pids[@]}"; do
        kill_process_group TERM "$pid"
    done
    for attempt in {1..50}; do
        alive=0
        for pid in "${pids[@]}"; do
            if group_alive "$pid"; then
                alive=1
                break
            fi
        done
        if [ "$alive" = "0" ]; then
            break
        fi
        sleep 0.1
    done
    for pid in "${pids[@]}"; do
        if group_alive "$pid"; then
            kill_process_group KILL "$pid"
        fi
    done
    wait 2>/dev/null || true
    echo -e "${GREEN}All services stopped cleanly.${NC}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_foreground() {
    local pid status=0
    launch_in_group "$@" &
    pid=$!
    FOREGROUND_PID="$pid"
    wait "$pid" || status=$?
    FOREGROUND_PID=""
    return "$status"
}

if [ "$MODE" = "prod" ]; then
    ensure_python_deps
    ensure_frontend_deps
    echo -e "${YELLOW}Building web frontend into web/dist...${NC}"
    npm --prefix web run build

    echo -e "${GREEN}Frontend built successfully.${NC}"
    echo -e "${BLUE}Starting unified FastAPI server at http://${HOST}:${PORT}${NC}"
    echo -e "${BLUE}API Documentation: http://localhost:${PORT}/docs${NC}"
    echo -e "${YELLOW}Press Ctrl+C to stop the server.${NC}\n"

    run_foreground $PYTHON_CMD -m uvicorn services.rag_engine.app:app --host "$HOST" --port "$PORT"

elif [ "$MODE" = "backend" ]; then
    ensure_python_deps
    echo -e "${BLUE}Starting RAG Engine Backend at http://${HOST}:${PORT}${NC}"
    echo -e "${BLUE}API Documentation: http://localhost:${PORT}/docs${NC}"
    echo -e "${YELLOW}Press Ctrl+C to stop.${NC}\n"

    run_foreground $PYTHON_CMD -m uvicorn services.rag_engine.app:app --host "$HOST" --port "$PORT" --reload

elif [ "$MODE" = "gateway" ]; then
    ensure_python_deps
    echo -e "${BLUE}Starting AI Gateway at http://${HOST}:${GATEWAY_PORT}${NC}"
    echo -e "${BLUE}API Documentation: http://localhost:${GATEWAY_PORT}/docs${NC}"
    echo -e "${YELLOW}Press Ctrl+C to stop.${NC}\n"

    run_foreground $PYTHON_CMD -m uvicorn services.gateway.app:app --host "$HOST" --port "$GATEWAY_PORT" --reload

elif [ "$MODE" = "dev" ]; then
    ensure_python_deps
    ensure_frontend_deps
    echo -e "${BLUE}Starting in Development Mode (Hot-Reload Enabled)${NC}\n"

    # Start backend
    echo -e "${GREEN}1. Launching FastAPI Backend on http://${HOST}:${PORT}...${NC}"
    launch_in_group $PYTHON_CMD -m uvicorn services.rag_engine.app:app --host "$HOST" --port "$PORT" --reload &
    BACKEND_PID=$!

    # Start frontend
    echo -e "${GREEN}2. Launching Vite Frontend on http://localhost:${VITE_PORT}...${NC}"
    launch_in_group npm --prefix web run dev -- --port "$VITE_PORT" --host &
    FRONTEND_PID=$!

    sleep 1
    echo -e "\n${GREEN}============================================================${NC}"
    echo -e "${GREEN}  ✓ Web Studio UI:  ${NC}http://localhost:${VITE_PORT}"
    echo -e "${GREEN}  ✓ FastAPI Backend:${NC}http://localhost:${PORT}"
    echo -e "${GREEN}  ✓ Swagger API Docs:${NC}http://localhost:${PORT}/docs"
    echo -e "${GREEN}============================================================${NC}"
    echo -e "${YELLOW}Press Ctrl+C to stop both services.${NC}\n"

    # Wait for either process to exit
    wait -n $BACKEND_PID $FRONTEND_PID 2>/dev/null || wait
fi
