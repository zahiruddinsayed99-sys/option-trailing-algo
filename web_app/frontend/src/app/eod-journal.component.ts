import { ChangeDetectionStrategy, Component, OnInit, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { HttpClient } from '@angular/common/http';

interface JournalTrade {
  timestamp: string;
  symbol: string;
  qty: number;
  entry: number;
  exit: number;
  highest: number;
  stage: string;
  reason: string;
  gross_pnl: number;
  charges: number;
  net_pnl: number;
  mfe_pts: number;
  mfe_rs: number;
  mfe_r: number | null;
  initial_sl?: number;
  initial_r_pts?: number;
}

interface JournalReport {
  date: string;
  summary: {
    total_trades: number;
    gross_pnl: number;
    charges: number;
    net_pnl: number;
    avg_mfe_r: number | null;
    rate_limit_hits: number;
  };
  trades: JournalTrade[];
  reject_reasons: Record<string, number>;
  rate_limits: {
    total: number;
    by_endpoint: Record<string, number>;
  };
  broker_snapshot?: {
    broker_status?: string;
    total_orders_count?: number;
  };
}

@Component({
  selector: 'app-eod-journal',
  standalone: true,
  imports: [CommonModule],
  changeDetection: ChangeDetectionStrategy.OnPush,
  styles: [`
    .journal-wrap { padding: 14px 18px 28px; display: flex; flex-direction: column; gap: 14px; }
    .journal-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
    .journal-bar select {
      background: var(--bg-card, #141b26); color: inherit;
      border: 1px solid var(--border, #263244); border-radius: 6px; padding: 6px 10px; font-size: 13px;
    }
    .kpi-grid { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 10px; }
    .kpi-card {
      background: var(--bg-card, #141b26); border: 1px solid var(--border, #263244);
      border-radius: 8px; padding: 10px 12px;
    }
    .kpi-label { font-size: 11px; opacity: 0.7; text-transform: uppercase; letter-spacing: 0.04em; }
    .kpi-val { font-size: 18px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }
    .pos { color: #22c55e; }
    .neg { color: #ef4444; }
    .warn { color: #f59e0b; }
    .panel {
      background: var(--bg-card, #141b26); border: 1px solid var(--border, #263244);
      border-radius: 8px; padding: 12px 14px;
    }
    .panel h3 { margin: 0 0 10px; font-size: 13px; font-weight: 600; opacity: 0.9; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
    th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--border, #263244); }
    th { opacity: 0.7; font-weight: 500; }
    .two-col { display: grid; grid-template-columns: 1.4fr 1fr; gap: 12px; }
    .kv-row { display: flex; justify-content: space-between; font-size: 12px; padding: 4px 0; border-bottom: 1px dashed rgba(148,163,184,0.18); }
    .err-msg { color: #ef4444; font-size: 12px; }
  `],
  template: `
    <div class="journal-wrap">
      <div class="journal-bar">
        <div style="display:flex;align-items:center;gap:10px;">
          <strong>EOD Archive & Trade Post-Mortem</strong>
          @if (dates().length > 0) {
            <select [value]="selectedDate()" (change)="onDateChange($event)">
              @for (d of dates(); track d) {
                <option [value]="d">{{ d }}</option>
              }
            </select>
          }
        </div>
        @if (report()?.broker_snapshot?.broker_status; as bs) {
          <span class="badge badge-green">Broker: {{ bs }}</span>
        }
      </div>

      @if (error()) {
        <div class="err-msg">{{ error() }}</div>
      }

      @if (loading()) {
        <div style="opacity:0.7;font-size:13px;">Loading EOD archive...</div>
      } @else {
        @if (report(); as r) {
          <div class="kpi-grid">
            <div class="kpi-card">
              <div class="kpi-label">Total Trades</div>
              <div class="kpi-val">{{ r.summary.total_trades }}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Gross PnL</div>
              <div class="kpi-val" [class.pos]="r.summary.gross_pnl > 0" [class.neg]="r.summary.gross_pnl < 0">
                ₹{{ r.summary.gross_pnl.toFixed(2) }}
              </div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Charges</div>
              <div class="kpi-val warn">₹{{ r.summary.charges.toFixed(2) }}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Net PnL</div>
              <div class="kpi-val" [class.pos]="r.summary.net_pnl > 0" [class.neg]="r.summary.net_pnl < 0">
                ₹{{ r.summary.net_pnl.toFixed(2) }}
              </div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">Avg MFE (R)</div>
              <div class="kpi-val">{{ r.summary.avg_mfe_r !== null ? (r.summary.avg_mfe_r + 'R') : '—' }}</div>
            </div>
            <div class="kpi-card">
              <div class="kpi-label">429 Hits</div>
              <div class="kpi-val" [class.warn]="r.summary.rate_limit_hits > 0">{{ r.summary.rate_limit_hits }}</div>
            </div>
          </div>

          <div class="panel">
            <h3>Executed Trades ({{ r.date }})</h3>
            @if (r.trades.length === 0) {
              <div style="opacity:0.7;font-size:12px;">No executed trades recorded in archive.</div>
            } @else {
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Symbol</th>
                    <th>Qty</th>
                    <th>Entry</th>
                    <th>Exit</th>
                    <th>Peak (MFE)</th>
                    <th>MFE (R)</th>
                    <th>Reason</th>
                    <th>Gross</th>
                    <th>Charges</th>
                    <th>Net</th>
                  </tr>
                </thead>
                <tbody>
                  @for (t of r.trades; track t.timestamp + t.symbol) {
                    <tr>
                      <td>{{ t.timestamp }}</td>
                      <td><strong>{{ t.symbol }}</strong></td>
                      <td>{{ t.qty }}</td>
                      <td>₹{{ t.entry.toFixed(2) }}</td>
                      <td>₹{{ t.exit.toFixed(2) }}</td>
                      <td>₹{{ t.highest.toFixed(2) }} (+{{ t.mfe_pts.toFixed(2) }})</td>
                      <td>{{ t.mfe_r !== null ? (t.mfe_r + 'R') : '—' }}</td>
                      <td>{{ t.reason }}</td>
                      <td [class.pos]="t.gross_pnl > 0" [class.neg]="t.gross_pnl < 0">₹{{ t.gross_pnl.toFixed(2) }}</td>
                      <td class="warn">₹{{ t.charges.toFixed(2) }}</td>
                      <td [class.pos]="t.net_pnl > 0" [class.neg]="t.net_pnl < 0"><strong>₹{{ t.net_pnl.toFixed(2) }}</strong></td>
                    </tr>
                  }
                </tbody>
              </table>
            }
          </div>

          <div class="two-col">
            <div class="panel">
              <h3>Telemetry Reject Reasons</h3>
              @if (objectEntries(r.reject_reasons).length === 0) {
                <div style="opacity:0.7;font-size:12px;">No rejections logged.</div>
              } @else {
                @for (item of objectEntries(r.reject_reasons); track item[0]) {
                  <div class="kv-row">
                    <span>{{ item[0] }}</span>
                    <strong class="tabular-nums">{{ item[1] }}</strong>
                  </div>
                }
              }
            </div>

            <div class="panel">
              <h3>429 Rate Limits by Endpoint</h3>
              @if (objectEntries(r.rate_limits.by_endpoint).length === 0) {
                <div style="opacity:0.7;font-size:12px;">Zero rate-limit warnings.</div>
              } @else {
                @for (item of objectEntries(r.rate_limits.by_endpoint); track item[0]) {
                  <div class="kv-row">
                    <span>{{ item[0] }}</span>
                    <strong class="tabular-nums warn">{{ item[1] }}</strong>
                  </div>
                }
              }
            </div>
          </div>
        }
      }
    </div>
  `,
})
export class EodJournalComponent implements OnInit {
  private readonly http = inject(HttpClient);

  dates = signal<string[]>([]);
  selectedDate = signal<string>('');
  report = signal<JournalReport | null>(null);
  loading = signal<boolean>(false);
  error = signal<string | null>(null);

  ngOnInit(): void {
    this.http.get<{ dates: string[] }>('/api/journal/dates').subscribe({
      next: (res) => {
        const list = res.dates || [];
        this.dates.set(list);
        if (list.length > 0) {
          this.loadDate(list[0]);
        }
      },
      error: () => this.error.set('Failed to load EOD archive dates.'),
    });
  }

  onDateChange(ev: Event): void {
    const val = (ev.target as HTMLSelectElement).value;
    if (val) this.loadDate(val);
  }

  loadDate(dateStr: string): void {
    this.selectedDate.set(dateStr);
    this.loading.set(true);
    this.error.set(null);
    this.http.get<JournalReport>(`/api/journal/${encodeURIComponent(dateStr)}`).subscribe({
      next: (rep) => {
        this.report.set(rep);
        this.loading.set(false);
      },
      error: () => {
        this.error.set(`Failed to load EOD report for ${dateStr}.`);
        this.loading.set(false);
      },
    });
  }

  objectEntries(obj: Record<string, number> | undefined): [string, number][] {
    return obj ? Object.entries(obj).sort((a, b) => b[1] - a[1]) : [];
  }
}