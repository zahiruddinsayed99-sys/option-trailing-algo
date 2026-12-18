import { Injectable, computed, inject, signal } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import {
  HealthResponse,
  LateEntryResponse,
  RegimeResponse,
  ScreenerBatchResponse,
  SetupEvaluateResponse,
  SetupInspectResponse,
  UnderlyingChainBatch,
} from '../models/cockpit.models';

export interface SelectedPairContext {
  underlying: string;
  underlyingExchange: string;
  optionExchange: string;
  ceSymbol: string;
  peSymbol: string;
  lotSize: number;
  strike: number;
  side?: 'CE' | 'PE';
}

export interface BatchHistoryEntry {
  key: string;
  label: string;
  batch: number;
  symbol?: string;
  response: ScreenerBatchResponse;
  timestamp: number;
}

const SESSION_BATCH_HISTORY_KEY = 'swingpilot_batch_history';
const SESSION_RECENT_INSPECTED_KEY = 'swingpilot_recent_inspected';
const MAX_RECENT_INSPECTED = 8;

@Injectable({ providedIn: 'root' })
export class CockpitStore {
  private readonly http = inject(HttpClient);

  readonly health = signal<HealthResponse | null>(null);
  readonly regime = signal<RegimeResponse | null>(null);
  readonly batchData = signal<ScreenerBatchResponse | null>(null);
  readonly activeBatch = signal<number>(0);
  readonly activeHistoryKey = signal<string | null>(null);
  readonly batchHistory = signal<BatchHistoryEntry[]>(this.readSessionBatchHistory());
  readonly recentInspected = signal<string[]>(this.readSessionRecentInspected());
  readonly selectedTier = signal<6000 | 8000 | 10000>(6000);
  readonly selectedPair = signal<SelectedPairContext | null>(null);
  readonly setupEval = signal<SetupEvaluateResponse | null>(null);
  readonly inspectResult = signal<SetupInspectResponse | null>(null);
  readonly lateEntryResult = signal<LateEntryResponse | null>(null);

  readonly loadingRegime = signal(false);
  readonly loadingBatch = signal(false);
  readonly loadingSetup = signal(false);
  readonly errorMsg = signal<string | null>(null);
  readonly audioEnabled = signal(true);
  readonly showLateEntryDrawer = signal(false);
  readonly copiedToast = signal(false);
  readonly copiedPlanToast = signal(false);

  readonly activeFreshness = computed(
    () => this.inspectResult()?.freshness ?? this.setupEval()?.freshness ?? null,
  );

  readonly activeGreeks = computed(
    () => this.inspectResult()?.greeks ?? this.setupEval()?.greeks ?? null,
  );

  readonly activeHtfLevels = computed(
    () => this.inspectResult()?.htf_levels ?? this.setupEval()?.htf_levels ?? null,
  );

  readonly activeDualTargets = computed(
    () => this.inspectResult()?.dual_targets ?? this.setupEval()?.dual_targets ?? null,
  );

  readonly isStaleBlocked = computed(
    () => this.inspectResult()?.lifecycle.state === 'STALE_BLOCKED',
  );

  readonly isTriggered = computed(() => {
    const lcState = this.inspectResult()?.lifecycle.state;
    if (lcState === 'STALE_BLOCKED') return false;
    const evalState = this.setupEval()?.gate_passed ?? false;
    return evalState || lcState === 'ENTRY_TRIGGERED' || lcState === 'TRIGGERED';
  });

  readonly activeTicket = computed(() => {
    return this.setupEval()?.ticket ?? this.inspectResult()?.evaluation.ticket ?? null;
  });

  readonly copyableTicketText = computed(() => {
    const t = this.activeTicket();
    if (!t) return '';
    return [
      `SYMBOL: ${t.symbol} (${t.side})`,
      `QTY: ${t.qty} (1 Lot)`,
      `ENTRY REF: ₹${t.entry_ref.toFixed(2)}`,
      `STOP LOSS: ₹${t.stop_loss.toFixed(2)} | MAX RISK: ₹${t.max_risk_inr.toFixed(2)}`,
      `TARGET +1R: ₹${t.target_1r.toFixed(2)}`,
      `TARGET +2R: ₹${t.target_2r.toFixed(2)} (Lock +1R SL on Broker)`,
    ].join(' | ');
  });

