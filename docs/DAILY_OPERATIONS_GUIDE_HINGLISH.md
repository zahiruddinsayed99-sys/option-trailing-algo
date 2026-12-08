# SwingPilot -- Daily Operations Guide V2 (Hinglish)

> **Purpose:** Beginner traders aur developers ke liye daily pre-market checks, safe launch, market-hours monitoring, troubleshooting, EOD audit, isolated Shadow Observer testing aur development governance ka practical operating manual.
>
> **Project:** `option-trailing-algo`  
> **Effective baseline:** `dev` at `8c375b51cf8b0d2649d4368cde1824dc8221dab0` *(Round 7 Post-Market BA Fixes merged)*  
> **Timezone:** `Asia/Kolkata` (IST)  
> **Operating mode:** Analyze / Paper Trading  
> **Status:** **LIVE trading is NOT approved.**

---

## 1. Roles, Authority aur Safety Boundaries

Kaun kya decide aur execute kar sakta hai, yeh bilkul clear rehna chahiye:

| Role | Responsibility aur Final Authority |
|---|---|
| **Project Owner** | Strategy aur risk rules par final authority; PAPER/LIVE mode change, code integration/merge/deployment, aur authorized operation ke bahar kisi bhi broker/API activity ka approval sirf Owner deta hai. |
| **Antigravity / Developer** | Sirf explicitly approved scope implement karta hai; code review, testing aur documentation update karta hai; har claimed fix ke liye verified evidence deta hai. Strategy, risk, capital, execution ya deployment settings independently change **nahi** kar sakta. |
| **Independent Reviewer** | Code changes, test results, runtime evidence aur operational risks review karta hai aur `PASS` / `FAIL` / `INCOMPLETE` recommendation deta hai. Reviewer ki recommendation LIVE trading ya merge authorization **nahi** hoti. |

---

## 2. System Overview aur Engine Matrix

Is setup mein ek supporting gateway, master launcher/utilities aur teen alag trading engines hain. Shadow Observer isse **bilkul alag** offline research component hai.

| Component | Script / Location | Role |
|---|---|---|
| OpenAlgo Gateway | `~/trading-projects/openalgo` | Fyers broker connectivity, market-data access aur order routing gateway (**trading strategy engine nahi hai**). |
| Engine 1 -- Options Momentum V4.0 | `engines/options_momentum/engine.py` | Options momentum setup: Option VWAP + 9/21 EMA + `Close > Open` + volume confirmation. |
| Engine 2 -- Cash Equity Liquidity Sweep V2.1 | `engines/equity_intraday/engine.py` | Selected top-4 Sensex-30 stocks (`NSE`) mein bi-directional intraday liquidity sweep setups. |
| Engine 3 -- Liquidity Sweep + VWAP | `engines/liquidity_vwap/live_runner.py` | `PDH`/`PDL` aur `FSH`/`FSL` liquidity sweep, reclaim aur Option VWAP setups. |
| Master Launcher | `morning_launch.py` | Screeners run karta hai, `daily_targets.json` banata hai aur enabled engines ko `algo_sess0` tmux session mein launch karta hai. |
| Health Check | `status.sh` | Running services, gateway aur engine processes ki current health check karta hai. |
| EOD Evidence Collector | `collect_eod.sh` (`scripts/eod_collect.py`) | Broker/API verification read-only hai; disk par EOD evidence, hash-verified archive (`SHA256SUMS`), `broker_snapshot.json` aur raw AI bundle write karta hai. |
| Disconnect & 429 Recovery Guide | `docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md` | Internet outage aur broker 429 cooldown recovery steps. |
| EOD AI Report Prompt | `docs/EOD_AI_REPORT_GENERATION_PROMPT.md` | 4 structured daily validation reports generate karne ka prompt. |
| Shadow Observer P1 *(Isolated Research)* | Branch `feature/shadow-observer-p1` (separate worktree) | EOD-to-morning volatility research tool; zero trading capability, zero live API polling, `dev` se completely alag. |

### Engine Matrix (Source/Config Reference — Multi-Session Validation Pending)

| Engine | `tmux` Window | Capital / Sizing (`config.py`) | Key Session Windows (IST) | Daily Limits & Kill-Switches | Trade / Telemetry Logs |
|---|---|---|---|---|---|
| **Options Momentum V4.0** | `algo_sess0:0` (`options`) | 1 lot (`₹4,000–₹5,500/lot` re-checked at order trigger; `₹1,500–₹2,500` if `IS_EXPIRY_DAY=TRUE`); `SENSEX=20` (Dec 2026) / `25` (`>= 2027-01-01`), `NIFTY=65`; `MIN_DTE=2` | **09:15–09:30** Observe & hydrate 3m *(PDH/PDL spot-structure bias)*<br>**09:30–11:00** `1.3x` Vol<br>**11:00–13:30** `0.95x` Vol *(midday spot-MSS reassessment at `10:00`/`10:30`/`11:30`/`12:30` via `OPTIONS_ENABLE_MIDDAY_REASSESSMENT=TRUE`; `OPTIONS_ALLOW_NO_DEPTH_FALLBACK=TRUE`)*<br>**15:15** MIS square-off | Max `3` trades/day; Max `25%` SL cap; `-₹1,200` daily loss cap + pre-trade 1R headroom guard | `v3_paper_trades_log.csv`<br>`logs/v3_telemetry.jsonl` |
| **Cash Equity Liquidity Sweep V2.1** | `algo_sess0:1` (`equity`) *(auto-launched jab watchlist non-empty ho)* | Up to `₹25,000` MIS notional; `₹400` fixed risk/trade (`<= 0.8%` SL); Top-4 Sensex-30 (`NSE`, `EQUITY_DIRECTION=BOTH`) | **09:15–10:15** OR observe & VWAP hydrate<br>**10:15–13:15** OR lock & bi-dir sweep/reclaim<br>**13:30** Hard flatten / MIS square-off | Max `2` trades/day; Max `1` open position; `-₹800` daily kill-switch; 4-state feed machine + verified exit | `equity_paper_trades_log.csv`<br>`logs/equity_sweep_telemetry.jsonl` |
| **Liquidity Sweep + VWAP** | `algo_sess0:2` (`liq_vwap`) *(controlled by `ENABLE_LIQUIDITY_VWAP_ENGINE`)* | Strictly 1 lot closest-to-ATM in `₹4,000–₹5,500/lot`; `SENSEX 20/25`, `NIFTY 65`; `MIN_DTE=2`; `LIQUIDITY_VWAP_PAPER_MODE=TRUE` default | **09:15–09:30** Opening cooldown<br>**09:30–11:30** `PDH`/`PDL` sweep<br>**09:30–13:30** 5-bar fractal marking<br>**13:30–14:45** `FSH`/`FSL` + Option VWAP<br>**15:15** Hard square-off | Max `3` trades/day; `2` full SLs or `-₹1,200` daily cap $\rightarrow$ `DAILY_HALT`; `+1.5R` BE; `3.0R` target; 30s WS watchdog | `logs/liquidity_vwap_telemetry.jsonl` |

