# SwingPilot -- Daily Operations Guide (Hinglish)

> **Purpose:** Beginner traders ke liye daily startup, engine selection,
> monitoring, recovery aur end-of-day audit ka practical runbook.
>
> **Project:** `option-trailing-algo`\
> **Branch:** `dev` (`feat/phase2-engine-alignment` merged)\
> **Timezone:** IST\
> **Operating mode:** Paper / Analyze Mode unless explicitly validated
> and authorized for live trading.

------------------------------------------------------------------------

## 1. System ko samjhein: kaun kya karta hai?

Is setup mein ek supporting gateway aur teen trading engines hain.

  -----------------------------------------------------------------------------------------
  Component               Script / Service                          Kaam
  ----------------------- ----------------------------------------- -----------------------
  OpenAlgo Gateway        `~/trading-projects/openalgo`             Fyers/broker
                                                                    connectivity,
                                                                    market-data access aur
                                                                    order routing gateway

  Engine 1 -- Options     `engines/options_momentum/engine.py`      Options momentum setup:
  Momentum V4.0                                                     VWAP + 9/21 EMA +
                                                                    volume confirmation

  Engine 2 -- Cash Equity `engines/equity_intraday/engine.py`       Selected Sensex-30
  Liquidity Sweep V2.1                                              stocks mein intraday
                                                                    liquidity sweep setups

  Engine 3 -- Liquidity   `engines/liquidity_vwap/live_runner.py`   PDH/PDL liquidity
  Sweep + VWAP                                                      sweep, reclaim aur
                                                                    VWAP-based setups

  Master Launcher         `morning_launch.py`                       Screeners run karta
                                                                    hai, daily targets
                                                                    banata hai aur enabled
                                                                    engines launch karta
                                                                    hai

  Health Check            `status.sh`                               Running
                                                                    services/engines ki
                                                                    status checking

  EOD Evidence Collector  `collect_eod.sh`                          Read-only daily raw
                          (`scripts/eod_collect.py`)                bundle, immutable
                                                                    archive aur SHA256
                                                                    snapshot banata hai

  EOD AI Prompt           `docs/EOD_AI_REPORT_GENERATION_PROMPT.md` 4 structured daily
                                                                    validation reports
                                                                    generate karne ka
                                                                    prompt

  Disconnect Recovery     `docs/INTERNET_DISCONNECT_RECOVERY_GUIDE_HINGLISH.md` Internet outage aur
                                                                    429 cooldown recovery
                                                                    checklist
  -----------------------------------------------------------------------------------------

**Important:** OpenAlgo khud trading strategy engine nahi hai. Ye
broker/gateway layer hai. Trading logic teen alag engines mein hai.

