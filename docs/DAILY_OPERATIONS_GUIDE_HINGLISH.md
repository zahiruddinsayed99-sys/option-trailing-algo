# SwingPilot -- Daily Operations Guide V2 (Hinglish)

> **Purpose:** Beginner traders aur developers ke liye daily pre-market checks, safe launch, market-hours monitoring, troubleshooting, EOD audit, isolated Shadow Observer testing aur development governance ka practical operating manual.
>
> **Project:** `option-trailing-algo`  
> **Effective baseline:** `dev` at `badca1cd20084f8b7ed68b7061d1169017dd7892`  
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
| EOD Evidence Collector | `collect_eod.sh` (`scripts/eod_collect.py`) | Read-only daily archive, immutable `SHA256SUMS`, `broker_snapshot.json` aur raw AI bundle banata hai. |
| Disconnect & 429 Recovery Guide | `docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md` | Internet outage aur broker 429 cooldown recovery steps. |
| EOD AI Report Prompt | `docs/EOD_AI_REPORT_GENERATION_PROMPT.md` | 4 structured daily validation reports generate karne ka prompt. |
| Shadow Observer P1 *(Isolated Research)* | Branch `feature/shadow-observer-p1` (separate worktree) | EOD-to-morning volatility research tool; zero trading capability, zero live API polling, `dev` se completely alag. |

### Verified Engine Matrix

| Engine | `tmux` Window | Capital / Sizing (`config.py`) | Key Session Windows (IST) | Daily Limits & Kill-Switches | Trade / Telemetry Logs |
|---|---|---|---|---|---|
| **Options Momentum V4.0** | `algo_sess0:0` (`options`) | 1 lot (`₹4,000–₹5,500/lot` re-checked at order trigger; `₹1,500–₹2,500` if `IS_EXPIRY_DAY=TRUE`); `SENSEX=20` (Dec 2026) / `25` (`>= 2027-01-01`), `NIFTY=65`; `MIN_DTE=2` | **09:15–09:30** Observe & hydrate 3m<br>**09:30–11:00** `1.3x` Vol<br>**11:00–13:30** `0.95x` Vol (`OPTIONS_ENABLE_MIDDAY_REASSESSMENT=FALSE`)<br>**15:15** MIS square-off | Max `3` trades/day; Max `25%` SL cap; `-₹1,200` daily loss cap + pre-trade 1R headroom guard | `v3_paper_trades_log.csv`<br>`logs/v3_telemetry.jsonl` |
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
   Expected output: `dev` aur `badca1cd20084f8b7ed68b7061d1169017dd7892`.

2. **Verify protected Round 6B checksums:**
   ```bash
   sha256sum -c backups/baseline_2026-12-07_round6b/SHA256SUMS.txt
   ```
   Expected output: har listed file par `OK`.

3. **Check unexpected code changes:**
   ```bash
   git status --short
   ```
   Confirm karein ki `engines/`, `broker_adapter.py`, `config.py`, ya `morning_launch.py` mein koi unexpected code change nahi hai. Existing `.gitignore` ya runtime `logs/` files ko bina approval ke overwrite, reset ya clean **na karein**.

4. **Boot OpenAlgo Gateway aur Fyers connectivity verify karein (`09:05 IST`):**
   ```bash
   date
   tmux kill-session -t openalgo 2>/dev/null || true
   tmux new-session -d -s openalgo -c ~/trading-projects/openalgo "source venv/bin/activate && python3 app.py; exec bash"
   tmux attach -t openalgo
   ```
   Terminal mein `Running on http://127.0.0.1:5000` dekhein, `Ctrl+B` phir `D` dabakar safely detach karein (session stop na karein).  
   *(Caution: agar gateway pehle se healthy chal raha hai toh unnecessary `tmux kill-session -t openalgo` na chalayein.)*

5. **Confirm Analyze / Paper mode:**  
   Browser mein `http://127.0.0.1:5000` kholein, Fyers login successful confirm karein, aur verify karein ki **Analyze Mode** active hai (`config.py` mein `MODE="OPENALGO"` Analyze Mode ke through paper routing karta hai; `LIQUIDITY_VWAP_PAPER_MODE` aur `EQUITY_PAPER_MODE` defaults `TRUE` rahein).