> **Beginner Note:** Engine enabled hona aur us din trade milna alag baatein hain. Valid setup nahi bana toh **No Trade** ek normal aur healthy outcome hai.

---

## 3. Daily Trading Operations (IST Schedule)

### A. Pre-Market Checklist (`09:00–09:15 IST`)

Kuch bhi launch karne se **pehle** yeh sab checks `~/trading-projects/option-trailing-algo` mein run aur verify karein:

1. **Verify branch `dev` aur exact commit:**
   ```bash
   cd ~/trading-projects/option-trailing-algo
   git branch --show-current
   git rev-parse HEAD
   ```
   - **Purpose:** Confirm exact approved trading codebase launch ho rahi hai.
   - **Expected output:** `dev` aur `8c375b51cf8b0d2649d4368cde1824dc8221dab0`.
   - **Failure condition:** Different branch (e.g., `feature/shadow-observer-p1`) ya mismatching commit hash.
   - **Safe recovery:** Launch mat karein; branch/commit discrepancy Project Owner ko escalate karein (bina approval reset/checkout na karein).

2. **Verify protected Round 6B checksums:**
   ```bash
   sha256sum -c backups/baseline_2026-12-07_round6b/SHA256SUMS.txt
   ```
   - **Purpose:** Verify protected Round 6B files tampered nahi hain.
   - **Expected output:** Har listed file par `: OK`.
   - **Failure condition:** Kisi bhi file par `FAILED` ya `No such file`.
   - **Safe recovery:** Launch stop karein (`No-Go`) aur mismatch Project Owner ko report karein.

3. **Check unexpected code changes:**
   ```bash
   git status --short
   ```
   - **Purpose:** Confirm `engines/`, `broker_adapter.py`, `config.py`, ya `morning_launch.py` mein koi unexpected change nahi hai.
   - **Expected output:** Sirf expected `.gitignore` aur runtime `logs/*` files (zero modified `.py` strategy/adapter files).
   - **Failure condition:** Unapproved `.py` ya config file modification dikhna.
   - **Safe recovery:** Existing files ko clean/overwrite/reset kiye bina `No-Go` declare karein aur Owner review lein.

4. **Check & Boot OpenAlgo Gateway aur HTTP Reachability Verify Karein (`09:05 IST`):**
   Pehle existing `openalgo` tmux session aur port `5000` par HTTP reachability check karein:
   ```bash
   date
   tmux has-session -t openalgo 2>/dev/null && echo "TMUX_OPENALGO_EXISTS" || echo "TMUX_OPENALGO_MISSING"
   curl -s -o /dev/null -w "%{http_code}\n" --max-time 2 http://127.0.0.1:5000/ || echo "DOWN"
   ```
   *(Note: HTTP `2xx`/`3xx`/`4xx` response sirf yeh prove karta hai ki port `5000` par server **HTTP reachable** hai — yeh gateway ki complete health ya Fyers broker authentication prove **nahi** karta. Step 5 mein Fyers login aur Analyze Mode alag se verify karna mandatory hai.)*

   Dono signals (`tmux` session + HTTP status) ke basis par action lein:

   | `tmux` Session | HTTP (`127.0.0.1:5000`) | Required Action |
   |---|---|---|
   | **Exists** (`TMUX_OPENALGO_EXISTS`) | **Reachable** (`200`/`3xx`/`4xx`) | Running gateway ko **bilkul retain karein** (koi `kill-session` na chalayein); `tmux attach -t openalgo` se inspect karke `Ctrl+B`, `D` se detach karein, aur Step 5 mein Fyers login alag se verify karein. |
   | **Missing** (`TMUX_OPENALGO_MISSING`) | **Reachable** (`200`/`3xx`/`4xx`) | **Duplicate gateway start na karein!** Iska matlab hai ek independent/manual OpenAlgo ya port-5000 process pehle se chal raha hai. Pehle existing process inspect karein (`ss -tulpn '( sport = :5000 )'` aur `pgrep -fa app.py`) aur Step 5 se Fyers login/auth verify karein. |
   | **Missing** (`TMUX_OPENALGO_MISSING`) | **Down** (`DOWN` / `000`) | Pehle confirm karein ki port `5000` free hai (`ss -tulpn '( sport = :5000 )'` aur `pgrep -fa app.py` empty hon), phir hi niche diya **Fresh Start** command chalayein. |
   | **Exists** (`TMUX_OPENALGO_EXISTS`) | **Down** (`DOWN` / `000`) | `tmux attach -t openalgo` / pane logs aur running process inspect karein; issue confirm hone par hi controlled recovery restart karein. |

   - **Fresh Start (sirf `TMUX_OPENALGO_MISSING` + `DOWN` aur port `5000` free hone par):**
     ```bash
     ss -tulpn | grep :5000 || echo "PORT_5000_FREE"
     tmux new-session -d -s openalgo -c ~/trading-projects/openalgo "source venv/bin/activate && python3 app.py; exec bash"
     tmux attach -t openalgo
     ```
   - **Controlled Recovery Restart (sirf `TMUX_OPENALGO_EXISTS` + `DOWN`/stuck confirm hone par):** Pehle `tmux attach -t openalgo` / pane logs inspect karein; stuck/crashed confirm hone par hi controlled recovery ke roop mein `tmux kill-session -t openalgo` chalakar port `5000` aur process clear verify karne ke baad upar wale `tmux new-session` command se clean restart karein.
   - **Purpose:** Existing OpenAlgo process ko safe retain/inspect karna aur sirf confirmed free port par gateway safely start/recover karna (`tmux` `openalgo` session mein).
   - **Expected output:** `Running on http://127.0.0.1:5000` (aur HTTP check par `2xx`/`3xx`/`4xx` = **HTTP reachable**); phir `Ctrl+B`, `D` se safely detach karein aur Step 5 par Fyers authentication verify karein.
   - **Failure condition:** Port conflict (`Address already in use`), Python traceback, `TMUX_OPENALGO_MISSING` ke bawajood port occupied hona, ya gateway URL `DOWN`/unreachable.
   - **Safe recovery:** Running process/logs inspect karein; HTTP reachable hone par kabhi duplicate gateway process launch na karein aur healthy gateway ko unnecessarily restart na karein.