## 2. Engine matrix -- kis engine ko kab chalna hai?

  ---------------------------------------------------------------------------------------------------------------------------------------------
  Engine      tmux session/window     Capital / sizing (documented)      Entry /        Daily limits /  Log
                                                                         session window safeguards      
                                                                         (IST)                          
  ----------- ----------------------- ---------------------------------- -------------- --------------- ---------------------------------------
  Options     `algo_sess0:options`    1 lot; ₹4,000--₹5,500 per lot     09:15--09:30   Max 3           `v3_paper_trades_log.csv`
  Momentum                            (re-checked at order trigger);     observe and    trades/day; max `logs/v3_telemetry.jsonl`
  V4.0                                expiry day par ₹1,500--₹2,500;     hydrate 3m     25% SL cap;     
                                      SENSEX 20 (Dec 26) / 25 (>=Jan27), data;          -₹1,200 daily   
                                      NIFTY 65; `MIN_DTE=2`              09:30--11:00   cap + pre-trade 
                                                                         (1.3x Vol) /   1R headroom     
                                                                         11:00--13:30   guard           
                                                                         (0.95x Vol)                    
                                                                         + Close>Open;                  
                                                                         15:15 squareoff                

  Cash Equity `algo_sess0:equity`     Up to ₹25,000 MIS notional; ₹400   09:15--10:15   Max 2           `equity_paper_trades_log.csv`
  Liquidity                           fixed risk/trade; SL up to 0.8%;   OR observe &   trades/day; max `logs/equity_sweep_telemetry.jsonl`
  Sweep V2.1                          regime-agnostic top 4 Sensex-30    VWAP hydrate;  1 open          
                                      stocks (`NSE`,                     10:15--13:15   position; -₹800 
                                      `EQUITY_DIRECTION="BOTH"`)         OR lock &      daily cap; 4-state
                                                                         bi-dir sweep/  dead-feed       
                                                                         reclaim;       verified exit   
                                                                         13:30 hard                     
                                                                         flatten / MIS                  
                                                                         square-off                     

  Liquidity   `algo_sess0:liq_vwap`   Strictly 1 lot closest-to-ATM in   09:15--09:30   Max 3           `logs/liquidity_vwap_telemetry.jsonl`
  Sweep +                             ₹4,000--₹5,500/lot; SENSEX 20/25,  opening        trades/day; 2   
  VWAP                                NIFTY 65; `MIN_DTE=2`; paper mode  cooldown;      full SLs or     
                                      default documented as              09:30--11:30   -₹1,200 daily   
                                      `LIQUIDITY_VWAP_PAPER_MODE=True`   PDH/PDL;       cap -> `DAILY_HALT`;
                                                                         09:30--13:30   +1.5R BE; 3R    
                                                                         5-bar fractal  target; 30s WS  
                                                                         marking;       watchdog        
                                                                         13:30--14:45                   
                                                                         FSH/FSL (5 or                  
                                                                         6-7 bars >=0.05%)              
                                                                         + Option VWAP;                 
                                                                         15:15 squareoff                
  ---------------------------------------------------------------------------------------------------------------------------------------------

**Engine selection:** - Sirf options strategy test karni hai:
launcher/configuration mein sirf Options engine enabled rakhein. - Cash
equity bhi test karni hai: `morning_launch.py` regime-agnostic Top-4
watchlist non-empty hone par Equity engine auto-launch karta hai. -
Liquidity strategy test karni hai: `ENABLE_LIQUIDITY_VWAP_ENGINE` setting
check karein. - Teeno strategies ka paper forward test karna hai:
OpenAlgo ke baad master launcher use karein, phir confirm karein ki
expected windows start hue.

**Note:** Engine ka enabled hona aur us din trade milna alag baatein
hain. Valid setup na ho toh no trade normal outcome hai.

------------------------------------------------------------------------

## 3. Daily operating schedule

### Step 1 -- 09:05 AM: OpenAlgo Gateway start karein

WSL/Ubuntu terminal open karein:

``` bash
date
tmux kill-session -t openalgo 2>/dev/null || true
tmux new-session -d -s openalgo -c ~/trading-projects/openalgo "source venv/bin/activate && python3 app.py; exec bash"
tmux attach -t openalgo
```

Terminal mein ye message confirm karein:

``` text
Running on http://127.0.0.1:5000
```

Uske baad browser mein open karein:

``` text
http://127.0.0.1:5000
```

Checklist: 1. Fyers login successful ho. 2. Paper trading ke liye
**Analyze Mode** selected ho. 3. Mode aur account state ko browser mein
dobara verify karein. 4. OpenAlgo terminal se safely detach karein:
`Ctrl+B`, phir `D`.

**Caution:** `tmux kill-session -t openalgo` existing OpenAlgo session
ko terminate karta hai. Is startup command ko tabhi use karein jab aap
jaan-boojhkar gateway restart kar rahe hon. Agar gateway pehle se
healthy chal raha hai, unnecessary restart na karein.

### Step 2 -- 09:10--09:15 AM: Pre-flight checks

Code changes ke baad ya optional pre-flight validation ke liye:

``` bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate

python3 engines/liquidity_vwap/forward_test_runner.py
python3 morning_launch.py --dry-run
```

Dry-run ka output review karein. Agar error aaye toh usko samjhe bina
live/paper launch aage na badhayein.

### Step 3 -- 09:10--09:15 AM: Master launch

Daily normal launch ke liye:

``` bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate
python3 morning_launch.py --attach
```