6. **Confirm broker state completely flat hai:**  
   OpenAlgo dashboard (`positionbook` aur `orderbook`) mein check karein:
   - **Zero** open positions
   - **Zero** pending/open orders

7. **Verify configuration (`config.py` aur environment variables):**
   - `ENABLE_LIQUIDITY_VWAP_ENGINE=TRUE`
   - `MIN_DTE=2`
   - `AUTO_INDEX_ROTATION=TRUE`
   - `OPTIONS_ENABLE_MIDDAY_REASSESSMENT=FALSE`
   - `EQUITY_DIRECTION=BOTH`
   - `IS_EXPIRY_DAY`: verify karein ki yeh actual selected instrument aur contract expiry se match karta ho (bina Project Owner approval ke koi unapproved override na lagayein).

8. **Run pre-launch verification checks:**
   ```bash
   cd ~/trading-projects/option-trailing-algo
   source venv/bin/activate
   python3 engines/liquidity_vwap/forward_test_runner.py
   python3 morning_launch.py --dry-run
   ```

> **Go / No-Go Rule:** Agar upar ka koi bhi mandatory check fail ho, incomplete ho, ya broker state/mode/config uncertain lage toh **engines launch na karein**. Turant Project Owner ko report karein.

---

### B. Safe Engine Launch (`09:10–09:15 IST`)

Sirf jab sabhi pre-market checks pass ho jayein:

```bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate
python3 morning_launch.py --attach
```

Ye command Equity screener (30-stock batched `multiquotes`) chalati hai, 1.5s pause ke baad Options Momentum screener (spot + 12-strike batched `multiquotes`) chalati hai, `daily_targets.json` save karti hai, 5s pause ke baad enabled engines launch karti hai aur `algo_sess0` se attach karti hai.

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

**Important Rules:**
- Duplicate engine processes launch na karein.
- Market hours mein `morning_launch.py --attach` dobara na chalayein (yeh existing `algo_sess0` ko kill/recreate kar deta hai).

---

### C. During Market Hours (`09:15–15:20 IST`)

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

### D. End-of-Day Audit & Archival (`15:20+ IST`, After Market Closure)

Sabhi engines ke square-off (`13:30` Equity / `15:15` Options & LIQ_VWAP) aur EOD handover complete hone ke baad, `algo_sess0` stop karne se **pehle**:

```bash
cd ~/trading-projects/option-trailing-algo
./collect_eod.sh
```

Verify karein:
```bash
(cd logs/eod_archive/$(date +%Y-%m-%d) && sha256sum -c SHA256SUMS)
cat v3_paper_trades_log.csv
cat equity_paper_trades_log.csv
tail -n 30 logs/liquidity_vwap_telemetry.jsonl logs/equity_sweep_telemetry.jsonl logs/v3_telemetry.jsonl
```

Checklist before closing `algo_sess0`:
- [ ] EOD archive (`logs/eod_archive/<YYYY-MM-DD>/`) successfully complete hua (`manifest.json` + `SHA256SUMS` match `OK`).
- [ ] `broker_snapshot.json` aur OpenAlgo UI dono mein broker state `VERIFIED_FLAT` hai (zero open positions, zero unintended pending orders).
- [ ] Teeno engines ke results **separately** record aur verify hue hain.
- [ ] `docs/EOD_AI_REPORT_GENERATION_PROMPT.md` se consolidated + engine-wise report generate hui hai aur session clearly **`PASS` / `FAIL` / `INCOMPLETE`** mark hua hai.
- [ ] Zero open exposure confirm hone ke baad hi engines stop karein:
  ```bash
  tmux kill-session -t algo_sess0
  ```

> **Important:** EOD collection (`./collect_eod.sh`) complete hone ka matlab automatically yeh **nahi** hai ki forward validation complete ya `PASS` ho gayi.

---

## 4. Forward Validation Governance