5. **Confirm Analyze / Paper mode:**  
   Browser mein `http://127.0.0.1:5000` kholein, Fyers login successful confirm karein, aur verify karein ki **Analyze Mode** active hai (`config.py` mein `MODE="OPENALGO"` Analyze Mode ke through paper routing karta hai; `LIQUIDITY_VWAP_PAPER_MODE` aur `EQUITY_PAPER_MODE` defaults `TRUE` rahein).

6. **Confirm broker state completely flat hai:**  
   OpenAlgo dashboard (`positionbook` aur `orderbook`) mein check karein:
   - **Zero** open positions
   - **Zero** pending/open orders
   *(Note: Persisted engine state files `reconcile_on_startup()`, `load_and_reconcile_state()`, aur `load_options_state()` check karti hain ki `saved["date"] == today_str` — pichhle din ki state files automatically ignore hoti hain, isliye runtime `logs/` manually delete/reset na karein.)*

7. **Verify configuration (`config.py` aur environment variables):**
   - `ENABLE_LIQUIDITY_VWAP_ENGINE=TRUE`
   - `MIN_DTE=2`
   - `AUTO_INDEX_ROTATION=TRUE`
   - `OPTIONS_ENABLE_MIDDAY_REASSESSMENT=TRUE`
   - `OPTIONS_ALLOW_NO_DEPTH_FALLBACK=TRUE`
   - `EQUITY_DIRECTION=BOTH`
   - `IS_EXPIRY_DAY`: verify karein ki yeh actual selected instrument aur contract expiry se match karta ho (bina Project Owner approval ke koi unapproved override na lagayein).

8. **Run pre-launch verification checks:**
   ```bash
   cd ~/trading-projects/option-trailing-algo
   source venv/bin/activate
   python3 engines/liquidity_vwap/forward_test_runner.py
   python3 morning_launch.py --dry-run
   ```
   - **`python3 engines/liquidity_vwap/forward_test_runner.py`:**
     - **Purpose:** Offline simulated `LiquidityVWAPEngine` sanity check (`offline_sim=True`, synthetic `2026-11-30` session).
     - **Side effects:** Yeh completely read-only **nahi** hai — yeh `logs/forward_test_telemetry.jsonl` ko rewrite/truncate aur `logs/forward_test_state.json` ko write karta hai (live trading logs se alag).
     - **Expected output:** `[INIT] Selected Index: NIFTY ...`, `=== FORWARD TEST SUMMARY ===`, 2 simulated trades, aur `Total Session Realized PnL: ... | Full SLs: ...`.
     - **Failure condition:** `AssertionError`, `ImportError`, ya non-zero traceback.
     - **Safe recovery:** Launch mat karein; venv/code discrepancy investigate karein aur Owner ko report karein.
   - **`python3 morning_launch.py --dry-run`:**
     - **Purpose:** Live OpenAlgo screeners test karke dry-run launch summary check karna (bina `algo_sess0` tmux launch kiye).
     - **OpenAlgo dependency & side effects:** Yeh completely read-only **nahi** hai — OpenAlgo gateway UP aur Fyers-logged-in hona zaroori hai (`MODE="OPENALGO"`), aur yeh `daily_targets.json` + `logs/pdh_pdl_cache.json` ko write/update karta hai.
     - **Expected output:** Screener output, `[SAVED] Daily targets written to ...`, aur `[DRY RUN] Would launch algo_sess0: options=True, equity=..., liq_vwap=...` (`[WARNING] Strike screener returned no sweet-spot strikes...` par fallback `config.CANDIDATE_STRIKES` use hota hai).
     - **Failure condition:** `[ABORT] OpenAlgo broker session not returning live quotes. Log in at http://127.0.0.1:5000 and retry.` (exit code `1`).
     - **Safe recovery:** Step 4–5 (OpenAlgo + Fyers login + network) verify karein aur `--dry-run` retry karein; fail rahe toh `No-Go` declare karein.

> **Go / No-Go Rule:** Agar upar ka koi bhi mandatory check fail ho, incomplete ho, ya broker state/mode/config uncertain lage toh **engines launch na karein**. Turant Project Owner ko report karein.

---

### B. Safe Engine Launch (`09:10–09:15 IST`)

Sirf jab sabhi pre-market checks pass ho jayein:

```bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate
python3 morning_launch.py --attach
```
- **Purpose:** Equity aur Options screeners run karke `daily_targets.json` aur `pdh_pdl_cache` seed karna, 5s pause ke baad enabled engines ko `algo_sess0` mein launch karna aur attach hona.
- **Expected output:** Screener logs, `[SAVED] Daily targets written to ...`, `[PACING] Waiting 5.0s...`, aur `[TMUX] Started algo_sess0:0 (options)...` (+ conditional `:1 (equity)` / `:2 (liq_vwap)`).
- **Failure condition:** `[ABORT] OpenAlgo broker session not returning live quotes...`, `[ERROR] tmux binary not found...`, ya non-zero exit.
- **Safe recovery:** OpenAlgo/Fyers login aur `tmux` availability verify karein; blind repeat launch na karein (`algo_sess0` inspect karne ke baad Section 6 ke recovery commands use karein).

**Expected `tmux` Windows:**

| Window | Window Name | Engine |
|---|---|---|
| `algo_sess0:0` | `options` | Options Momentum |
| `algo_sess0:1` | `equity` | Equity Intraday *(when watchlist non-empty)* |
| `algo_sess0:2` | `liq_vwap` | LIQ_VWAP *(when `ENABLE_LIQUIDITY_VWAP_ENGINE=TRUE`)* |

*(Note: Agar `equity` watchlist empty hone par skip ho toh `liq_vwap` index `1` par launch hota hai.)*

**Health Monitoring Check (new terminal tab mein):**
```bash
cd ~/trading-projects/option-trailing-algo
./status.sh
```
- **Purpose:** OpenAlgo gateway HTTP reachability, active `tmux` windows aur teeno engines ke aaj ke CSV/JSONL state aur P&L summary dekhna.
- **Expected output:** `OpenAlgo: UP(200) | tmux: [...] | Options: ... | Equity: ... | LiqVWAP: ...`.
- **Failure condition:** `OpenAlgo: DOWN`, missing `tmux` window, ya `Permission denied` (`bash status.sh` chalayein).
- **Safe recovery:** Affected window inspect karein (`tmux capture-pane -pt algo_sess0:<name> -S -60`); `OpenAlgo: DOWN` ho toh gateway session verify karein.

**Important Rules:**
- Duplicate engine processes launch na karein.
- Market hours mein `morning_launch.py --attach` dobara na chalayein (yeh existing `algo_sess0` ko kill/recreate kar deta hai).

---

### C. During Market Hours (`09:15–15:20 IST`, Active Strategy Square-Off Window)