Ye master launcher documented sequence ke mutabik: 1. Equity screener
run karta hai (batched 30-stock multiquotes call). 2. 1.5-second pause
ke baad Options Momentum screener run karta hai (index spot + batched
12-strike multiquotes call). 3. `daily_targets.json` write karta hai. 4.
5-second pause ke baad enabled engines ko `algo_sess0` mein 2-second
stagger ke saath launch karta hai. 5. `--attach` ke kaaran terminal tmux
session se attach hota hai.

**Important:** `morning_launch.py --attach` ko mid-day dobara mat
chalayein. Document ke mutabik ye existing `algo_sess0` ko kill/recreate
kar sakta hai. Mid-day recovery ke liye Section 8 ke safer commands use
karein.

### Step 4 -- 09:15--09:30 AM: Initial observation

-   Options Momentum: 3-minute data hydrate/observe karta hai.
-   Cash Equity: session VWAP hydrate karta hai; apne Freeze Box period
    ka wait karta hai.
-   Liquidity Sweep: opening cooldown follow karta hai.

Is observation period mein forced entry na karein. Engine ke setup aur
entry window ka wait karein.

### Step 5 -- Market hours: Engine entry windows

  -----------------------------------------------------------------------
  Engine                              Documented entry window
  ----------------------------------- -----------------------------------
  Options Momentum                    09:30--13:30

  Cash Equity Liquidity Sweep V2.1    10:15--13:15 (hard flatten 13:30)

  Liquidity Sweep + VWAP              PDH/PDL sweep phase 09:30--11:30;
                                      fresh swing sweep phase
                                      13:30--14:45
  -----------------------------------------------------------------------

Ye strategy windows hain, guaranteed trade signals nahi. Engine ke logs
aur configured risk controls monitor karte rahein.

### Step 6 -- During market: Health monitoring

New terminal tab/window mein:

``` bash
cd ~/trading-projects/option-trailing-algo
./status.sh
```

Detailed tmux navigation Section 6 mein hai.

### Step 7 -- 03:20 PM: End-of-day collection aur audit

Sabhi engines ke EOD handover complete hone ke baad (aur `algo_sess0` kill karne se **pehle**) read-only EOD collector run karein:

``` bash
cd ~/trading-projects/option-trailing-algo
./collect_eod.sh
```

Ye command automatically:
- `logs/eod_archive/<YYYY-MM-DD>/` mein immutable evidence archive, `manifest.json`, `broker_snapshot.json`, aur `SHA256SUMS` banati hai.
- `logs/today_eod_raw.txt` mein AI assistant ke liye convenience bundle export karti hai.
- Active `429` cooldown (`logs/rest_rate_limit_lock.json`) check karke sirf safe sequential read-only OpenAlgo snapshot leti hai (cooldown active ho toh `NOT_VERIFIED` mark karti hai, guess nahi karti).

Archive checksums aur trade/telemetry logs inspect karein:

``` bash
(cd logs/eod_archive/$(date +%Y-%m-%d) && sha256sum -c SHA256SUMS)
cat v3_paper_trades_log.csv
cat equity_paper_trades_log.csv
tail -n 30 logs/liquidity_vwap_telemetry.jsonl logs/equity_sweep_telemetry.jsonl logs/v3_telemetry.jsonl
```

Verify: - `broker_snapshot.json` aur OpenAlgo dashboard dono mein `VERIFIED_FLAT` (zero open positions, zero pending orders) dikhe. - [`docs/EOD_AI_REPORT_GENERATION_PROMPT.md`](./EOD_AI_REPORT_GENERATION_PROMPT.md) ke saath `logs/today_eod_raw.txt` / archived files dekar 4 structured daily audit reports generate karein. - Fills, SL, breakeven aur targets logs se reconcile hon. - Daily trade limits aur kill-switches follow hue hon.

Positions close hone ki confirmation ke baad engines stop karein:

``` bash
tmux kill-session -t algo_sess0
```

OpenAlgo ko separately stop/restart karne ki zaroorat sirf tab hai jab
aap gateway bhi band karna chahte hain. Engine session stop karne se
OpenAlgo session automatically stop nahi hota.

