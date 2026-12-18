import { ChangeDetectionStrategy, Component, OnInit, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { CockpitStore } from './services/cockpit.store';
import { EodJournalComponent } from './eod-journal.component';
import { HtfLevelsInfo, StrikeContractQuote, UnderlyingChainBatch } from './models/cockpit.models';

const THEME_STORAGE_KEY = 'swingpilot_theme';

@Component({
  selector: 'app-root',
  standalone: true,
  imports: [CommonModule, FormsModule, EodJournalComponent],
  templateUrl: './app.component.html',
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class AppComponent implements OnInit {
  readonly store = inject(CockpitStore);

  theme = signal<'dark' | 'light'>(this.readStoredTheme());
  activeTab = signal<'cockpit' | 'journal'>('cockpit');
  symbolSearch = signal('');
  inspectInput = signal('nifty 26000 ce');
  lateLtpInput = signal<number | null>(null);
  lateHigherLowInput = signal<number | null>(null);

  readonly lifecycleSteps = [
    { key: 'TREND', label: 'Trend' },
    { key: 'PULLBACK', label: 'Pullback' },
    { key: 'ENTRY', label: 'Entry' },
    { key: 'R1', label: '+1R' },
    { key: 'R2', label: '+2R' },
    { key: 'R3', label: '+3R' },
  ];

  ngOnInit(): void {
    this.applyTheme(this.theme());
    this.store.loadHealth();
    this.store.loadRegime();
  }

  toggleTheme(): void {
    const next: 'dark' | 'light' = this.theme() === 'dark' ? 'light' : 'dark';
    this.theme.set(next);
    this.applyTheme(next);
    if (typeof localStorage !== 'undefined') {
      localStorage.setItem(THEME_STORAGE_KEY, next);
    }
  }

  private readStoredTheme(): 'dark' | 'light' {
    if (typeof localStorage === 'undefined') return 'dark';
    return localStorage.getItem(THEME_STORAGE_KEY) === 'light' ? 'light' : 'dark';
  }

  private applyTheme(mode: 'dark' | 'light'): void {
    if (typeof document !== 'undefined') {
      document.documentElement.setAttribute('data-theme', mode);
    }
  }

  onFindBatch(batch: number): void {
    this.store.loadBatch(batch);
  }

  onNextBatch(): void {
    this.store.loadBatch(this.store.activeBatch() + 1);
  }

  onSymbolSearch(): void {
    const sym = this.symbolSearch().trim();
    if (!sym) return;
    this.store.loadBatch(0, sym);
  }

  onInspectSubmit(): void {
    this.store.inspectContract(this.inspectInput());
  }

  onRestoreHistory(key: string): void {
    this.store.restoreBatchFromHistory(key);
  }

  onRefreshHistory(key: string, event: Event): void {
    event.stopPropagation();
    this.store.refreshBatchFromHistory(key);
  }

  onQuickInspectRecent(query: string): void {
    this.inspectInput.set(query);
    this.store.inspectContract(query);
  }

  onInspectSide(
    chain: UnderlyingChainBatch,
    ce: StrikeContractQuote | null,
    pe: StrikeContractQuote | null,
    strike: number,
    side: 'CE' | 'PE',
  ): void {
    const target = side === 'CE' ? ce : pe;
    if (!this.isInActiveTier(target)) return;

    const query = `${chain.underlying} ${strike} ${side}`;
    this.inspectInput.set(query);
    this.store.selectedPair.set({
      underlying: chain.underlying,
      underlyingExchange:
        chain.exchange === 'BFO' ? 'BSE_INDEX' : chain.underlying === 'NIFTY' ? 'NSE_INDEX' : 'NSE',
      optionExchange: chain.exchange,
      ceSymbol: ce?.symbol ?? '',
      peSymbol: pe?.symbol ?? '',
      lotSize: chain.lot_size,
      strike,
      side,
    });
    this.store.inspectContract(query);
  }

  onSelectTier(tier: 6000 | 8000 | 10000): void {
    this.store.selectedTier.set(tier);
  }

  isInActiveTier(c: StrikeContractQuote | null): boolean {
    if (!c || !c.liquid) return false;
    const t = this.store.selectedTier();
    if (t === 6000) return c.tier_6k;
    if (t === 8000) return c.tier_8k;
    return c.tier_10k;
  }

  onPickRow(chain: UnderlyingChainBatch, ce: StrikeContractQuote | null, pe: StrikeContractQuote | null, strike: number): void {
    if (!ce?.symbol || !pe?.symbol) return;
    this.store.selectPair({
      underlying: chain.underlying,
      underlyingExchange:
        chain.exchange === 'BFO' ? 'BSE_INDEX' : chain.underlying === 'NIFTY' ? 'NSE_INDEX' : 'NSE',
      optionExchange: chain.exchange,
      ceSymbol: ce.symbol,
      peSymbol: pe.symbol,
      lotSize: chain.lot_size,
      strike,
    });
  }

  activeStepIndex(): number {
    const lc = this.store.inspectResult()?.lifecycle;
    const gatePassed = this.store.setupEval()?.gate_passed ?? false;
    if (lc) {
      if (lc.state === 'STALE_BLOCKED') return -1;
      if (lc.state === 'RUNNING_PROFIT') {
        const r = lc.r_multiple ?? 0;
        if (r >= 3) return 5;
        return r >= 2 ? 4 : 3;
      }
      if (lc.state === 'RUNNING_VIRTUAL' || lc.state === 'ENTRY_TRIGGERED' || lc.state === 'TRIGGERED') return 2;
      if (lc.state === 'WAITING_FOR_ENTRY' || lc.state === 'READY' || lc.state === 'WATCH_ZONE') return 1;
      if (lc.state === 'TREND_ALIGNED') return 0;
    }
    if (gatePassed) return 2;
    if ((this.store.setupEval()?.direction_lock ?? 'NONE') !== 'NONE') return 1;
    return -1;
  }

  passedGatesCount(conditions: ReadonlyArray<{ passed: boolean }> | null | undefined): number {
    if (!conditions?.length) return 0;
    return conditions.filter((c) => c.passed).length;
  }

  gateProgressPercent(conditions: ReadonlyArray<{ passed: boolean }> | null | undefined): number {
    if (!conditions?.length) return 0;
    return Math.round((this.passedGatesCount(conditions) / conditions.length) * 100);
  }

  formatOi(oi: number | null | undefined): string {
    if (oi == null || !Number.isFinite(oi)) return '—';
    if (oi >= 100000) return `${(oi / 100000).toFixed(1)}L`;
    if (oi >= 1000) return `${(oi / 1000).toFixed(1)}K`;
    return String(Math.round(oi));
  }

  formatDelta(delta: number | null | undefined): string {
    if (delta == null || !Number.isFinite(delta)) return '—';
    return delta.toFixed(2);
  }

  formatIv(iv: number | null | undefined): string {
    if (iv == null || !Number.isFinite(iv)) return '—';
    return `${(iv * 100).toFixed(2)}%`;
  }

  freshnessDotColor(status: string | undefined): string {
    if (status === 'FRESH') return 'var(--green)';
    if (status === 'STALE') return 'var(--amber)';
    if (status === 'MISSING') return 'var(--red)';
    return 'transparent';
  }

  isHtfAligned(htf: HtfLevelsInfo | null | undefined): boolean {
    if (!htf) return false;
    return Boolean(htf.htf_aligned ?? htf.aligned);
  }

  freshnessBadgeClass(status: string | undefined): string {
    if (status === 'FRESH') return 'badge-green';
    if (status === 'STALE') return 'badge-amber';
    if (status === 'MISSING') return 'badge-red';
    return 'badge-muted';
  }

  buyerRegimeBadgeClass(verdict: string | undefined): string {
    if (verdict === 'FAVORABLE') return 'badge-green';
    if (verdict === 'SELECTIVE') return 'badge-amber';
    if (verdict === 'AVOID') return 'badge-red';
    return 'badge-muted';
  }

  onCheckLateEntry(): void {
    const ltp = this.lateLtpInput();
    if (!ltp || ltp <= 0) return;
    this.store.checkLateEntry(ltp, this.lateHigherLowInput() ?? undefined);
  }
}