> **`09:15–09:30 IST` Initial Observation & Cooldown Rule:** Options Momentum 3m bars hydrate karta hai, Cash Equity session VWAP/Freeze Box observe karta hai, aur LIQ_VWAP opening cooldown mein rehta hai. **Is `09:15–09:30 IST` window mein manual ya forced entry bilkul na karein.**

Regularly monitor karein:
- Engine health aur heartbeat (`./status.sh` + `tmux` panes)
- Data-feed freshness (`FEED_LIVE` vs `FEED_STALE` / `FEED_DEAD`)
- Open positions aur pending orders (OpenAlgo dashboard + telemetry)
- Broker/API errors aur HTTP `429` warnings
- Rate-limit cooldowns (`logs/rest_rate_limit_lock.json`)
- Position sizing aur risk limits (`capital band`, `1R headroom`, daily max loss)
- Engine-specific state transitions

**Strict Guardrail:** Engine ko force-continue karwane ke liye strategy parameters, state files (`logs/*_state.json`), ya runtime locks (`logs/rest_rate_limit_lock.json`) ko manually edit/delete **na karein**.

#### Critical Issue Response Protocol
Agar market hours mein koi critical issue aaye:
1. Logs aur current status capture karein (`./status.sh` aur `tmux capture-pane`).
2. Identify karein ki kaunsa engine affected hai (`options`, `equity`, ya `liq_vwap`).
3. Us engine ka documented recovery procedure follow karein (Section 6 / Section 8 / `docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md`).
4. Jab zaroori aur authorized ho, sirf affected process ko cleanly stop karein (poora system blindly kill na karein).
5. Unresolved risk ko turant **Project Owner** ko escalate karein.

---

### D. End-of-Day Audit & Archival (`15:20+` Preliminary & `15:30/15:40+ IST` Final Post-Close)

Sabhi engines ke configured auto-square-off (`13:30 IST` Equity / `15:15 IST` Options & LIQ_VWAP) complete hone par `15:20+ IST` mein EOD work shuru hota hai, jabki exchange regular close **NSE Equity: `15:30 IST`** aur **NSE Equity Derivatives: `15:40 IST`** par hota hai.

#### Two-Stage Collection Safety & Archive Behaviour (`collect_eod.sh` / `scripts/eod_collect.py`)
- **Safe & preserves earlier evidence (not overwriting-idempotent):** `collect_eod.sh` read-only system/tmux/file copies aur sequential read-only OpenAlgo REST checks (`analyzerstatus`, `positionbook`, `orderbook`, honoring `logs/rest_rate_limit_lock.json`) karta hai — yeh runtime engine state ya purana archive overwrite **nahi** karta.
- **Collision handling (`allocate_archive_dir()`, `scripts/eod_collect.py:L174–203`):**
  - **First run on IST date `<YYYY-MM-DD>`:** `logs/eod_archive/<YYYY-MM-DD>/` create hota hai (`archive_collision: false`).
  - **Second run on the same IST date:** Purana `<YYYY-MM-DD>/` archive **untouched preserve** rehta hai aur naya sibling directory **`logs/eod_archive/<YYYY-MM-DD>__<HHMMSS>/`** create hota hai (`archive_collision: true`, manifest warning `archive_date_collision_preserved_prior_and_created:...`; yeh warning `completeness == "COMPLETE"` ko block nahi karti).
  - **`logs/today_eod_raw.txt` update (`L1047–1055`):** Convenience file `logs/today_eod_raw.txt` har run par atomically replace hoti hai taaki latest collection ka `eod_raw.txt` dikhe.
  - **Verification rule:** Agar aap `15:20` par preliminary run aur exchange close ke baad final run karte hain, toh final checksum aur EOD report **final timestamped archive (`<YYYY-MM-DD>__<HHMMSS>/`, jo `[EOD COLLECT] ... Archive=...` mein print hota hai)** par run karein — sirf `<YYYY-MM-DD>/` dekhne par purana `15:20` preliminary snapshot check hoga.

#### Exact Two-Stage EOD Sequence

1. **Stage 1 — Preliminary Collection (`15:20+ IST`, Post-Engine-Square-Off / Pre-Exchange-Close):**
   ```bash
   cd ~/trading-projects/option-trailing-algo
   ./collect_eod.sh
   ```
   - Yeh `logs/eod_archive/<IST_DATE>/` mein **preliminary snapshot** preserve karta hai (useful rollback/audit trail agar later tmux buffer wrap ya late tick log ho).
   - **Yeh preliminary archive final nahi hai** jab tak engines aur relevant exchange segment open hain — is step par `algo_sess0` stop **na karein**.

2. **Stage 2 — Continued Monitoring While Exchange Segment Remains Open (`15:20–15:30/15:40 IST`):**
   - `./status.sh` aur `tmux capture-pane` se active windows monitor karte rahein kyunki running engines exchange close tak telemetry/CSV entries emit kar sakte hain (Equity segment `15:30 IST` tak; Equity Derivatives `15:40 IST` tak).

3. **Stage 3 — Final Broker Position / Order Reconciliation (After Applicable Exchange Closure):**
   - Relevant exchange closure ke baad (`15:40+ IST` jab Options/Derivatives active hon; `15:30+ IST` agar sirf Cash Equity active ho), OpenAlgo UI (`http://127.0.0.1:5000` -> `positionbook`, `orderbook`) aur running panes verify karein ki zero open positions aur zero pending orders hain.

