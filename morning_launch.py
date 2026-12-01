import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import time

import broker_adapter
import config
from engines.equity_intraday.screener import select_trending_sensex_stocks
from engines.options_momentum.screener import screen_strikes

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DAILY_TARGETS_PATH = os.path.join(BASE_DIR, "daily_targets.json")
TMUX_SESSION = "algo_sess0"


def _python_cmd(script_name: str) -> str:
  venv_activate = os.path.join(BASE_DIR, "venv", "bin", "activate")
  if os.path.isfile(venv_activate):
    return f"source venv/bin/activate && python3 {script_name} --auto; exec bash"
  return f"python3 {script_name} --auto; exec bash"


def _run_tmux(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
  return subprocess.run(["tmux", *args], cwd=BASE_DIR, check=check, capture_output=True, text=True)


def save_daily_targets(options_res: dict, equity_res: dict, path: str = DAILY_TARGETS_PATH) -> dict:
  """Persists today's screener selections to daily_targets.json for config.py auto-loading."""
  now = datetime.datetime.now()
  opts_dict = options_res or {}
  strikes = opts_dict.get("candidate_strikes") or list(config.CANDIDATE_STRIKES)
  underlying = opts_dict.get("underlying") or opts_dict.get("index") or getattr(config, "UNDERLYING", "SENSEX")
  exchange = opts_dict.get("exchange") or config.EXCHANGE
  qty = opts_dict.get("qty") or opts_dict.get("lotsize") or int(config.QTY)

  payload = {
      "date": now.strftime("%Y-%m-%d"),
      "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
      "options": {
          "underlying": underlying,
          "index": underlying,
          "direction": opts_dict.get("direction", "PE"),
          "exchange": exchange,
          "qty": int(qty),
          "expiry": opts_dict.get("expiry"),
          "dte": opts_dict.get("dte"),
          "spot": opts_dict.get("spot"),
          "candidate_strikes": strikes,
      },
      "equity": {
          "regime": equity_res.get("regime", "SIDEWAYS"),
          "direction": equity_res.get("direction", "NONE"),
          "avg_move_pct": float(equity_res.get("avg_move_pct", 0.0)),
          "watchlist": equity_res.get("watchlist", []),
      },
  }
  with open(path, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
  print(f"[SAVED] Daily targets written to {path}")
  return payload


def _tmux_session_exists() -> bool:
  res = _run_tmux(["has-session", "-t", TMUX_SESSION], check=False)
  return res.returncode == 0


def _tmux_existing_windows() -> set[str]:
  res = _run_tmux(["list-windows", "-t", TMUX_SESSION, "-F", "#{window_name}"], check=False)
  if res.returncode != 0:
    return set()
  return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def launch_liq_vwap_window(attach: bool = False) -> bool:
  """Starts the Liquidity Sweep + VWAP engine in dedicated tmux window 'liq_vwap' without restarting existing windows."""
  if not getattr(config, "ENABLE_LIQUIDITY_VWAP_ENGINE", True):
    print("[TMUX] Skipped liq_vwap — ENABLE_LIQUIDITY_VWAP_ENGINE=False.")
    return False
  if not shutil.which("tmux"):
    print("[ERROR] tmux binary not found in PATH; skipping tmux launch.")
    return False

  liq_cmd = _python_cmd("engines/liquidity_vwap/live_runner.py")
  if _tmux_session_exists():
    existing = _tmux_existing_windows()
    if "liq_vwap" in existing:
      print(f"[TMUX] {TMUX_SESSION} already has window 'liq_vwap' — leaving existing windows untouched.")
    else:
      _run_tmux(["new-window", "-t", TMUX_SESSION, "-n", "liq_vwap", "-c", BASE_DIR, liq_cmd])
      print(f"[TMUX] Added {TMUX_SESSION} (liq_vwap) -> {liq_cmd}")
  else:
    _run_tmux(["new-session", "-d", "-s", TMUX_SESSION, "-n", "liq_vwap", "-c", BASE_DIR, liq_cmd])
    print(f"[TMUX] Started {TMUX_SESSION}:0 (liq_vwap) -> {liq_cmd}")

  if attach and sys.stdout.isatty():
    os.execvp("tmux", ["tmux", "attach", "-t", TMUX_SESSION])
  return True


def launch_tmux_engines(
    launch_equity: bool,
    launch_liq_vwap: bool = False,
    attach: bool = False,
    no_restart: bool = False,
):
  """Creates/updates tmux session algo_sess0 with options, conditional equity, and conditional liq_vwap."""
  if not shutil.which("tmux"):
    print("[ERROR] tmux binary not found in PATH; skipping tmux launch.")
    return False

  opt_cmd = _python_cmd("engines/options_momentum/engine.py")
  eq_cmd = _python_cmd("engines/equity_intraday/engine.py")
  liq_cmd = _python_cmd("engines/liquidity_vwap/live_runner.py")

  if no_restart and _tmux_session_exists():
    existing = _tmux_existing_windows()
    if "options" not in existing:
      _run_tmux(["new-window", "-t", TMUX_SESSION, "-n", "options", "-c", BASE_DIR, opt_cmd])
      print(f"[TMUX] Added {TMUX_SESSION} (options) -> {opt_cmd}")
    else:
      print(f"[TMUX] Kept existing {TMUX_SESSION} (options).")

    if launch_equity:
      time.sleep(2.0)
      if "equity" not in existing:
        _run_tmux(["new-window", "-t", TMUX_SESSION, "-n", "equity", "-c", BASE_DIR, eq_cmd])
        print(f"[TMUX] Added {TMUX_SESSION} (equity) -> {eq_cmd}")
      else:
        print(f"[TMUX] Kept existing {TMUX_SESSION} (equity).")

    if launch_liq_vwap:
      time.sleep(2.0)
      if "liq_vwap" not in existing:
        _run_tmux(["new-window", "-t", TMUX_SESSION, "-n", "liq_vwap", "-c", BASE_DIR, liq_cmd])
        print(f"[TMUX] Added {TMUX_SESSION} (liq_vwap) -> {liq_cmd}")
      else:
        print(f"[TMUX] Kept existing {TMUX_SESSION} (liq_vwap).")
  else:
    _run_tmux(["kill-session", "-t", TMUX_SESSION], check=False)

    _run_tmux(["new-session", "-d", "-s", TMUX_SESSION, "-n", "options", "-c", BASE_DIR, opt_cmd])
    print(f"[TMUX] Started {TMUX_SESSION}:0 (options) -> {opt_cmd}")

    win_idx = 1
    if launch_equity:
      time.sleep(2.0)
      _run_tmux(["new-window", "-t", f"{TMUX_SESSION}:{win_idx}", "-n", "equity", "-c", BASE_DIR, eq_cmd])
      print(f"[TMUX] Started {TMUX_SESSION}:{win_idx} (equity)  -> {eq_cmd}")
      win_idx += 1
    else:
      print(f"[TMUX] Skipped {TMUX_SESSION}:1 (equity) — Sensex-30 breadth within ±{getattr(config, 'MARKET_TREND_THRESHOLD_PCT', 0.30):.2f}%.")

    if launch_liq_vwap:
      time.sleep(2.0)
      _run_tmux(["new-window", "-t", f"{TMUX_SESSION}:{win_idx}", "-n", "liq_vwap", "-c", BASE_DIR, liq_cmd])
      print(f"[TMUX] Started {TMUX_SESSION}:{win_idx} (liq_vwap) -> {liq_cmd}")
    else:
      print("[TMUX] Skipped liq_vwap — ENABLE_LIQUIDITY_VWAP_ENGINE=False.")

    _run_tmux(["select-window", "-t", f"{TMUX_SESSION}:0"], check=False)

  if attach and sys.stdout.isatty():
    os.execvp("tmux", ["tmux", "attach", "-t", TMUX_SESSION])
  return True


def main():
  parser = argparse.ArgumentParser(description="Hands-free Morning Screener & Tmux Launcher")
  parser.add_argument(
      "--index",
      default="AUTO",
      choices=["AUTO", "SENSEX", "NIFTY"],
      help="Options index (default: AUTO dynamic rotation by MIN_DTE)",
  )
  parser.add_argument("--direction", default=None, choices=["CE", "PE"], help="Options CE/PE (defaults to regime-aligned)")
  parser.add_argument("--spot", type=float, default=None, help="Optional manual spot override")
  parser.add_argument("--dry-run", action="store_true", help="Run screeners and save daily_targets.json without launching tmux")
  parser.add_argument("--attach", action="store_true", help="Attach to tmux session algo_sess0 after launch")
  parser.add_argument("--liq-vwap-only", action="store_true", help="Start only liq_vwap window without disturbing existing tmux windows")
  parser.add_argument("--no-restart", action="store_true", help="Add missing tmux windows without killing existing running windows")
  args = parser.parse_args()

  launch_liq_vwap = bool(getattr(config, "ENABLE_LIQUIDITY_VWAP_ENGINE", True))

  if args.liq_vwap_only:
    if args.dry_run:
      print(f"[DRY RUN] Would launch {TMUX_SESSION}:liq_vwap (enabled={launch_liq_vwap}) without touching existing windows.")
      return
    launch_liq_vwap_window(attach=args.attach)
    return

  print("\n=== MORNING LAUNCH AUTOMATION ===")
  broker = broker_adapter.BrokerAdapter()
  try:
    equity_res = select_trending_sensex_stocks(broker, return_details=True)
    time.sleep(1.5)
    opt_dir = args.direction
    if not opt_dir:
      if equity_res.get("regime") == "BULLISH":
        opt_dir = "CE"
      elif equity_res.get("regime") == "BEARISH":
        opt_dir = "PE"
      else:
        opt_dir = "CE" if equity_res.get("avg_move_pct", 0.0) >= 0 else "PE"

    options_res = screen_strikes(
        index_name=args.index,
        opt_type=opt_dir,
        spot=args.spot,
        auto=True,
        broker=broker,
    )
  finally:
    broker.shutdown()

  valid_equity_quotes = int((equity_res or {}).get("valid_quotes", 0) or 0)
  live_quotes_ok = bool((options_res or {}).get("live_quotes_ok", False))
  if config.MODE.upper() != "SIMULATION" and valid_equity_quotes == 0 and not live_quotes_ok:
    print("[ABORT] OpenAlgo broker session not returning live quotes. Log in at http://127.0.0.1:5000 and retry.")
    sys.exit(1)

  if not options_res or not options_res.get("candidate_strikes"):
    print("[WARNING] Strike screener returned no sweet-spot strikes; falling back to config.CANDIDATE_STRIKES.")

  payload = save_daily_targets(options_res, equity_res)

  threshold = getattr(config, "MARKET_TREND_THRESHOLD_PCT", 0.30)
  avg_move = abs(payload["equity"]["avg_move_pct"])
  launch_equity = (
      avg_move > threshold
      and payload["equity"]["regime"] in ("BULLISH", "BEARISH")
      and bool(payload["equity"]["watchlist"])
  )

  if args.dry_run:
    print(f"[DRY RUN] Would launch {TMUX_SESSION}: options=True, equity={launch_equity} (|breadth|={avg_move:.2f}%), liq_vwap={launch_liq_vwap}.")
    return

  print("[PACING] Waiting 5.0s after screeners before launching tmux engines...")
  time.sleep(5.0)
  launch_tmux_engines(
      launch_equity=launch_equity,
      launch_liq_vwap=launch_liq_vwap,
      attach=args.attach,
      no_restart=args.no_restart,
  )


if __name__ == "__main__":
  main()