------------------------------------------------------------------------

## 4. Daily command card

  --------------------------------------------------------------------------------------
  Time                    Action                  Command / check
  ----------------------- ----------------------- --------------------------------------
  09:05                   OpenAlgo start/check    Gateway startup command; browser
                                                  login; Analyze Mode verify

  09:10--09:15            Master launch           `python3 morning_launch.py --attach`

  09:15--09:30            Observe                 Engine windows and startup logs

  Market hours            Health check            `./status.sh`

  03:20 PM                EOD Collect & Audit `./collect_eod.sh`, SHA256 check,
                                                  `docs/EOD_AI_REPORT_GENERATION_PROMPT.md`,
                                                  zero open positions

  After audit             Stop engines            `tmux kill-session -t algo_sess0`
  --------------------------------------------------------------------------------------

------------------------------------------------------------------------

## 5. tmux -- beginner guide

`tmux` terminal ke andar multiple persistent sessions/windows chalane
deta hai. Aap terminal se detach kar sakte hain aur process background
mein chalta rehta hai.

### Aapke do separate sessions

  tmux session   Purpose
  -------------- ------------------
  `openalgo`     OpenAlgo gateway
  `algo_sess0`   Trading engines

### Engine session open karein

``` bash
tmux attach -t algo_sess0
```

### Windows switch karein

  Shortcut             Window
  -------------------- ----------------
  `Ctrl+B`, phir `0`   Options
  `Ctrl+B`, phir `1`   Equity
  `Ctrl+B`, phir `2`   Liquidity VWAP
  `Ctrl+B`, phir `n`   Next window

### Most important shortcuts

-   `Ctrl+B`, phir `D`: safely detach; processes chalte rehte hain.
-   `Ctrl+C`: current pane/window ka foreground process stop karta hai.
-   `tmux kill-session -t algo_sess0`: poora engine session aur uske
    windows stop karta hai.

**Yaad rakhein:** `D` = detach, process running. `Ctrl+C` = current
process interrupt. `kill-session` = poora session stop.

### Pane ka recent output bina attach hue dekhein

``` bash
tmux capture-pane -pt algo_sess0:options -S -60
tmux capture-pane -pt algo_sess0:equity -S -60
tmux capture-pane -pt algo_sess0:liq_vwap -S -60
```

------------------------------------------------------------------------

## 6. Mid-day recovery -- existing engines ko disturb kiye bina

### Case A: Sirf Liquidity Sweep engine missing hai

``` bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate
python3 morning_launch.py --liq-vwap-only
```

### Case B: `algo_sess0` mein missing windows add karne hain

``` bash
python3 morning_launch.py --no-restart
```

Ye command existing windows ko kill kiye bina missing windows add karne
ke liye documented hai.

### Case C: Liquidity engine manually run karna ho

Example -- cached PDH/PDL ya explicit levels ke saath:

``` bash
python3 engines/liquidity_vwap/live_runner.py --auto --pdh 84286.18 --pdl 83208.33 --skip-history
```

NIFTY paper mode ka example:

``` bash
python3 engines/liquidity_vwap/live_runner.py --index NIFTY --paper
```

**Warning:** Manual command tabhi use karein jab aapko pata ho ki
launcher se same engine already run nahi ho raha. Ek hi strategy ke
duplicate processes/orders ka risk avoid karein. Explicit PDH/PDL
example values sirf syntax examples hain; current session ke verified
levels use karein.

------------------------------------------------------------------------

## 7. Market-data rate-limit aur execution guardrails

Documented `broker_adapter.py` behaviour:

-   Primary live quotes OpenAlgo WebSocket cache se liye jaate hain;
    normal quote retrieval ke liye REST call avoid hoti hai.
-   WebSocket cache miss par `get_quote()` maximum ek REST `multiquotes`
    probe karta hai.
-   Probe fail ho ya `ltp <= 0` aaye toh global 60-second REST cooldown
    trigger hota hai.
-   Cooldown ke dauran REST `multiquotes` aur `history` polling pause
    hoti hai.
-   Engines passive WebSocket cache se data resume hone ka wait karte
    hain.