  readonly copyableTradePlanText = computed(() => {
    const t = this.activeTicket();
    const insp = this.inspectResult();
    const ev = this.setupEval();
    const dual = this.activeDualTargets();
    const htf = this.activeHtfLevels();
    const greeks = this.activeGreeks();

    const lines: string[] = [];
    if (t) {
      lines.push(`SwingPilot V3.0 Trade Plan — ${t.symbol} (${t.side})`);
      lines.push(`Qty: ${t.qty} (1 Lot) | Entry: ₹${t.entry_ref.toFixed(2)} | SL: ₹${t.stop_loss.toFixed(2)} | Risk/Lot: ₹${t.max_risk_inr.toFixed(2)}`);
      lines.push(`Ticket Targets: +1R ₹${t.target_1r.toFixed(2)} | +2R ₹${t.target_2r.toFixed(2)}`);
    } else if (insp) {
      lines.push(`SwingPilot V3.0 Trade Plan — ${insp.selected_symbol} (${insp.side})`);
      lines.push(`Lifecycle: ${insp.lifecycle.state} | Lock: ${ev?.direction_lock ?? 'NONE'}`);
      const plan = insp.dual_plan?.pullback_plan ?? insp.dual_plan?.continuation_plan ?? null;
      const qtyLabel = insp.lot_size ? `${insp.lot_size} (1 Lot)` : '—';
      if (plan) {
        lines.push(
          `Qty: ${qtyLabel} | Entry: ₹${plan.entry_ref.toFixed(2)} | SL: ₹${plan.stop_loss.toFixed(2)} | Risk/Lot: ₹${plan.max_risk_inr.toFixed(2)}`,
        );
      } else {
        const ltpStr = insp.scorecard?.ltp != null ? `₹${insp.scorecard.ltp.toFixed(2)}` : '—';
        lines.push(`Qty: ${qtyLabel} | Entry: ${ltpStr} | SL: — | Risk/Lot: —`);
      }
    } else {
      return '';
    }

    if (dual?.intraday) {
      const i = dual.intraday;
      lines.push(
        `Intraday Targets: +1R ₹${i.target_1r ?? '—'} | +2R ₹${i.target_2r ?? '—'} | +3R ₹${i.target_3r ?? '—'}`,
      );
    }
    if (dual?.short_term) {
      const st = dual.short_term;
      lines.push(
        st.enabled
          ? `Short-Term (1-3d): +1R ₹${st.target_1r ?? '—'} | +2R ₹${st.target_2r ?? '—'} | +3R ₹${st.target_3r ?? '—'}`
          : `Short-Term (1-3d): Disabled (${st.note || 'N/A'})`,
      );
    }
    if (greeks) {
      const deltaStr = greeks.delta != null ? greeks.delta.toFixed(2) : '—';
      const thetaStr = greeks.theta_per_hour != null ? greeks.theta_per_hour.toFixed(2) : '—';
      const ivStr = greeks.iv != null ? `${(greeks.iv * 100).toFixed(2)}%` : '—';
      lines.push(
        `Greeks: Δ ${deltaStr} | Θ/hr ${thetaStr} | IV ${ivStr}`,
      );
    }
    if (htf) {
      lines.push(
        `HTF Levels: PDH ${htf.pdh ?? '—'} / PDL ${htf.pdl ?? '—'} | ORH ${htf.orh ?? '—'} / ORL ${htf.orl ?? '—'} | Swing Inv ${htf.swing_invalidation ?? '—'}`,
      );
    }
    return lines.join('\n');
  });

  loadHealth(): void {
    this.http.get<HealthResponse>('/api/health').subscribe({
      next: (res) => this.health.set(res),
      error: () =>
        this.health.set({
          status: 'down',
          mode: 'READ_ONLY',
          symbol_master_available: false,
          rate_limited: false,
        }),
    });
  }

  loadRegime(): void {
    this.loadingRegime.set(true);
    this.errorMsg.set(null);
    this.http.get<RegimeResponse>('/api/screener/regime').subscribe({
      next: (res) => {
        this.regime.set(res);
        this.loadingRegime.set(false);
      },
      error: (err) => {
        this.loadingRegime.set(false);
        this.errorMsg.set(err?.error?.detail || 'Failed to fetch market regime');
      },
    });
  }