- Trading baseline **`dev`** (`badca1cd20084f8b7ed68b7061d1169017dd7892`) par fixed rahega.
- **Dec 7, 2026** sirf partial/baseline activation session tha — isse full-session count mein **shamil nahi** kiya jayega.
- **Dec 8, 2026** **Full Session 1** tabhi count hoga jab saari existing full-session eligibility criteria satisfy hon.
- **Target:** `5–6` eligible full market sessions.
- Validation period mein explicit owner approval ke bina koi strategy logic change na karein.
- Failures, missed opportunities, API errors aur incomplete telemetry ko honestly record karein.
- Chhote screening sample se strategy profitability ya permanent edge ka claim **na karein**.

---

## 5. Daily Command Card & `tmux` Beginner Guide

### Quick Command Card

| Time (IST) | Action | Command |
|---|---|---|
| `09:00–09:15` | Repo & checksum verify | `git branch --show-current`, `git rev-parse HEAD`, `sha256sum -c backups/baseline_2026-12-07_round6b/SHA256SUMS.txt` |
| `09:05` | OpenAlgo gateway start/check | `tmux new-session -d -s openalgo ... python3 app.py` -> verify `http://127.0.0.1:5000` + Fyers login + Analyze Mode |
| `09:10–09:15` | Pre-launch checks | `python3 engines/liquidity_vwap/forward_test_runner.py` & `python3 morning_launch.py --dry-run` |
| `09:10–09:15` | Master launch (once) | `python3 morning_launch.py --attach` |
| `Market Hours` | Health monitoring | `./status.sh` |
| `15:20+` | EOD collect & hash audit | `./collect_eod.sh` -> `(cd logs/eod_archive/$(date +%Y-%m-%d) && sha256sum -c SHA256SUMS)` |
| `After Audit` | Stop engine windows | `tmux kill-session -t algo_sess0` |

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

| Situation | Command | Kya Karta Hai |
|---|---|---|
| Sirf `liq_vwap` window missing hai | `python3 morning_launch.py --liq-vwap-only` | Running `options`/`equity` ko touch kiye bina sirf `liq_vwap` add/start karta hai. |
| `algo_sess0` mein missing engine windows add karni hain | `python3 morning_launch.py --no-restart` | Existing running windows ko kill kiye bina missing windows add karta hai. |
| Special manual `LIQ_VWAP` debugging (`NIFTY` paper / explicit PDH-PDL) | `python3 engines/liquidity_vwap/live_runner.py --auto --pdh <PDH> --pdl <PDL> --skip-history` ya `--index NIFTY --paper` | **Normal daily startup nahi hai.** Pehle confirm karein ki `algo_sess0` mein duplicate `live_runner.py` process nahi chal raha. |

Recovery ke baad `tmux list-windows -t algo_sess0`, `tmux capture-pane -pt algo_sess0:liq_vwap -S -60`, aur `./status.sh` verify karein.

---

## 7. Rate-Limit (`broker_adapter.py`) & Analyze-Mode Guardrails

- Primary live quotes OpenAlgo WebSocket cache se padhe jaate hain.
- Cache miss / stale par `get_quote()` max 1 REST `multiquotes` probe karta hai; failure ya `ltp <= 0` par **global 60-second REST cooldown** (`logs/rest_rate_limit_lock.json`) trigger hota hai.
- Cooldown ke dauran saare engines passive WebSocket updates ka wait karte hain (`[FEED PAUSED - 429 COOLDOWN]`) — blind restarts ya REST polling nahi karte, aur stale quote par entry kabhi nahi karte.
- Analyze / Paper mode mein `place_market_order()` `LIMIT` order with marketable buffer (`BUY +0.2%`, `SELL -0.2%`, `0.05` tick rounding) bhejta hai; Live Mode `MARKET` order preserve karta hai.

---

## 8. Common Errors & Engine Troubleshooting

> **Safety First:** Error par pehle status aur logs inspect karein. Blind restart, duplicate launch, ya Live Mode switch na karein. Position status unclear ho toh naye orders rok dein.