-   Monitoring ke liye less-than-10-second stale cache allowed ho sakti
    hai; stale quote order entry ke liye use nahi honi chahiye.
-   Liquidity runner feed pause ke dauran process ko alive rakhta hai
    aur 5-second passive WebSocket checks karta hai.
-   Analyze Mode/paper routing mein validated live LTP se
    marketable-buffer LIMIT order use hota hai: BUY +0.2%, SELL -0.2%,
    0.05 tick rounding. Live Mode mein documented routing MARKET order
    preserve karti hai.

Agar log mein `[FEED PAUSED - 429 COOLDOWN]` aaye: 1. Isko turant crash
na samjhein. 2. REST cooldown ko complete hone dein. 3. WebSocket ticks
resume ho rahe hain ya nahi monitor karein. 4. Stale/zero LTP par
manually order force na karein.

------------------------------------------------------------------------

## 8. Common errors and troubleshooting

> **Safety first:** Error aane par pehle status aur logs inspect karein.
> Blind restart, duplicate engine launch, ya Live Mode switch na karein.
> Agar open position/order status unclear hai, naye orders rok dein aur
> broker/OpenAlgo position book verify karein.

### 8.1 OpenAlgo URL open nahi ho raha

**Possible checks:** 1. OpenAlgo tmux session exist karta hai ya nahi:
`bash    tmux ls` 2. Gateway session attach karein:
`bash    tmux attach -t openalgo` 3. Startup output mein Python error,
missing dependency, ya port error dekhein. 4. Confirm karein ki correct
project directory aur virtual environment use hua.

**Expected check:** Startup log mein `Running on http://127.0.0.1:5000`
dikhna chahiye.

Agar gateway already running hai, duplicate gateway process start karne
se pehle existing process/port issue resolve karein.

### 8.2 Fyers login ya broker connection issue

1.  Browser mein `http://127.0.0.1:5000` kholein.
2.  Fyers login/session status verify karein.
3.  Paper testing ke liye Analyze Mode confirm karein.
4.  Agar authentication expire ho gayi hai, broker ke supported login
    flow se re-authenticate karein.
5.  Engine logs mein broker/API error check karein.

**Important:** Login issue resolve hone tak engine ko healthy assume na
karein.

### 8.3 `algo_sess0` session nahi mil raha

Check:

``` bash
tmux ls
```

Agar session nahi hai, confirm karein ki OpenAlgo healthy hai, correct
repository directory mein hain, virtual environment active hai, aur
dry-run/screener errors nahi hain. Uske baad normal launch command use
karein:

``` bash
python3 morning_launch.py --attach
```

Ye normal morning startup command hai; mid-day mein ise tabhi use karein
jab aap samajhte hon ki ye session recreate kar sakta hai.

### 8.4 Ek engine window missing hai

Pehle current windows dekhein:

``` bash
tmux list-windows -t algo_sess0
```

Phir missing windows add karne ke liye:

``` bash
python3 morning_launch.py --no-restart
```

Sirf Liquidity engine missing ho toh:

``` bash
python3 morning_launch.py --liq-vwap-only
```

Launcher output aur tmux windows verify karein.

### 8.5 Engine start hua, lekin trade nahi le raha

Ye hamesha error nahi hota. Check karein: - Kya current time engine ke
entry window mein hai? - Kya screener ne eligible symbols/targets
diye? - Kya `daily_targets.json` update hua? - Kya VWAP, EMA, volume aur
setup conditions satisfy hui? - Kya daily trade cap, loss limit,
cooldown ya `DAILY_HALT` active hai? - Kya engine paper mode mein
expected tarike se configured hai?

**No valid setup = No Trade.** Sirf trade generate karne ke liye filters
disable na karein.

### 8.6 Fyers API 429 / rate-limit / feed paused

Log example:

``` text
[FEED PAUSED - 429 COOLDOWN]
```

Documented adapter global 60-second REST cooldown use karta hai. Is
dauran: 1. Repeated REST requests ya rapid restarts na karein. 2. Engine
ko passive WebSocket checks karne dein. 3. Fresh WebSocket ticks resume
hone ka wait karein. 4. Order entry ke liye stale cache ya zero LTP use
na karein.