  loadBatch(batch: number, symbol?: string): void {
    this.loadingBatch.set(true);
    this.errorMsg.set(null);
    this.activeBatch.set(batch);
    let params = new HttpParams().set('batch', String(batch));
    if (symbol && symbol.trim()) {
      params = params.set('symbol', symbol.trim().toUpperCase());
    }
    this.http.get<ScreenerBatchResponse>('/api/screener/batch', { params }).subscribe({
      next: (res) => {
        this.batchData.set(res);
        this.loadingBatch.set(false);
        this.recordBatchHistory(batch, symbol, res);
        const first = res.underlyings[0];
        if (first?.selected_tier && (first.selected_tier === 6000 || first.selected_tier === 8000 || first.selected_tier === 10000)) {
          this.selectedTier.set(first.selected_tier);
        }
        const bestChain = res.underlyings.find((u) => u.best_ce && u.best_pe) ?? first;
        if (bestChain) {
          this.autoSelectBestPair(bestChain);
        }
      },
      error: (err) => {
        this.loadingBatch.set(false);
        this.errorMsg.set(err?.error?.detail || 'Failed to load option batch');
      },
    });
  }

  restoreBatchFromHistory(key: string): void {
    const entry = this.batchHistory().find((item) => item.key === key);
    if (!entry) return;
    this.errorMsg.set(null);
    this.activeBatch.set(entry.batch);
    this.activeHistoryKey.set(entry.key);
    this.batchData.set(entry.response);
    const first = entry.response.underlyings[0];
    if (first?.selected_tier && (first.selected_tier === 6000 || first.selected_tier === 8000 || first.selected_tier === 10000)) {
      this.selectedTier.set(first.selected_tier);
    }
  }

  refreshBatchFromHistory(key: string): void {
    const entry = this.batchHistory().find((item) => item.key === key);
    if (!entry) return;
    this.loadBatch(entry.batch, entry.symbol);
  }

  private autoSelectBestPair(chain: UnderlyingChainBatch): void {
    const ce = chain.best_ce?.symbol;
    const pe = chain.best_pe?.symbol;
    if (ce && pe) {
      this.selectPair({
        underlying: chain.underlying,
        underlyingExchange: chain.exchange === 'BFO' ? 'BSE_INDEX' : chain.underlying === 'NIFTY' ? 'NSE_INDEX' : 'NSE',
        optionExchange: chain.exchange,
        ceSymbol: ce,
        peSymbol: pe,
        lotSize: chain.lot_size,
        strike: chain.best_ce?.strike ?? chain.atm_strike,
      });
    }
  }

  selectPair(pair: SelectedPairContext): void {
    this.selectedPair.set(pair);
    this.lateEntryResult.set(null);
    this.evaluateSelectedPair();
  }

  evaluateSelectedPair(): void {
    const pair = this.selectedPair();
    if (!pair) return;
    const wasTriggered = this.isTriggered();
    this.loadingSetup.set(true);
    this.http
      .post<SetupEvaluateResponse>('/api/setup/evaluate', {
        underlying: pair.underlying,
        underlying_exchange: pair.underlyingExchange,
        ce_symbol: pair.ceSymbol,
        pe_symbol: pair.peSymbol,
        option_exchange: pair.optionExchange,
        lot_size: pair.lotSize,
      })
      .subscribe({
        next: (res) => {
          this.setupEval.set(res);
          this.loadingSetup.set(false);
          if (!wasTriggered && res.gate_passed && this.audioEnabled()) {
            this.playChime();
          }
        },
        error: (err) => {
          this.loadingSetup.set(false);
          this.errorMsg.set(err?.error?.detail || 'Setup evaluation failed');
        },
      });
  }

  inspectQuery(query: string): void {
    this.inspectContract(query);
  }

  inspectContract(query: string): void {
    const q = query.trim();
    if (!q) return;
    const wasTriggered = this.isTriggered();
    this.loadingSetup.set(true);
    this.errorMsg.set(null);
    this.lateEntryResult.set(null);
    const params = new HttpParams().set('query', q);
    this.http.get<SetupInspectResponse>('/api/setup/inspect', { params }).subscribe({
      next: (res) => {
        this.inspectResult.set(res);
        this.setupEval.set(res.evaluation);
        this.selectedPair.set({
          underlying: res.underlying,
          underlyingExchange: res.underlying_exchange,
          optionExchange: res.option_exchange,
          ceSymbol: res.ce_symbol,
          peSymbol: res.pe_symbol,
          lotSize: res.lot_size,
          strike: res.strike,
          side: res.side,
        });
        this.recordRecentInspected(q);
        this.loadingSetup.set(false);
        if (!wasTriggered && res.lifecycle.state === 'ENTRY_TRIGGERED' && this.audioEnabled()) {
          this.playChime();
        }
      },
      error: (err) => {
        this.loadingSetup.set(false);
        this.errorMsg.set(err?.error?.detail || `Could not inspect "${q}"`);
      },
    });
  }