4. **Stage 4 — Final Evidence Collection & Checksum Verification (After Applicable Exchange Closure):**
   - Final reconciliation ke baad dobara `./collect_eod.sh` chalayein aur terminal output mein printed `Archive=` path note karein:
   ```bash
   cd ~/trading-projects/option-trailing-algo
   ./collect_eod.sh
   ```
   - **Purpose:** `scripts/eod_collect.py` chalakar post-close final evidence archive banana (`15:20` preliminary `<IST_DATE>/` preserve rehte hue naya `logs/eod_archive/<IST_DATE>__<HHMMSS>/` banta hai, aur `logs/today_eod_raw.txt` latest post-close package par update hota hai; agar pehli baar post-close hi chalaya ho toh canonical `logs/eod_archive/<IST_DATE>/` banta hai).
   - **Expected output:** `completeness: "COMPLETE"` (jab primary telemetry, primary CSVs aur `broker_snapshot.json` verified hon) aur `VERIFIED_FLAT`.
   - **429 Cooldown / Offline Failure Condition (`NOT_VERIFIED`):** Collector `logs/rest_rate_limit_lock.json` check karke sequential read-only OpenAlgo probes (`analyzerstatus`, `positionbook`, `orderbook`) karta hai. Agar HTTP `429` cooldown active ho (`reason: "rest_429_cooldown_active"`) ya OpenAlgo API unavailable ho, toh yeh `broker_status: "NOT_VERIFIED"` aur `completeness: "PARTIAL"` mark karta hai — **yeh kabhi flat guess nahi karta.**
   - **Safe recovery:** Cooldown clear hone / OpenAlgo verify karne ke baad broker UI (`http://127.0.0.1:5000`) se manually flat state confirm karein; koi bhi preliminary ya final archive delete na karein.

   Ab `[EOD COLLECT] ... Archive=` mein print hui **final** archive directory (`FINAL_ARCHIVE`) par integrity, broker snapshot aur logs verify karein:
   ```bash
   IST_DATE=$(TZ=Asia/Kolkata date +%Y-%m-%d)
   FINAL_ARCHIVE=""
   if [ -n "${IST_DATE}" ]; then
     ls -ld "logs/eod_archive/${IST_DATE}"*/ 2>/dev/null
     FINAL_ARCHIVE=$(ls -1dt "logs/eod_archive/${IST_DATE}"*/ 2>/dev/null | head -n 1)
   fi
   if [ -n "${FINAL_ARCHIVE}" ] && [ -d "${FINAL_ARCHIVE}" ]; then
     FINAL_ARCHIVE="${FINAL_ARCHIVE%/}"
     (cd "${FINAL_ARCHIVE}" && sha256sum -c SHA256SUMS)
     cat "${FINAL_ARCHIVE}/broker_snapshot.json"
   else
     echo "ERROR: No EOD archive directory found for ${IST_DATE:-UNSET}"
   fi
   cat v3_paper_trades_log.csv
   cat equity_paper_trades_log.csv
   tail -n 30 logs/liquidity_vwap_telemetry.jsonl logs/equity_sweep_telemetry.jsonl logs/v3_telemetry.jsonl
   ```
   - **Purpose:** Final post-close archive ke checksums, OpenAlgo `broker_snapshot.json` flatness aur teeno engines ke complete CSV/telemetry logs confirm karna.
   - **Expected output:** Har archive file par `: OK`; `broker_snapshot.json` mein `"broker_status": "VERIFIED_FLAT"`, `"open_positions": []`, `"open_orders": []`.
   - **Failure condition:** Kisi file par `FAILED` checksum, `"broker_status": "NOT_VERIFIED"`, ya non-empty `open_positions`/`open_orders`.
   - **Safe recovery:** `algo_sess0` kill na karein; OpenAlgo position/order book reconcile karein aur discrepancy Project Owner ko escalate karein.

5. **Stage 5 — Final Checklist & Stop `algo_sess0` Only After Final Broker Flatness Is Verified:**
   - [ ] Applicable exchange closure (`15:30 IST` Equity / `15:40 IST` Derivatives) ke baad final collection run hui aur **final** archive (`${FINAL_ARCHIVE}`) complete hai (`manifest.json` + `SHA256SUMS` match `OK`).
   - [ ] Final `broker_snapshot.json` aur OpenAlgo UI dono mein broker state `VERIFIED_FLAT` hai (`NOT_VERIFIED` nahi, zero open positions, zero unintended pending orders).
   - [ ] Teeno engines ke results **separately** record aur verify hue hain.
   - [ ] `docs/EOD_AI_REPORT_GENERATION_PROMPT.md` se **final post-close package** (`${FINAL_ARCHIVE}/eod_raw.txt` / `logs/today_eod_raw.txt`) par consolidated + engine-wise report generate hui hai aur session clearly **`PASS` / `FAIL` / `INCOMPLETE`** mark hua hai.
   - [ ] Final broker flatness aur final checksums verify hone ke baad hi engines stop karein:
     ```bash
     tmux kill-session -t algo_sess0
     ```
     - **Important Shutdown Caveat:** `tmux kill-session -t algo_sess0` sirf engine tmux windows/processes stop karta hai — **yeh broker positions close nahi karta** aur **independent `openalgo` gateway session ko stop nahi karta** (`openalgo` tabhi stop karein jab gateway intentionally band karna ho).

> **Important:** EOD collection (`./collect_eod.sh`) complete hone ka matlab automatically yeh **nahi** hai ki forward validation complete ya `PASS` ho gayi.

---

## 4. Forward Validation Governance

- Trading baseline **`dev`** (`8c375b51cf8b0d2649d4368cde1824dc8221dab0`, Round 7 Post-Market BA Fixes merged) par fixed rahega *(Dec 8 post-market merge se pehle Dec 7 baseline `badca1cd` / `f236d35` tha)*.
- **Target:** `5–6` eligible full market sessions.
- **Authoritative Full-Session Eligibility Criteria** (`docs/EOD_AI_REPORT_GENERATION_PROMPT.md` aur `docs/SWINGPILOT_AI_HANDOFF_STATUS.md` ke mutabik):
  - **`PASS` (eligible — counts toward `5–6` target):** Sabhi safety invariants pass hon, broker state `VERIFIED_FLAT` ho (ya EOD-flattened cleanly), approved execution modes (`OPENALGO` Analyze / Paper) maintain rahe hon, koi unresolved order/exit na ho, aur required critical telemetry/archives (`completeness == "COMPLETE"`) complete hon. **Zero-trade days `PASS` hone par count hote hain.**
  - **`FAIL` (ineligible — investigate before advancing):** Koi bhi safety invariant violation, unexpected `LIVE` mode/order, unhandled engine crash, duplicate/uncontrolled order, empty-OR live trade, ya unresolved EOD exposure.
  - **`INCOMPLETE` (ineligible — does NOT count):** Critical telemetry/CSV missing, broker snapshot `NOT_VERIFIED`, ya `completeness == "PARTIAL"` required invariants verify karne se roke.
  - **Partial Baseline Rule:** **Dec 7, 2026** (`SESSION 1 — PARTIAL / BASELINE ACTIVATION`) is `5–6` full-session count mein **shamil nahi** kiya jayega.
- **Dec 8, 2026 Full Session Record:** Archive `logs/eod_archive/2026-12-08/` **`COMPLETE`** (`30/30` SHA256 `OK`), broker `VERIFIED_FLAT` (`analyze_mode: true`): Options Momentum `0T ₹0.00` (`NO_DEPTH` blocks), Cash Equity V2.1 `0T ₹0.00`, `LIQ_VWAP` `1T -₹1,044.00` (`FULL_STOP_LOSS` on `SENSEX10DEC2684300PE`, `45` false `future_timestamp` `QUOTE_WARN`s logged and post-market Round 7 fix mein resolved). Dec 8 session classification Owner / Independent Audit sign-off ke adheen hai.
- Validation period mein explicit owner approval ke bina koi strategy logic change na karein.
- Failures, missed opportunities, API errors aur incomplete telemetry ko honestly record karein.
- Chhote screening sample se strategy profitability ya permanent edge ka claim **na karein**.

---

## 5. Daily Command Card & `tmux` Beginner Guide