Agar cooldown ke baad bhi feed recover na ho, OpenAlgo WebSocket/broker
connection aur gateway logs inspect karein.

### 8.7 `ltp <= 0`, missing quote, ya stale price

-   New order entry rok dein.
-   OpenAlgo feed aur Fyers connection verify karein.
-   Fresh quote aane ka wait karein.
-   Engine logs inspect karein.
-   Stale quote ko order price ke roop mein manually use na karein.

### 8.8 `morning_launch.py` dobara chal gaya aur engines restart ho gaye

Master launch command existing `algo_sess0` ko recreate kar sakta hai.
Agar aisa ho: 1. `tmux ls` aur `tmux list-windows -t algo_sess0` check
karein. 2. `./status.sh` run karein. 3. OpenAlgo position/order book
mein open positions aur pending orders verify karein. 4. Logs mein
duplicate process/order activity check karein. 5. Position status clear
hone tak further launch/entry commands na chalayein.

Future mid-day recovery mein `--no-restart` ya `--liq-vwap-only` use
karein, as appropriate.

### 8.9 `status.sh` command not found / permission issue

Repository directory mein hone ki confirmation karein:

``` bash
cd ~/trading-projects/option-trailing-algo
ls -l status.sh
```

Agar file maujood hai lekin executable permission nahi hai, inspect
karein aur repository instructions ke mutabik permission fix karein.
Alternative:

``` bash
bash status.sh
```

Agar script missing hai, assume na karein ki engine healthy hai;
repository branch aur file checkout verify karein.

### 8.10 CSV/JSONL log file nahi mil rahi

Check:

``` bash
pwd
ls -l v3_paper_trades_log.csv equity_paper_trades_log.csv
ls -l logs/
```

-   Correct repository root mein hain ya nahi check karein.
-   Engine ne us din trade/telemetry event generate kiya tha ya nahi
    check karein.
-   File path aur filename current code/configuration se verify karein.
-   Empty log ka matlab automatically successful trading nahi hota.

### 8.11 Daily loss limit / kill-switch active

-   Options Momentum ka documented daily max loss: ₹1,200 (plus pre-trade 1R headroom guard).
-   Cash Equity ka documented daily max loss: ₹800.
-   Liquidity Sweep: 2 full SLs ya ₹1,200 daily loss cap ke baad `DAILY_HALT`.

Kill-switch ko bypass, reset, ya disable karke same day trading resume
na karein. Pehle logs aur positions audit karein. Strategy restart/reset
behaviour source code se verify kiye bina assume na karein.

### 8.12 End-of-day par open position dikh rahi hai

1.  New entries stop karein.
2.  OpenAlgo aur broker position/order book dono check karein.
3.  Pending orders, partial fills aur actual net quantity reconcile
    karein.
4.  Engine ke configured square-off time aur logs inspect karein.
5.  Position close hone ki broker-side confirmation lein.

`tmux kill-session` process ko stop karta hai; ye broker position close
karne ka substitute nahi hai. Zero open positions confirm hone ke baad
hi normal shutdown complete samjhein.

------------------------------------------------------------------------

## 9. End-of-day audit checklist

-   [ ] `./collect_eod.sh` run completed (`logs/eod_archive/<YYYY-MM-DD>/` + `SHA256SUMS` `OK`).
-   [ ] Options Momentum (`v3_paper_trades_log.csv` + `logs/v3_telemetry.jsonl`) reviewed.
-   [ ] Cash Equity (`equity_paper_trades_log.csv` + `logs/equity_sweep_telemetry.jsonl`) reviewed.
-   [ ] Liquidity VWAP (`logs/liquidity_vwap_telemetry.jsonl`) reviewed (`forward_test_telemetry.jsonl` isolated).
-   [ ] Broker/OpenAlgo `broker_snapshot.json` confirmed `VERIFIED_FLAT` (zero open quantity / open orders).
-   [ ] 4 daily validation reports generated via `docs/EOD_AI_REPORT_GENERATION_PROMPT.md`.
-   [ ] Fills, SL, breakeven, feed-health, and daily kill-switches reconciled.
-   [ ] Any errors, 429 events, or feed pauses recorded for review.
-   [ ] `algo_sess0` stopped after audit.
-   [ ] OpenAlgo stopped only if no longer required.

