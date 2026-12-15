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

@Injectable({ providedIn: 'root' })
export class CockpitStore {
  private readonly http = inject(HttpClient);

  readonly health = signal<HealthResponse | null>(null);
  readonly regime = signal<RegimeResponse | null>(null);
  readonly batchData = signal<ScreenerBatchResponse | null>(null);
  readonly activeBatch = signal<number>(0);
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

  readonly isTriggered = computed(() => {
    const evalState = this.setupEval()?.gate_passed ?? false;
    const lifecycleState = this.inspectResult()?.lifecycle.state === 'ENTRY_TRIGGERED';
    return evalState || lifecycleState;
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
}