  checkLateEntry(currentLtp: number, latestHigherLow?: number): void {
    const t = this.activeTicket();
    const ind = this.setupEval()?.direction_lock === 'CE'
      ? this.setupEval()?.ce_indicators
      : this.setupEval()?.pe_indicators;
    const pair = this.selectedPair();
    if (!t || !pair) return;

    this.http
      .post<LateEntryResponse>('/api/setup/late-entry', {
        symbol: t.symbol,
        trigger_price: t.entry_ref,
        current_ltp: currentLtp,
        structural_sl: t.stop_loss,
        lot_size: pair.lotSize,
        target_2r: t.target_2r,
        ema9: ind?.ema9 ?? null,
        latest_higher_low: latestHigherLow ?? ind?.prev_low ?? null,
      })
      .subscribe({
        next: (res) => this.lateEntryResult.set(res),
        error: (err) => this.errorMsg.set(err?.error?.detail || 'Late-entry check failed'),
      });
  }

  copyTicket(): void {
    const txt = this.copyableTicketText();
    if (!txt || !navigator?.clipboard) return;
    navigator.clipboard.writeText(txt).then(() => {
      this.copiedToast.set(true);
      setTimeout(() => this.copiedToast.set(false), 2000);
    });
  }

  copyTradePlan(): void {
    const txt = this.copyableTradePlanText();
    if (!txt || !navigator?.clipboard) return;
    navigator.clipboard.writeText(txt).then(() => {
      this.copiedPlanToast.set(true);
      setTimeout(() => this.copiedPlanToast.set(false), 2000);
    });
  }

  playChime(): void {
    try {
      const ctx = new AudioContext();
      const now = ctx.currentTime;
      [587.33, 880.0].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(freq, now + idx * 0.14);
        gain.gain.setValueAtTime(0.18, now + idx * 0.14);
        gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.14 + 0.35);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + idx * 0.14);
        osc.stop(now + idx * 0.14 + 0.36);
      });
    } catch {
      // Ignore Web Audio restrictions when tab is unfocused
    }
  }

  private recordBatchHistory(batch: number, symbol: string | undefined, response: ScreenerBatchResponse): void {
    const normalizedSymbol = symbol?.trim().toUpperCase() || undefined;
    const underlyingNames = response.underlyings.map((u) => u.underlying).join(', ');
    const key = normalizedSymbol ? `LOOKUP:${normalizedSymbol}` : `B${batch}`;
    const label = normalizedSymbol
      ? (underlyingNames || normalizedSymbol)
      : (underlyingNames ? `B${batch}: ${underlyingNames}` : `B${batch}`);
    const entry: BatchHistoryEntry = {
      key,
      label,
      batch,
      symbol: normalizedSymbol,
      response,
      timestamp: Date.now(),
    };
    const current = this.batchHistory();
    const idx = current.findIndex((item) => item.key === key);
    const updated = idx >= 0
      ? current.map((item, i) => (i === idx ? entry : item))
      : [...current, entry];
    this.batchHistory.set(updated);
    this.activeHistoryKey.set(key);
    this.writeSessionStorage(SESSION_BATCH_HISTORY_KEY, updated);
  }

  private recordRecentInspected(query: string): void {
    const normalized = query.trim().replace(/\s+/g, ' ').toUpperCase();
    if (!normalized) return;
    const updated = [
      normalized,
      ...this.recentInspected().filter((item) => item !== normalized),
    ].slice(0, MAX_RECENT_INSPECTED);
    this.recentInspected.set(updated);
    this.writeSessionStorage(SESSION_RECENT_INSPECTED_KEY, updated);
  }

  private readSessionBatchHistory(): BatchHistoryEntry[] {
    try {
      if (typeof sessionStorage === 'undefined') return [];
      const raw = sessionStorage.getItem(SESSION_BATCH_HISTORY_KEY);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }

  private readSessionRecentInspected(): string[] {
    try {
      if (typeof sessionStorage === 'undefined') return [];
      const raw = sessionStorage.getItem(SESSION_RECENT_INSPECTED_KEY);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed.slice(0, MAX_RECENT_INSPECTED) : [];
    } catch {
      return [];
    }
  }

  private writeSessionStorage(key: string, value: unknown): void {
    try {
      if (typeof sessionStorage !== 'undefined') {
        sessionStorage.setItem(key, JSON.stringify(value));
      }
    } catch {
      // Ignore storage quota or restricted context errors
    }
  }
}