### Quick Command Card

| Time (IST) | Action | Command |
|---|---|---|
| `09:00–09:15` | Repo & checksum verify | `git branch --show-current`, `git rev-parse HEAD`, `sha256sum -c backups/baseline_2026-12-07_round6b/SHA256SUMS.txt` |
| `09:05` | OpenAlgo gateway check/start | `tmux has-session -t openalgo` + `curl ... http://127.0.0.1:5000/` -> `Exists+Reachable`: retain; `Missing+Reachable`: existing process inspect karein (duplicate start na karein); `Missing+DOWN` (port `5000` free confirm): `tmux new-session -d -s openalgo ... python3 app.py`; `Exists+DOWN`: logs inspect / controlled recovery; Step 5 mein Fyers login + Analyze Mode alag verify karein |
| `09:10–09:15` | Pre-launch checks | `python3 engines/liquidity_vwap/forward_test_runner.py` & `python3 morning_launch.py --dry-run` |
| `09:10–09:15` | Master launch (once) | `python3 morning_launch.py --attach` |
| `Market Hours` | Health monitoring | `./status.sh` |
| `15:20+` *(Stage 1 — Preliminary post-square-off)* | Preliminary EOD snapshot | `./collect_eod.sh` -> preliminary `logs/eod_archive/<IST_DATE>/` banta hai *(monitoring jaari rakhein; `algo_sess0` band na karein)* |
| `15:30+ / 15:40+` *(Stage 2 — After NSE close: `15:30` EQ / `15:40` F&O)* | Final reconcile, EOD & hash audit | OpenAlgo `positionbook`/`orderbook` flat verify -> `./collect_eod.sh` *(prior `<IST_DATE>/` preserve karke final `<IST_DATE>__<HHMMSS>/` banata hai aur `today_eod_raw.txt` update karta hai)* -> `FINAL_ARCHIVE` mein `sha256sum -c SHA256SUMS` & `cat broker_snapshot.json` -> AI EOD report |
| `After Final Audit` | Stop engine windows | `tmux kill-session -t algo_sess0` *(sirf final broker flatness + checksums `OK` ke baad; positions close nahi karta; `openalgo` chalta rehta hai)* |

### `tmux` Essential Shortcuts

- Do alag sessions: `openalgo` (broker gateway) aur `algo_sess0` (trading engines).
- Attach: `tmux attach -t algo_sess0`
- Windows switch: `Ctrl+B` phir `0` (`options`), `1` (`equity`), `2` (`liq_vwap`), ya `n` (next)
- Safe detach (process chalta rehta hai): `Ctrl+B` phir `D`
- Inspect pane without attaching:
  ```bash
  tmux capture-pane -pt algo_sess0:options -S -60
  tmux capture-pane -pt algo_sess0:equity -S -60
  tmux capture-pane -pt algo_sess0:liq_vwap -S -60
  ```
- Stop current window process: `Ctrl+C` (sirf tab jab intentionally us window ko rokna ho).

---

## 6. Mid-Day Recovery (Existing Engines Ko Disturb Kiye Bina)

Pehle repository root aur venv active karein (`cd ~/trading-projects/option-trailing-algo && source venv/bin/activate`):

| Situation | Command | Purpose, Expected Output & Guardrail |
|---|---|---|
| Sirf `liq_vwap` window missing hai | `python3 morning_launch.py --liq-vwap-only` | **Purpose:** Running `options`/`equity` ko touch kiye bina `liq_vwap` add karna. **Expected:** `[TMUX] Added algo_sess0 (liq_vwap)...` ya `[TMUX] Kept existing...` **Failure:** `[ERROR] tmux binary not found...` ya pane exit -> log inspect karein. |
| `algo_sess0` mein missing engine windows add karni hain | `python3 morning_launch.py --no-restart` | **Purpose:** Existing running windows ko kill kiye bina screeners run karke sirf missing windows add karna. **Expected:** `[TMUX] Kept existing...` aur missing window par `[TMUX] Added...` **Failure:** `[ABORT]` -> OpenAlgo login check karein. |
| Special manual `LIQ_VWAP` debugging (`NIFTY` paper / explicit levels) | `python3 engines/liquidity_vwap/live_runner.py --auto --pdh <PDH> --pdl <PDL> --skip-history` ya `--index NIFTY --paper` | **Normal daily startup nahi hai.** `--pdh` aur `--pdl` **ek saath** positive (`--pdh >= --pdl`) dene zaroori hain (warna CLI error). `--paper` **sirf** is `live_runner.py` invocation par lagu hota hai — OpenAlgo Analyze Mode ya baaki engines ke paper mode ka proof **nahi** hai. Pehle confirm karein ki `algo_sess0` mein duplicate `live_runner.py` nahi chal raha. |

### `09:20 IST` `--skip-history` Auto-Cache Behaviour (`live_runner.py`)
- `09:20 IST` se pehle jab PDH/PDL `logs/pdh_pdl_cache.json` ya `--pdh`/`--pdl` se load hota hai, ya jab `429` cooldown active ho, `live_runner.py` **automatically** 1-minute REST `history()` hydration skip karta hai (`[HYDRATION SKIPPED] ... aggregating 1m bars purely from live WebSocket ticks`) aur 1m bars purely live WebSocket ticks se banata hai.

Recovery ke baad hamesha verify karein (`tmux list-windows -t algo_sess0`, `tmux capture-pane -pt algo_sess0:liq_vwap -S -60`, aur `./status.sh`).

---

## 7. Rate-Limit (`broker_adapter.py`) & Analyze-Mode Guardrails

- **15s Fresh WebSocket Quote:** Healthy WebSocket stream (`is_ws_healthy()`) se `get_quote()` sabse pehle `<= 15.0s` fresh WS tick (`_try_ws_quote(..., max_age_sec=15.0)`) padhta hai — yeh path entry aur monitoring dono ke liye fresh live data deta hai aur REST call avoid karta hai.
- **`<= 30s` WebSocket Monitoring Cache vs `< 10s` Stale-Cache Fallback (Strict Distinction):**
  - **`<= 30s` WebSocket monitoring cache (`_get_cached_ws_quote(..., max_age_sec=30.0)`):** Sirf jab WebSocket connected ho aur us symbol ke WS ticks pehle aa chuke hon (`_ws_quotes`), agar `15.0s` fresh tick miss ho jaye toh **non-order monitoring (`for_order_entry=False`)** ke liye `<= 30s` purani WS cache mil sakti hai. `for_order_entry=True` par (ya `> 30s` stale hone par) yeh cache skip karke REST probe ki taraf jaata hai (sirf tab jab `allow_rest=True` aur `429` cooldown inactive ho).
  - **`< 10s` stale-cache fallback (`_get_cached_quote(..., max_age_sec=10.0)` -> `stale_cache=True`):** Yeh WebSocket path se alag last-valid REST/general quote cache hai jo **sirf `for_order_entry=False` monitoring paths** mein trigger hoti hai: (1) jab `allow_rest=False` ho, (2) jab global `60s` REST `429` cooldown (`is_rate_limited()`) active ho, ya (3) jab single REST probe fail/zero LTP de (`[QUOTE STALE FALLBACK] ... serving cached quote (<10s) for monitoring.`).
  - **Order-Entry Prohibition Preserved:** Dono caches (`<= 30s` WS monitoring cache aur `< 10s` `stale_cache=True`) **`for_order_entry=True` par kabhi return nahi hote** — naye order entry ke liye fresh validated live quote hi mandatory hai.
