#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 http://127.0.0.1:5000/ || true)
if [[ "$HTTP_CODE" =~ ^[234][0-9]{2}$ ]]; then
  OPENALGO_STATUS="UP(${HTTP_CODE})"
else
  OPENALGO_STATUS="DOWN"
fi

if command -v tmux >/dev/null 2>&1; then
  TMUX_WINS=$(tmux list-windows -a -F "#{session_name}:#{window_index}:#{window_name}" 2>/dev/null | paste -sd "," - || true)
  TMUX_STATUS="${TMUX_WINS:-none}"
else
  TMUX_STATUS="no-tmux"
fi

CSV_SUMMARY=$(python3 - <<'PY'
import csv, datetime, json, os
from zoneinfo import ZoneInfo

today = datetime.datetime.now(ZoneInfo("Asia/Kolkata")).date().strftime("%Y-%m-%d")

def _read_jsonl(path):
    rows = []
    if not os.path.isfile(path):
        return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows

def summarize_csv(path, label):
    if not os.path.isfile(path):
        return f"{label}: missing"
    with open(path, "r", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return f"{label}: 0T ₹0.00 (last: none)"
    today_rows = [r for r in rows if str(r.get("Timestamp", "")).startswith(today)]
    cum_pnl = sum(float(r.get("Net_PnL", 0) or 0) for r in today_rows)
    last = rows[-1]
    last_sym = last.get("Symbol", "?")
    last_net = float(last.get("Net_PnL", 0) or 0)
    last_reason = last.get("Exit_Reason", "?")
    return f"{label}: {len(today_rows)}T ₹{cum_pnl:+.2f} (last: {last_sym} ₹{last_net:+.2f} {last_reason})"

def summarize_telemetry(tel_path, csv_path, label):
    records = _read_jsonl(tel_path)
    today_recs = [
        r for r in records
        if str(r.get("ts", "")).startswith(today)
        and str(r.get("mode", "")).upper() not in ("SIMULATION", "FORWARD_TEST")
    ]
    if not today_recs:
        if os.path.isfile(csv_path):
            return summarize_csv(csv_path, label)
        ft_count = sum(1 for r in records if str(r.get("ts", "")).startswith(today) and str(r.get("mode", "")).upper() == "FORWARD_TEST")
        suffix = f" (forward-test events: {ft_count})" if ft_count else ""
        return f"{label}: 0T ₹0.00 (state: IDLE){suffix}"

    closed = [r for r in today_recs if r.get("event") in ("POSITION_CLOSED", "EXIT_CONFIRMED")]
    cum_pnl = sum(float(r.get("pnl_net", r.get("pnl", 0)) or 0) for r in closed)
    last = today_recs[-1]
    state = last.get("state", "?")
    substate = last.get("substate")
    state_disp = f"{state}:{substate}" if substate else f"{state}"
    if closed:
        lc = closed[-1]
        sym = lc.get("symbol") or lc.get("trade_id") or "?"
        reason = lc.get("reason") or lc.get("reject_reason") or "?"
        net_v = float(lc.get("pnl_net", lc.get("pnl", 0)) or 0)
        return f"{label}: {len(closed)}T ₹{cum_pnl:+.2f} (state: {state_disp}, last: {sym} {reason} ₹{net_v:+.2f})"
    return f"{label}: 0T ₹0.00 (state: {state_disp}, last: {last.get('event', '?')})"

opts_s = summarize_telemetry("logs/v3_telemetry.jsonl", "v3_paper_trades_log.csv", "Options")
eq_s = summarize_telemetry("logs/equity_sweep_telemetry.jsonl", "equity_paper_trades_log.csv", "Equity")
lv_s = summarize_telemetry("logs/liquidity_vwap_telemetry.jsonl", "", "LiqVWAP")
print(f"{opts_s} | {eq_s} | {lv_s}")
PY
)

echo "OpenAlgo: ${OPENALGO_STATUS} | tmux: [${TMUX_STATUS}] | ${CSV_SUMMARY}"
