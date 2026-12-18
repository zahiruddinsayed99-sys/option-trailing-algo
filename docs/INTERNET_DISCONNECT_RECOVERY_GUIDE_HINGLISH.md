# SwingPilot – Internet Disconnect & Recovery Guide (Hinglish)

> **Purpose:** Agar live ya paper trading ke dauran ghar ka internet `2–15 minutes` (ya zyada) band ho jaye aur baad mein reconnect ho, toh **kaunse safety checks chalenge**, **logs kaise inspect karein**, **broker positions/orders kaise verify karein**, aur **bina duplicate order lagaye engines safely kaise resume karein**.
>
> **Important Rule:** Live internet ya WebSocket band hone par **software Stop-Loss** local PC se broker tak nahi pahunch sakta. Jab tak Fyers/OpenAlgo ke saath server-side `SL` active na ho (Analyze/Paper mode mein server-side exchange `SL-M` execute nahi hota), disconnect hone par pehle **broker/Fyers terminal** mein actual exposure check karein.

---

## 1. Jab Internet Disconnect Hota Hai Toh Code Kya Karta Hai?

1. **WebSocket & REST (`broker_adapter.py`):**
   - REST errors / timeouts par adapter global **60-second cooldown** (`logs/rest_rate_limit_lock.json`) trigger karta hai aur REST endpoints (`get_positions`, `get_orderbook`) flat `[]` nahi balki `None` (`API_ERROR`) return karte hain.
   - `BrokerAdapter.maybe_reconnect_ws` / `reconnect_ws` exponential backoff (`2s -> 5s -> 15s -> 30s`) ke saath `client.connect()` retry karta hai aur `self.subscribed` batch dobara subscribe karta hai.
2. **Feed Health (`FEED_STALE` / `FEED_DEAD`):**
   - **Options & LIQ_VWAP (`15s` / `30s` stale):** Fresh ticks aane tak new entries aur candle updates **turant block** ho jaate hain.
   - **`FEED_DEAD` (`35s` Options / `60s` Equity):** `FeedHealthMachine` ab permanently lock nahi hota — har `60s` cooldown ke baad slow WS reconnect + REST probe try karta rehta hai.
3. **Open Positions & Pending Orders:**
   - **LIQ_VWAP (`engines/liquidity_vwap/`):** Spot outage `>= 180s` ya option `FEED_DEAD` par exit try karta hai; network drop hone par `EXIT_SUBMISSION_UNKNOWN` mein rukta hai, duplicate `SELL` nahi bhejta, aur `15:15` ke baad bhi `[EOD CRITICAL]` loop zinda rakhta hai jab tak broker flat confirm na ho.
   - **Equity Intraday (`engines/equity_intraday/`):** Exit se pehle `get_positions()` + `get_orderbook()` reconcile karta hai (`reconcile_exit_before_submit`), `LIMIT` cancel failure par `self.pending_limit` clear **nahi** karta (`LIMIT_CANCEL_UNCERTAIN_PRESERVED`), aur `13:30` handover tab tak process band nahi karta jab tak `has_unresolved_exposure == False` na ho.
   - **Options Momentum (`engines/options_momentum/`):** `logs/options_momentum_state.json` persist karta hai, exit/entry se pehle broker books reconcile karta hai, aur loop errors par crash hone ke bajaye `5s` backoff ke saath retry karta hai.
4. **Reconnect Hone Par (`FEED RESUMED`):**
   - Teeno engines pehle broker `get_positions()` aur `get_orderbook()` reconcile karte hain (`entry_blocked_unreconciled` tabhi clear hota hai jab broker status clean confirm ho) aur `>= 60s` outage par missed `1m`/`3m` candles re-hydrate karte hain.

---

## 2. Protective Stop-Loss Limitation (Zaroori Samajh)

- **Paper / Analyze Mode:** OpenAlgo Analyze Mode mein market orders marketable `LIMIT` (`ltp ± 0.2%`) bante hain aur exchange-side `SL`/`SL-M` matching active nahi hoti (`BrokerAdapter.place_stoploss_order` `[PROTECTIVE SL NOTE]` log karta hai).
- **Live Mode Limitation:** Current default engines software trailing (`INITIAL_SL -> BREAKEVEN -> PROFIT_TRAIL`) chalate hain. Agar home internet drop ho jaye, toh **Fyers web/app ya OpenAlgo dashboard** se direct check karein ki koi open position unhedged toh nahi hai.