- WebSocket miss/stale par `get_quote()` maximum 1 REST `multiquotes` probe karta hai; failure ya `ltp <= 0` par **global 60-second REST cooldown** (`logs/rest_rate_limit_lock.json`) trigger hota hai.
- Cooldown ke dauran REST `multiquotes` aur `history` polling pause hoti hai; engines passive WebSocket updates ka wait karte hain (`[FEED PAUSED - 429 COOLDOWN]`; LIQ_VWAP `5s` pause poll cadence rakhta hai).
- Analyze / Paper mode mein `place_market_order()` validated live `ltp` se `LIMIT` order with marketable buffer (`BUY +0.2%`, `SELL -0.2%`, `0.05` tick rounding) bhejta hai; Live Mode `MARKET` order preserve karta hai.

---

## 8. Common Errors & Engine Troubleshooting

> **Safety First:** Error par pehle status aur logs inspect karein. Blind restart, duplicate launch, ya Live Mode switch na karein. Position status unclear ho toh naye orders rok dein.

- **OpenAlgo URL open nahi ho raha:** `tmux ls` aur `tmux attach -t openalgo` se Python/port error check karein; duplicate gateway launch na karein.
- **Fyers login / auth expire:** `http://127.0.0.1:5000` mein login aur Analyze Mode re-verify karein; auth clear hone tak engine healthy assume na karein.
- **`algo_sess0` session missing:** Pehle `tmux ls` check karein; confirm absence, OpenAlgo health, repo directory aur `--dry-run` verify karne ke baad hi `python3 morning_launch.py --attach` run karein.
- **Engine start hua lekin trade nahi le raha:** Entry window (`09:15–09:30` initial observation mein forced entry na karein), `daily_targets.json`, VWAP/EMA/Vol rules, trade cap, loss kill-switch ya `DAILY_HALT` check karein. Filters bypass na karein.
- **`[FEED PAUSED - 429 COOLDOWN]`:** Crash nahi hai; 60s cooldown poora hone dein aur fresh WebSocket ticks resume hone ka wait karein.
- **`ltp <= 0` / stale quote:** Entry rok dein, OpenAlgo/Fyers connection check karein, fresh quote ka wait karein (`< 10s` stale cache order entry ke liye kabhi force na karein).
- **`morning_launch.py --attach` galti se dobara chal gaya (Duplicate-Launch Investigation):**
  1. `tmux ls` aur `tmux list-windows -t algo_sess0` verify karein.
  2. Duplicate processes check karein (`ps aux | grep -E "options_momentum|equity_intraday|live_runner"`).
  3. `./status.sh` aur logs mein duplicate activity inspect karein.
  4. OpenAlgo `positionbook` aur `orderbook` verify karein; jab tak positions aur duplicate status clear na ho, koi naya launch ya order na chalayein. Future recovery mein `--no-restart` ya `--liq-vwap-only` use karein.
- **`status.sh` permission issue:** `ls -l status.sh` dekhein aur `bash status.sh` chalayein; file missing ho toh repository branch check karein.
- **CSV/JSONL missing:** `pwd`, `ls -l logs/` aur engine ne us din event/trade generate kiya tha ya nahi verify karein.
- **Daily loss limit / kill-switch (`DAILY_HALT` / `-₹1,200` Options & LIQ_VWAP / `-₹800` Equity):** Kill-switch bypass ya state reset karke same-day restart na karein.
- **EOD par open position dikh rahi hai:** Entries stop karein, OpenAlgo aur broker position/order book reconcile karein; **yaad rakhein `tmux kill-session` positions close nahi karta** — broker-side flat confirm hone ke baad hi normal shutdown complete samjhein.

---

## 9. Shadow Observer -- Separate Isolated Operating Procedure

Shadow Observer P1 (`EOD-to-Morning Volatility Context`) ek **independent offline research component** hai — trading system se bilkul alag.

- **Feature branch:** `feature/shadow-observer-p1`
- **Current committed P1 checkpoint:** `3504fb80351cb9481beb3a4fe5986f6b4b3edbda` *(parent `1b70436ea0f0ae31ff98bb5ddf13f627b2c5d4e1`, isolated worktree `~/trading-projects/option-trailing-algo-p1`)*
- **Validation Scope Status:** P1 offline implementation complete (`32/32` P1 tests & `128/128` worktree regression passing offline); **`REAL_MARKET_VALIDATION_PENDING`**, thresholds **`PROVISIONAL_REQUIRES_10_SESSION_CALIBRATION`**.
- **Current Approved Scope Guardrails:**
  - Sirf controlled static JSON / manual CSV fixtures ke saath **offline testing & replay** approved hai (`15:30 IST` ke baad, trading aur EOD complete hone par).
  - **Zero** live API capture ya broker polling (`allow_live_api=False`).
  - **Zero** order placement ya simulated trading.
  - Trading `logs/`, `engines/`, `backups/`, `config.py` ya `broker_adapter.py` mein **zero** changes.
  - `dev` mein **zero** merge ya cherry-pick.

### Approved Offline & Manual CSV/JSON Workflow (`15:30+ IST`)

