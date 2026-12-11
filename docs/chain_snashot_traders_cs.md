```markdown
# SwingPilot Chain Snapshot CLI (`tools/chain_snapshot.py`) — Trader's Cheat Sheet

> **Version:** V1.0 | **Date:** 2026-12-11 | **Mode:** Strictly Read-Only CLI (Zero Order Placement, Zero Engine State Mutation)  
> **Prerequisite:** OpenAlgo must be running (`./status.sh` -> `OpenAlgo: UP(200)`)[cite: 3]

---

## 1. Quick Operational Rules

* **Supported Indices & 1-Lot Sizes (V1):**
  * **SENSEX (`BFO`):** Step `100` | 1 Lot = `20`
  * **NIFTY (`NFO`):** Step `50` | 1 Lot = `65` (or active config override)
  * **BANKNIFTY (`NFO`):** Step `100` | 1 Lot = `30`
* **Expiry Resolution:** Defaults to upcoming expiry with `MIN_DTE >= 2` (or pass `--expiry 17DEC26` / `15DEC26`).
* **Spot Resolution:** Omit `--spot` to auto-fetch live index spot from OpenAlgo, pass a single spot (`--spot 25928`), or pass comma-separated spots (`--spot 84200,84570`) to compare across PDL / VWAP / PDH.
* **Strike Selection Rules (Modes 2 & 3):**
  * Returns **strictly 1 nearest CE + 1 nearest PE pair** per input spot (`min(|value - target|)`).
  * Scans **ATM + OTM** strikes (`CE >= ATM`, `PE <= ATM`) across `ATM ± 10` by default to stay safely within Fyers API rate limits (use `--include-itm` only when ITM strikes are explicitly needed).
* **Fresh Data Guarantee:** Every run fetches live/closing quotes directly from OpenAlgo (no stale disk cache); missing or zero quotes render safely as `N/A`.

---

## 2. CLI Flags Reference

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--index` | `NIFTY` | Underlying index (`NIFTY`, `SENSEX`, `BANKNIFTY`). |
| `--spot` | Live Spot | Single spot (`25928`) or comma-separated spots (`84200,84570`). |
| `--expiry` | Auto (`DTE >= 2`) | Optional expiry override (e.g., `15DEC26`, `17DEC26`). |
| `--target-capital` | `None` | **Mode 2:** Find nearest 1 CE + 1 PE pair for 1-lot capital in INR (e.g., `6000`). |
| `--target-ltp` | `None` | **Mode 2:** Find nearest 1 CE + 1 PE pair for per-unit option LTP in INR (e.g., `250`). |
| `--target-daylow` | `None` | **Mode 3:** Find nearest 1 CE + 1 PE pair by session Day Low in INR (e.g., `65`). |
| `--scan-steps` | `10` | Half-span strike steps around ATM for Mode 2/3 search (`ATM ± scan_steps`). |
| `--include-itm` | `False` | Include ITM strikes in Mode 2/3 search (default scans ATM + OTM only). |
| `--tsv` | `False` | Print copy-paste tab-separated values (`TSV`) for Google Sheets / Excel. |
| `--watch` | `0` (off) | Continuous refresh interval in seconds (minimum `15`s). |

---

## 3. Ready-to-Run Command Examples

### Mode 1: Standard 11-Row Option Chain (`ATM ± 5 Strikes`)
* **Live SENSEX 11-Row Chain (Copy-Paste TSV):**
  ```bash
  python3 tools/chain_snapshot.py --index SENSEX --expiry 17DEC26 --tsv

```

* **NIFTY 11-Row Chain at Specific Reference Spot (TSV):**
```bash
python3 tools/chain_snapshot.py --index NIFTY --expiry 15DEC26 --spot 25928 --tsv

```



### Mode 2: Find Nearest 1 CE + 1 PE Pair by Capital / Premium

* **Find `₹6,000` (1-Lot Budget) Strikes Across Multiple SENSEX Levels:**
```bash
python3 tools/chain_snapshot.py --index SENSEX --expiry 17DEC26 --spot 84200,84570 --target-capital 6000

```


* **Find `₹250` Per-Unit LTP Strikes on Live NIFTY Spot (TSV):**
```bash
python3 tools/chain_snapshot.py --index NIFTY --target-ltp 250 --tsv

```



### Mode 3: Find Nearest 1 CE + 1 PE Pair by Session Day Low

* **Find Strikes with Session Day Low Near `₹65` Across NIFTY Levels:**
```bash
python3 tools/chain_snapshot.py --index NIFTY --expiry 15DEC26 --spot 25850,25950 --target-daylow 65

```



### Live Auto-Refresh Watch Mode

* **Refresh SENSEX 11-Row Chain Every 30 Seconds (`Ctrl+C` to stop):**
```bash
python3 tools/chain_snapshot.py --index SENSEX --expiry 17DEC26 --watch 30

```



---

## 4. Quick Troubleshooting

* **`OpenAlgo` Connection / Empty Quotes:** Verify `./status.sh` shows `OpenAlgo: UP(200)` before running.


* **Partial Quote Coverage Warning (`[WARN] Partial quote coverage`):** Keep default `--scan-steps 10` without `--include-itm`, or reduce the number of comma-separated `--spot` values to stay under Fyers' ~40-contract burst cap.


* **Pre-Market / Market Holidays:** Before `09:15 IST` or on holidays, `Day Low` may return prior close or `N/A`; run Mode 3 (`--target-daylow`) during live market hours (`09:15–15:30 IST`) for accurate intraday lows.



```

---

Aap ise seedha apne project folder mein save karne ke liye WSL terminal mein neeche command run kar sakte hain (copy-paste karke ya `cat << 'EOF' > docs/chain_snapshot_cheatsheet.md`):

```bash
mkdir -p docs

```

*(Note: Jab aap `openalgo` session band karna chahein, toh `tmux kill-session -t openalgo` chala kar aaj ka Session 3 cleanly close kar sakte hain.)*