---

## 3. Step-by-Step Recovery Checklist (Exact Commands)

### Step 1: Internet aur OpenAlgo Gateway Verify Karein

```bash
cd ~/trading-projects/option-trailing-algo && source venv/bin/activate
ping -c 2 -W 2 1.1.1.1
./status.sh
tmux list-sessions
tmux list-windows -t algo_sess0
```

- Agar `./status.sh` mein `OpenAlgo: DOWN` dikhe:
  ```bash
  tmux attach -t openalgo
  ```
  Confirm `Running on http://127.0.0.1:5000` aur browser mein `http://127.0.0.1:5000` par **Fyers login** aur **Analyze vs Live Mode** verify karein, phir **`Ctrl+B`, then `D`** se detach karein.

### Step 2: Rate-Limit Lock, State Files aur Logs Check Karein *(Pehle Reboot Mat Karein!)*

```bash
cat logs/rest_rate_limit_lock.json 2>/dev/null || echo "no 429 lock"
cat logs/options_momentum_state.json 2>/dev/null || true
cat logs/equity_sweep_state.json 2>/dev/null || true
cat logs/liquidity_vwap_state.json 2>/dev/null || true
```

Teeno tmux panes aur telemetry ki recent lines check karein:

```bash
tmux capture-pane -pt algo_sess0:options -S -80
tmux capture-pane -pt algo_sess0:equity -S -80
tmux capture-pane -pt algo_sess0:liq_vwap -S -80
tail -n 25 logs/liquidity_vwap_telemetry.jsonl logs/equity_sweep_telemetry.jsonl logs/v3_telemetry.jsonl
```

### Step 3: Live Broker Positionbook & Orderbook Inspect Karein

Koi bhi manual restart ya square-off karne se pehle OpenAlgo se actual broker state print karein:

```bash
./venv/bin/python - <<'PY'
import json
from broker_adapter import BrokerAdapter
b = BrokerAdapter()
print("WS_CONNECTED:", b.ws_connected)
print("POSITIONS:", json.dumps(b.get_positions(), indent=2))
print("ORDERBOOK:", json.dumps(b.get_orderbook(), indent=2))
PY
```

- **Agar `POSITIONS` mein open qty (`!= 0`) dikhe:**
  - Dekhein ki engine window (`options` / `equity` / `liq_vwap`) abhi chal rahi hai ya `RECOVERY_REQUIRED` / `EXIT_SUBMISSION_UNKNOWN` mein hai.
  - Agar engine abhi zinda hai, toh usse `get_positions()` / `get_orderbook()` reconcile karne dein (duplicate manual order mat daalein).
  - Agar `ORDERBOOK` mein duplicate open orders dikhein ya engine crash/band ho chuka hai, toh **Fyers/OpenAlgo UI (`http://127.0.0.1:5000`)** par pending duplicate cancel karein aur open exposure ko broker side par verify/close karein.

### Step 4: Missing Engine Window Safely Resume Karein

> **Strict Warning:** Mid-day par kabhi bhi plain `python3 morning_launch.py` **mat** chalayein — woh chalte hue `algo_sess0` windows ko kill kar deta hai!

- Agar sirf `liq_vwap` window band hai:
  ```bash
  python3 morning_launch.py --liq-vwap-only
  ```
- Agar koi aur missing window add karni hai bina running windows touch kiye:
  ```bash
  python3 morning_launch.py --no-restart
  ```
- Agar `logs/rest_rate_limit_lock.json` active hai (`remaining > 0s`), toh restart se pehle **60 seconds wait** karein.

### Step 5: Post-Recovery Verification

```bash
ps aux | grep -E "options_momentum|equity_intraday|liquidity_vwap" | grep -v grep
./status.sh
```

Confirm karein:
1. Har engine ka sirf **1 process** chal raha hai (zero duplicate runners).
2. Koi unexpected open position ya duplicate open order pending nahi hai.
3. `./status.sh` aur logs mein `[FEED RESUMED]` / `OUTAGE_RECONCILED_OK` confirm ho chuka hai.