Sabse pehle isolated P1 worktree aur trading repo ki `venv` interpreter path use karke supported CLI flags confirm karein:
```bash
cd ~/trading-projects/option-trailing-algo-p1
../option-trailing-algo/venv/bin/python -m shadow_observer.controller --help
../option-trailing-algo/venv/bin/python -m shadow_observer.manual_input --help
```
- **Supported `controller` flags:** `--fixture-dir`, `--eod-date`, `--morning-date`, `--data-root`, `--instrument {ALL,NIFTY,SENSEX}`, `--validate-only`, aur `--format {json,text,both}`. Unsupported live flags add na karein aur production clock behaviour modify na karein.
- **Expected output:** Usage help text (`exit 0`). Note: `-m shadow_observer.controller` run karne par `<frozen runpy>:128: RuntimeWarning` print hota hai — yeh benign package-import warning hai, error nahi.
- **Manual CSV-to-JSON Workflow (`docs/SHADOW_OBSERVER_MANUAL_DATA_TEMPLATE.md`):**
  1. `--init-templates --out-dir /tmp/shadow_templates --instrument NIFTY --eod-date <EOD_DATE> --morning-date <MORNING_DATE>` se blank CSV templates generate karein.
  2. Trader raw OHLC / optional bars / India VIX / ATM IV fill karein (blank fields ko `None` preserve kiya jata hai).
  3. `--convert --fixture-dir /tmp/shadow_fixtures --eod-csv ... --morning-csv ...` se StaticFixture JSONs banayein (provenance `"manual-data-based"` tag hoti hai).
  4. `--validate-only` run karke schema, OHLCV, bar-interval gaps, aur expiry/DTE check karein (no snapshot writes).
  5. Note: Sirf mandatory EOD/Morning OHLC (`R1` + `R3`) dene par result **`evidence_status="LIMITED_EVIDENCE"`** tag hota hai aur **`confidence` `"LOW"` par cap** hota hai (full 5-family observation ke equivalent **nahi** hai).
- **Failure condition & safe recovery:** `RuntimeError` (`allow_live_api=True`) ya `ValueError` (agar `--data-root` trading `logs/`/`engines/`/`backups/` se overlap kare) aaye toh alag isolated `--data-root` (jaise `/tmp/shadow_p1_out`) use karein.

- **Test A -- Controlled Fixture Replay (Simulated `09:20–09:30 IST` Window):**
  - **Purpose:** Python mein `StaticFixtureProvider` + `ShadowObserverController` ke saath `reference_now_ist` ko intended `09:20–09:30 IST` window mein inject karke full calculation aur classification verify karna (`allow_live_api=False` par).
  - **Expected output:** `HIGH VOLATILITY`, `NORMAL VOLATILITY`, aur `LOW VOLATILITY` outputs with `rule_trace`, `5` distinct evidence families (`family_votes`), gap/RV/VIX/IV deltas, aur fail-closed invalid/missing-data rejections; outputs separate `--data-root` mein save hote hain.
  - Resulting outputs ko clearly **synthetic / static fixture results** label karein (manual CSV fixtures milein toh unhe **manual-data-based** label karein).

- **Test B -- CLI Stale-Data Protection (`15:30+ IST` Wall-Clock Check):**
  - **Purpose:** `15:30 IST` ke baad normal wall-clock CLI run karke verify karna ki live wall-clock freshness guard stale morning snapshots ko reject karta hai:
    ```bash
    cd ~/trading-projects/option-trailing-algo-p1
    ../option-trailing-algo/venv/bin/python -m shadow_observer.controller \
      --fixture-dir <FIXTURE_DIR> --eod-date <EOD_DATE> --morning-date <MORNING_DATE> --data-root <ISOLATED_OUT_DIR>
    ```
  - **Paired EOD Fixture Requirement:** `<FIXTURE_DIR>/eod/` mein `--eod-date` ke liye valid paired EOD JSON (`<INSTRUMENT>_<EOD_DATE>.json`) aur `<FIXTURE_DIR>/morning/` mein `--morning-date` (`09:20–09:30 IST`) morning JSON **dono** maujood hone chahiye — warna validation `STALE_DATA` test karne se pehle hi `MISSING_EOD_SNAPSHOT` par fail ho jayega.
  - **Expected output:** Benign `<frozen runpy>` `RuntimeWarning` + JSON `session_report` jisme morning validation `status_code="STALE_DATA"` aur classification `regime="INSUFFICIENT DATA"` ho (`exit 0`).
  - **Failure condition & safe recovery:** Agar `MISSING_EOD_SNAPSHOT` ya path error aaye toh `<FIXTURE_DIR>/eod/` filenames aur alag `--data-root` check karein; wall-clock freshness bypass karne ke liye `controller.py` modify na karein.

---

## 10. Development & Code-Change Governance

Har approved change strict sequence follow karega:

`BUILD -> INDEPENDENT REVIEW -> OWNER APPROVAL -> CONTROLLED EXECUTION`

**Developer Responsibilities:**
1. Pehle approved scope confirm karein.
2. Appropriate **isolated feature branch / worktree** mein kaam karein.
3. **`dev` baseline ko intact preserve karein**.
4. Unrelated refactoring avoid karein.
5. Targeted regression tests add karein.
6. WSL Python 3.12.3 virtual environment (`venv/bin/python`) mein relevant tests run karein.
7. Changed files, commit hash, aur actual observed test evidence report karein.
8. Operational behaviour change hone par documentation update karein.

**Strict Prohibitions (Never Do Without Explicit Owner Approval):**
- Existing work reset, clean, or overwrite na karein.
- Runtime `logs/` ya state files delete/clean na karein.
- Protected risk ya execution logic change na karein.
- `dev` mein merge ya cherry-pick na karein.
- Unapproved engine launch ya naya broker/API activity initiate na karein.

---

## 11. LIVE Trading Safety Prerequisites (NOT APPROVED)

**LIVE trading abhi NOT APPROVED hai.** Future LIVE approval se pehle yeh sab separately establish aur independently verify hona zaroori hai:
1. Broker-side protective stop-loss integration.
2. Exchange order matching aur partial-fill handling.
3. Order-state reconciliation.
4. Recovery aur internet-outage behaviour.
5. Risk-limit aur kill-switch validation.
6. Independent end-to-end evidence.

> **Paper-trading success akele LIVE trading approval ke liye sufficient nahi hai.**

---

## 12. Documentation Maintenance & Required Handover Report

### Documentation Ownership Map
- `docs/DAILY_OPERATIONS_GUIDE_HINGLISH.md` -- Daily operator instructions (Pre-market, Launch, Monitoring, Recovery, EOD, P1 Offline Ops, Governance).
- `docs/FUNCTIONAL_SPEC.md` -- System ko kya karna chahiye, strategy aur risk rules *(update jab strategy/risk rules change hon)*.
- `docs/TECHNICAL_SPEC.md` -- Modules, schemas, state handling, interfaces aur commands *(update jab implementation interfaces/schemas/commands change hon)*.
- Shadow Observer Docs (`docs/SHADOW_OBSERVER_*.md` on `feature/shadow-observer-p1`) -- Separate architecture, data dictionary, spec, tests aur limitations.

### Required Developer Handover Report (8 Mandatory Items)
Har development ya operational task ke end par report mein yeh 8 points shamil karein (kisi bhi action ko bina verified evidence complete na batayein):
1. What was done.
2. Files changed.
3. Branch and commit hash.
4. Tests executed and exact results.
5. Runtime or broker evidence (where applicable).
6. Known limitations and unresolved issues.
7. Safety impact.
8. Explicit approval required for the next action.