------------------------------------------------------------------------

## 10. Beginner trader ke liye final operating rules

1.  **Pehle gateway, phir engines:** OpenAlgo healthy hone ke baad hi
    master launcher run karein.
2.  **Daily normal launch ek hi baar:**
    `python3 morning_launch.py --attach`.
3.  **Mid-day mein blind relaunch nahi:** Recovery ke liye appropriate
    safe flag use karein.
4.  **Paper mode verify karein:** Sirf filename ya ek engine ke paper
    flag se teeno engines ka paper mode prove nahi hota.
5.  **No trade bhi valid result hai:** Setup filters ko forcefully
    bypass na karein.
6.  **Feed stale ho toh order nahi:** Fresh validated market data ke
    bina entry na karein.
7.  **Position audit first:** Process stop karna position close karna
    nahi hota.
8.  **Code change ke baad test:** Dry-run aur relevant forward tests
    execute karein.
9.  **Live trading se pehle audit:** Har engine ka mode, sizing, SL,
    kill-switch, broker routing aur square-off source code se verify
    karein.

------------------------------------------------------------------------

## 11. Quick reference -- most-used commands

``` bash
# OpenAlgo session list
tmux ls

# Attach to OpenAlgo
tmux attach -t openalgo

# Attach to engines
tmux attach -t algo_sess0

# Health check
./status.sh

# Normal morning launch
python3 morning_launch.py --attach

# Add missing windows without restarting existing ones
python3 morning_launch.py --no-restart

# Add/restart only Liquidity VWAP engine
python3 morning_launch.py --liq-vwap-only

# Inspect engine windows
tmux list-windows -t algo_sess0

# Inspect recent Options window output
tmux capture-pane -pt algo_sess0:options -S -60

# Collect EOD evidence archive & raw bundle (before killing algo_sess0)
./collect_eod.sh

# Stop all engine windows after EOD audit
tmux kill-session -t algo_sess0
```

> **Operational disclaimer:** Yeh guide supplied
> `DAILY_LAUNCH_CHEATSHEET.md` ke documented commands, timings, limits
> aur behaviour ko beginner-friendly Hinglish mein explain karta hai.
> Yeh independently source-code audit ya live-trading safety
> certification nahi hai. Actual deployment se pehle current
> branch/configuration aur har engine ka paper/live routing verify
> karein.


---

## 12. Standalone & Mid-Day Recovery – Kab kaunsi command use karein?

Ye section tab kaam aayega jab morning launch ke baad koi engine missing ho, ya market hours ke beech recovery karni ho.

### Pehle situation identify karein

| Situation | Kya karna hai? | Command |
|---|---|---|
| Normal morning startup | Master launcher se enabled engines start karein | `python3 morning_launch.py --attach` |
| Sirf Liquidity VWAP window missing hai | Sirf Liquidity engine ko add/restart karne ke liye launcher ka special option use karein | `python3 morning_launch.py --liq-vwap-only` |
| `algo_sess0` mein koi aur engine window missing hai | Existing windows ko kill kiye bina missing windows add karein | `python3 morning_launch.py --no-restart` |
| Liquidity engine ko special flags ke saath directly test/run karna hai | Manual runner use karein; pehle duplicate process check karein | `python3 engines/liquidity_vwap/live_runner.py ...` |

### A. Sirf Liquidity VWAP engine missing ho

Example: Options aur Equity engines already chal rahe hain, lekin `liq_vwap` window nahi hai.

```bash
cd ~/trading-projects/option-trailing-algo
source venv/bin/activate
python3 morning_launch.py --liq-vwap-only
```

Simple meaning: master launcher se Liquidity VWAP engine ko add/restart karne ki request. Is option ka purpose baaki running engines ko disturb kiye bina Liquidity engine par action lena hai.

### B. Koi bhi engine window missing ho

