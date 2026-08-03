#!/bin/bash
# ─────────────────────────────────────────────────────────────
# MSB Sales Chatbot — Start all services
# ─────────────────────────────────────────────────────────────
# Usage:
#   ./run.sh           → start API + frontend
#   ./run.sh api       → start only the Python retriever API
#   ./run.sh frontend  → start only the Next.js frontend
#   ./run.sh cli       → start the CLI chatbot (no frontend)
#   ./run.sh stop      → stop all background services
# ─────────────────────────────────────────────────────────────

set -e
# Job control: gives each background service its own process group so we can
# signal the whole tree on stop.
set -m

PROJECT_ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_ROOT"

# Prefer the project virtualenv if present, so `./run.sh` works without a
# pre-activated shell.
if [ -x "$PROJECT_ROOT/.venv/bin/python" ]; then
    PYTHON="$PROJECT_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3 || command -v python)"
fi

API_PORT="${API_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-3000}"
PID_DIR="$PROJECT_ROOT/.pids"
mkdir -p "$PID_DIR"

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

log()  { echo -e "${GREEN}[MSB]${NC} $1"; }
warn() { echo -e "${YELLOW}[MSB]${NC} $1"; }
err()  { echo -e "${RED}[MSB]${NC} $1"; }

# Kill the whole process group so child processes (e.g. npm's `next dev`)
# die with their parent instead of being orphaned and holding the port.
stop_service() {
    local name="$1"
    local pidfile="$PID_DIR/$name.pid"
    if [ -f "$pidfile" ]; then
        local pid=$(cat "$pidfile")
        if kill -0 "$pid" 2>/dev/null; then
            kill -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null
            log "Stopped $name (PID $pid)"
        fi
        rm -f "$pidfile"
    fi
}

# Poll a URL until it answers, so "running" means "actually serving" rather
# than just "process not dead yet".
wait_for_url() {
    local url="$1" tries="${2:-30}" i=0
    while [ "$i" -lt "$tries" ]; do
        if curl -s -o /dev/null -m 2 "$url"; then return 0; fi
        i=$((i + 1))
        sleep 1
    done
    return 1
}

stop_all() {
    stop_service "api"
    stop_service "frontend"
    log "All services stopped."
}

start_api() {
    stop_service "api"
    log "Starting Python Retriever API on port $API_PORT..."
    "$PYTHON" -m src.api --port "$API_PORT" &
    echo $! > "$PID_DIR/api.pid"
    if wait_for_url "http://127.0.0.1:$API_PORT/api/health" 30; then
        log "API running → http://127.0.0.1:$API_PORT"
    else
        err "API failed to start (no response on port $API_PORT). Check logs."
        return 1
    fi
}

start_frontend() {
    stop_service "frontend"
    if [ ! -d "$PROJECT_ROOT/frontend/node_modules" ]; then
        warn "frontend/node_modules missing — running npm install..."
        (cd "$PROJECT_ROOT/frontend" && npm install)
    fi
    log "Starting Next.js frontend on port $FRONTEND_PORT..."
    (cd "$PROJECT_ROOT/frontend" && npm run dev -- --port "$FRONTEND_PORT") &
    echo $! > "$PID_DIR/frontend.pid"
    if wait_for_url "http://localhost:$FRONTEND_PORT" 60; then
        log "Frontend running → http://localhost:$FRONTEND_PORT"
    else
        err "Frontend failed to start (no response on port $FRONTEND_PORT). Check logs."
        return 1
    fi
}

start_cli() {
    log "Starting CLI chatbot..."
    "$PYTHON" -m src.chatbot
}

# ─────────────────────────────────────────────────────────────

case "${1:-all}" in
    all)
        log "═══════════════════════════════════════════════"
        log "  MSB Sales Chatbot"
        log "═══════════════════════════════════════════════"
        start_api
        start_frontend
        echo ""
        log "All services running:"
        log "  • API:      http://127.0.0.1:$API_PORT/api/health"
        log "  • Frontend: http://localhost:$FRONTEND_PORT"
        echo ""
        log "Press Ctrl+C to stop all services."
        trap stop_all EXIT INT TERM
        wait
        ;;
    api)
        start_api
        trap "stop_service api" EXIT INT TERM
        wait
        ;;
    frontend)
        start_frontend
        trap "stop_service frontend" EXIT INT TERM
        wait
        ;;
    cli)
        start_cli
        ;;
    stop)
        stop_all
        ;;
    *)
        echo "Usage: ./run.sh [all|api|frontend|cli|stop]"
        exit 1
        ;;
esac