- **OpenAlgo URL open nahi ho raha:** `tmux ls` aur `tmux attach -t openalgo` se Python/port error check karein; duplicate gateway launch na karein.
- **Fyers login / auth expire:** `http://127.0.0.1:5000` mein login aur Analyze Mode re-verify karein; auth clear hone tak engine healthy assume na karein.
- **`algo_sess0` session missing:** Gateway health, directory (`option-trailing-algo`), venv aur dry-run check karne ke baad `python3 morning_launch.py --attach` run karein.
- **Engine start hua lekin trade nahi le raha:** Entry window, `daily_targets.json`, VWAP/EMA/Vol rules, trade cap, loss kill-switch ya `DAILY_HALT` check karein. Filters bypass na karein.
- **`[FEED PAUSED - 429 COOLDOWN]`:** Crash nahi hai; 60s cooldown poora hone dein aur fresh WebSocket ticks resume hone ka wait karein.
- **`ltp <= 0` / stale quote:** Entry rok dein, OpenAlgo/Fyers connection check karein, fresh quote ka wait karein.
- **`morning_launch.py --attach` galti se dobara chal gaya:** `tmux list-windows -t algo_sess0`, `./status.sh`, aur OpenAlgo `positionbook`/`orderbook` check karke duplicate orders/exposure verify karein.
- **`status.sh` permission issue:** `bash status.sh` run karein aur file presence/branch check karein.
- **CSV/JSONL missing:** `pwd`, `ls -l logs/` aur engine ne us din event/trade generate kiya tha ya nahi verify karein.
- **Daily loss limit / kill-switch (`DAILY_HALT` / `-₹1,200` Options & LIQ_VWAP / `-₹800` Equity):** Kill-switch bypass ya state reset karke same-day restart na karein.
- **EOD par open position dikh rahi hai:** Entries stop karein, OpenAlgo + broker position/order book reconcile karein, aur broker-side flat confirm hone ke baad hi shutdown complete samjhein.

---

## 9. Shadow Observer -- Separate Isolated Operating Procedure

Shadow Observer P1 (`EOD-to-Morning Volatility Context`) ek **independent offline research component** hai — trading system se bilkul alag.

- **Feature branch:** `feature/shadow-observer-p1`
- **Current reviewed development commit:** `1b70436ea0f0ae31ff98bb5ddf13f627b2c5d4e1` (isolated worktree `option-trailing-algo-p1`)
- **Current Approved Scope Guardrails:**
  - Sirf controlled fixtures ke saath **offline functional testing** approved hai.
  - **Zero** live API capture ya broker polling (`allow_live_api=False`).
  - **Zero** order placement ya simulated trading.
  - Trading `logs/`, `engines/`, `backups/`, `config.py` ya `broker_adapter.py` mein **zero** changes.
  - `dev` mein **zero** merge ya cherry-pick.

### Approved Offline Test Procedure (Run Only After Market & EOD Work — Preferably After `15:30 IST`)

Sabse pehle isolated P1 worktree mein supported CLI flags confirm karein:
```bash
python -m shadow_observer.controller --help
```
Supported CLI arguments sirf chaar hain: `--fixture-dir`, `--eod-date`, `--morning-date`, aur `--data-root`. Unsupported live flags add na karein aur production clock behaviour modify na karein. Saare outputs `logs/`, `engines/` aur `backups/` ke bahar ek separate `--data-root` output directory mein rakhein.

- **Test A -- Controlled Fixture Replay (Simulated `09:20–09:30 IST` Window):**
  - Python mein `StaticFixtureProvider` use karein aur `reference_now_ist` intended `09:20–09:30 IST` window mein inject karein.
  - `HIGH VOLATILITY`, `NORMAL VOLATILITY`, aur `LOW VOLATILITY` classifications verify karein.
  - Calculations (gap %, RV %, RV ratio, India VIX delta, ATM IV expansion/contraction), `rule_trace`, `5` distinct evidence families (`family_votes`), aur fail-closed invalid/missing-data cases check karein.
  - Resulting outputs ko clearly **synthetic / static fixture results** label karein (manual CSV fixtures milein toh unhe **manual-data-based** label karein).

- **Test B -- CLI Stale-Data Protection (`15:30+ IST` Wall-Clock Check):**
  - `15:30 IST` ke baad normal CLI (`python -m shadow_observer.controller --fixture-dir ... --eod-date ... --morning-date ... --data-root ...`) run karein.
  - Confirm karein ki wall-clock IST freshness guard (`max_morning_staleness_sec = 300s`) stale morning fixture data ko fail-closed reject karta hai aur output `STALE_DATA` $\rightarrow$ **`INSUFFICIENT DATA`** aata hai.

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
