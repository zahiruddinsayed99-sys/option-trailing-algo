#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_PID_FILE="/tmp/swingpilot_copilot_backend.pid"
FRONTEND_PID_FILE="/tmp/swingpilot_copilot_frontend.pid"
BACKEND_LOG="/tmp/swingpilot_copilot_backend.log"
FRONTEND_LOG="/tmp/swingpilot_copilot_frontend.log"

stop_services() {
  for pidfile in "$BACKEND_PID_FILE" "$FRONTEND_PID_FILE"; do
    if [[ -f "$pidfile" ]]; then
      pid="$(cat "$pidfile")"
      if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        echo "Stopping PID $pid ($pidfile)..."
        kill "$pid" 2>/dev/null || true
      fi
      rm -f "$pidfile"
    fi
  done
  echo "SwingPilot V2.4 Cockpit stopped (algo_sess0 untouched)."
}

status_services() {
  for label_pid in "Backend:$BACKEND_PID_FILE" "Frontend:$FRONTEND_PID_FILE"; do
    label="${label_pid%%:*}"
    pidfile="${label_pid#*:}"
    if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
      echo "$label: RUNNING (PID $(cat "$pidfile"))"
    else
      echo "$label: STOPPED"
    fi
  done
}

case "${1:-start}" in
  stop)
    stop_services
    exit 0
    ;;
  status)
    status_services
    exit 0
    ;;
  start)
    stop_services >/dev/null 2>&1 || true

    echo "Starting FastAPI backend on http://127.0.0.1:8000 ..."
    cd "$ROOT_DIR"
    nohup "$ROOT_DIR/venv/bin/uvicorn" web_app.backend.main:app \
      --host 127.0.0.1 --port 8000 >"$BACKEND_LOG" 2>&1 &
    echo $! >"$BACKEND_PID_FILE"

    echo "Starting Angular 19 cockpit on http://127.0.0.1:4200 ..."
    cd "$ROOT_DIR/web_app/frontend"
    nohup npm run start -- --host 127.0.0.1 --port 4200 >"$FRONTEND_LOG" 2>&1 &
    echo $! >"$FRONTEND_PID_FILE"

    echo "Cockpit launched:"
    echo "  UI:      http://127.0.0.1:4200"
    echo "  API:     http://127.0.0.1:8000/api/health"
    echo "  Logs:    $BACKEND_LOG | $FRONTEND_LOG"
    echo "  Stop:    ./start_copilot_ui.sh stop"
    ;;
  *)
    echo "Usage: $0 {start|stop|status}"
    exit 1
    ;;
esac