Example: Options aur Liquidity chal rahe hain, Equity window missing hai.

```bash
python3 morning_launch.py --no-restart
```

Simple meaning: `algo_sess0` mein missing engine windows add karne ki koshish karein, existing session ko kill/recreate kiye bina.

Command ke baad verify karein:

```bash
tmux list-windows -t algo_sess0
```

Expected window names (agar teeno enabled/launched hain):

```text
options
equity
liq_vwap
```

### C. Liquidity engine ko manually custom flags ke saath run karna ho

**Ye normal daily startup command nahi hai.** Isko special testing/troubleshooting ke liye rakhein.

Example – cached PDH/PDL ya manually supplied levels ke saath, 1-minute REST history hydration skip karke:

```bash
python3 engines/liquidity_vwap/live_runner.py --auto --pdh 84286.18 --pdl 83208.33 --skip-history
```

Is command mein:
- `--auto`: runner ko automatic mode mein chalata hai.
- `--pdh 84286.18`: Previous Day High ka example level.
- `--pdl 83208.33`: Previous Day Low ka example level.
- `--skip-history`: 1-minute historical REST data hydration skip karta hai.

**Important:** `84286.18` aur `83208.33` sirf command samjhane ke example numbers hain. Inhe current market ke levels samajhkar use na karein. Actual session ke verified PDH/PDL hi dein, ya documented cache ko use karein.

Example – NIFTY ko paper mode mein manually select karna:

```bash
python3 engines/liquidity_vwap/live_runner.py --index NIFTY --paper
```

- `--index NIFTY`: NIFTY select karta hai.
- `--paper`: is manual runner invocation ke liye paper mode force karta hai.

**Duplicate-run safety:** Manual `live_runner.py` command chalane se pehle check karein ki Liquidity engine launcher ke through already running toh nahi. Same engine ka duplicate process duplicate signals/orders ka risk create kar sakta hai. Existing positions aur pending orders bhi check karein. `--paper` flag ko baaki engines ya OpenAlgo ke mode ka proof na samjhein.

### D. 09:20 AM se pehle aur 429 cooldown mein `--skip-history` ka behaviour

Source cheatsheet ke mutabik Liquidity runner kuch conditions mein 1-minute REST `history()` hydration automatically skip karta hai:
- 09:20 IST se pehle, jab PDH/PDL `logs/pdh_pdl_cache.json` se load hue hon ya `--pdh` / `--pdl` flags se diye gaye hon.
- Jab broker/API ka 429 rate-limit cooldown active ho.

Aise waqt engine historical 1-minute REST candles lene ke bajaye live WebSocket ticks se bars build karta hai.

Simple meanings:
- **REST history:** Broker API se historical candle data maangna.
- **WebSocket ticks:** Live market-price updates jo continuously feed hote hain.
- **429 cooldown:** API ne rate limit lagayi; documented adapter 60-second REST cooldown use karta hai.

Agar log mein `[FEED PAUSED - 429 COOLDOWN]` dikhe:
1. Is message ko turant engine crash na samjhein.
2. Repeated REST requests ya blind restart na karein.
3. Engine ko WebSocket ticks ke liye wait karne dein.
4. Fresh ticks aur valid LTP resume hone ke baad hi normal operation continue karein.
5. Stale/zero LTP par order force na karein.

### E. Mid-day recovery ke baad verification

Recovery command ke baad ye checks karein:

```bash
tmux list-windows -t algo_sess0
tmux capture-pane -pt algo_sess0:liq_vwap -S -60
./status.sh
```

Confirm karein:
- Expected engine window present hai.
- Engine logs mein startup/error status samajh aa raha hai.
- OpenAlgo/Fyers feed healthy hai.
- Koi duplicate process ya unexpected order nahi hai.
- Open positions aur pending orders broker/OpenAlgo mein reconcile hain.

**Beginner rule:** Normal morning mein master launcher ek baar. Mid-day mein missing Liquidity ke liye `--liq-vwap-only`; other missing windows ke liye `--no-restart`. Manual `live_runner.py` commands ko special-purpose rakhein, daily routine ka hissa na banayein.
