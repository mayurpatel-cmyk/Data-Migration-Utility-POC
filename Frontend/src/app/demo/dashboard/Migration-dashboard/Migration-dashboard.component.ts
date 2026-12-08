import { Component, ElementRef, NgZone, OnDestroy, OnInit, ViewChild, computed, inject, signal } from '@angular/core';
import { CommonModule, DatePipe, TitleCasePipe } from '@angular/common';
import { Subscription } from 'rxjs';
import { Chart, ChartConfiguration, registerables } from 'chart.js';
import ChartDataLabels from 'chartjs-plugin-datalabels';
import { MigrationApiService, AnalyticsSummary, HistoryFilters } from '../../../services/migration-history.service';
import { HistoryFilterBarComponent } from './../../../theme/shared/history-filter-bar.component';

Chart.register(...registerables, ChartDataLabels);
// Datalabels are opt-in per chart so charts that don't configure them never render stray labels.
Chart.defaults.set('plugins.datalabels', { display: false });

type ChartKey = 'trend' | 'object' | 'pathway' | 'error';

interface KpiCard {
  icon: string;
  label: string;
  value: string;
  sublabel: string;
  accent: 'primary' | 'success' | 'danger' | 'info' | 'warning';
}

const LEGEND = { position: 'bottom', labels: { boxWidth: 12, padding: 16, font: { size: 11 } } } as const;
const TOOLTIP = { padding: 10, boxPadding: 4 } as const;
const PALETTE = ['#0d6efd', '#198754', '#fd7e14', '#6f42c1', '#20c997', '#dc3545', '#ffc107', '#0dcaf0', '#6610f2', '#d63384'];

@Component({
  selector: 'app-migration-dashboard',
  standalone: true,
  imports: [CommonModule, HistoryFilterBarComponent],
  providers: [DatePipe, TitleCasePipe],
  templateUrl: './migration-dashboard.component.html',
  styleUrls: ['./migration-dashboard.component.scss']
})
export class MigrationDashboardComponent implements OnInit, OnDestroy {
  private readonly migrationApi = inject(MigrationApiService);
  private readonly titleCasePipe = inject(TitleCasePipe);
  private readonly zone = inject(NgZone);

  // ------------------------------------------------------------------
  // Canvas lifecycle.
  // Each canvas lives inside an @if branch, so it is created/destroyed whenever the template swaps between the
  // skeleton, the empty state and the charts. A setter-based @ViewChild is told about every one of those swaps,
  // which means a chart is always (re)built against the canvas that is actually in the DOM -- no timers, no
  // "render after next paint" guesswork, no stale canvas references after a filter reset.
  // ------------------------------------------------------------------
  private readonly canvases: Partial<Record<ChartKey, HTMLCanvasElement>> = {};
  private readonly charts: Partial<Record<ChartKey, Chart>> = {};

  @ViewChild('trendCanvas') set trendCanvas(ref: ElementRef<HTMLCanvasElement> | undefined) { this.bindCanvas('trend', ref); }
  @ViewChild('objectCanvas') set objectCanvas(ref: ElementRef<HTMLCanvasElement> | undefined) { this.bindCanvas('object', ref); }
  @ViewChild('pathwayCanvas') set pathwayCanvas(ref: ElementRef<HTMLCanvasElement> | undefined) { this.bindCanvas('pathway', ref); }
  @ViewChild('errorCanvas') set errorCanvas(ref: ElementRef<HTMLCanvasElement> | undefined) { this.bindCanvas('error', ref); }

  private readonly builders: Record<ChartKey, (a: AnalyticsSummary) => ChartConfiguration<any> | null> = {
    trend: a => this.trendConfig(a),
    object: a => this.objectConfig(a),
    pathway: a => this.pathwayConfig(a),
    error: a => this.errorConfig(a),
  };

  // ------------------------------------------------------------------
  // State
  // ------------------------------------------------------------------
  analytics = signal<AnalyticsSummary | null>(null);
  isAnalyticsLoading = signal(true);
  analyticsErrorMessage = signal<string | null>(null);
  lastUpdated = signal<Date | null>(null);

  private filters: HistoryFilters = {};
  private request?: Subscription;

  readonly kpiCards = computed<KpiCard[]>(() => {
    const analytics = this.analytics();
    if (!analytics) return [];
    const o = analytics.overview;
    const n = (v: number) => (v ?? 0).toLocaleString();
    return [
      { icon: 'icon-upload-cloud', label: 'Migrations Run', value: n(o.totalMigrations), sublabel: `${n(o.totalRecordsMigrated)} records total`, accent: 'primary' },
      { icon: 'icon-check-circle', label: 'Success Rate', value: `${o.successRate}%`, sublabel: `${n(o.totalSuccess)} succeeded`, accent: 'success' },
      { icon: 'icon-alert-circle', label: 'Failed Records', value: n(o.totalErrors), sublabel: 'across all migrations', accent: 'danger' },
      { icon: 'icon-check-square', label: 'Validation Runs', value: n(o.totalValidationRuns), sublabel: `${n(o.totalValidated)} records checked`, accent: 'info' },
      { icon: 'icon-shield', label: 'Validation Pass Rate', value: `${o.validationPassRate}%`, sublabel: `${n(o.totalInvalid)} invalid found`, accent: 'primary' },
    ];
  });

  readonly hasChartData = computed<boolean>(() => {
    const a = this.analytics();
    return !!a && (a.trend.length > 0 || a.byObject.length > 0 || a.byPathway.length > 0 || a.topErrors.length > 0);
  });

  ngOnInit(): void {
    this.fetchAnalytics();
  }

  ngOnDestroy(): void {
    this.request?.unsubscribe();
    (Object.keys(this.charts) as ChartKey[]).forEach(k => this.destroyChart(k));
  }

  onFiltersApplied(filters: HistoryFilters): void {
    this.filters = filters;
    this.fetchAnalytics();
  }

  fetchAnalytics(): void {
    // Cancel any in-flight request: rapid Apply / Clear clicks can no longer resolve out of order and
    // overwrite the newest result (or surface an error from a request the user already abandoned).
    this.request?.unsubscribe();
    this.isAnalyticsLoading.set(true);
    this.analyticsErrorMessage.set(null);

    this.request = this.migrationApi.getAnalyticsSummary(this.filters).subscribe({
      next: (res) => {
        this.analytics.set(res);
        this.lastUpdated.set(new Date());
        this.isAnalyticsLoading.set(false);
      },
      error: (err) => {
        console.error('Failed to load analytics summary', err);
        this.analytics.set(null);
        this.analyticsErrorMessage.set('Unable to load analytics right now.');
        this.isAnalyticsLoading.set(false);
      }
    });
  }

  // ==========================================
  // CHART PLUMBING
  // ==========================================
  private bindCanvas(key: ChartKey, ref: ElementRef<HTMLCanvasElement> | undefined): void {
    const canvas = ref?.nativeElement;
    if (this.canvases[key] === canvas && (canvas === undefined || this.charts[key])) return;

    this.destroyChart(key);
    this.canvases[key] = canvas;

    const data = this.analytics();
    if (!canvas || !data) return;

    const config = this.builders[key](data);
    if (!config) return;
    this.zone.runOutsideAngular(() => {
      this.charts[key] = new Chart(canvas, config);
    });
  }

  private destroyChart(key: ChartKey): void {
    this.charts[key]?.destroy();
    delete this.charts[key];
  }

  // ==========================================
  // CHART CONFIGS
  // ==========================================
  private trendConfig(a: AnalyticsSummary): ChartConfiguration<'line'> | null {
    const trend = a.trend;
    if (trend.length === 0) return null;

    const isSingleDay = trend.length === 1;
    const pointRadius = isSingleDay ? 7 : 2;
    const pointHoverRadius = isSingleDay ? 9 : 4;
    const series = (label: string, data: number[], color: string, extra: object = {}) => ({
      label, data, borderColor: color, backgroundColor: color + '1F', tension: 0.3,
      pointRadius, pointHoverRadius, pointBackgroundColor: color, ...extra,
    });

    return {
      type: 'line',
      data: {
        labels: trend.map(t => t.date),
        datasets: [
          series('Migrated (Success)', trend.map(t => t.success), '#198754', { fill: true }),
          series('Migrated (Errors)', trend.map(t => t.errors), '#dc3545', { fill: true }),
          series('Validated (Valid)', trend.map(t => t.valid), '#0d6efd', { borderDash: [5, 4] }),
          series('Validated (Invalid)', trend.map(t => t.invalid), '#fd7e14', { borderDash: [5, 4] }),
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: LEGEND, tooltip: TOOLTIP, datalabels: { display: false } },
        scales: {
          x: { ticks: { maxTicksLimit: 10, autoSkip: true }, grid: { display: false }, offset: isSingleDay },
          y: { beginAtZero: true, ticks: { precision: 0 } },
        },
      },
    };
  }

  private objectConfig(a: AnalyticsSummary): ChartConfiguration<'bar'> | null {
    const rows = a.byObject.slice(0, 8);
    if (rows.length === 0) return null;

    // Grouped (not stacked) bars with dark labels above each bar: a stacked bar with white labels made every
    // small segment's count unreadable (white text spilling onto the white card background).
    return {
      type: 'bar',
      data: {
        labels: rows.map(r => r.object),
        datasets: [
          { label: 'Success', data: rows.map(r => r.success), backgroundColor: '#198754', borderRadius: 4, maxBarThickness: 36 },
          { label: 'Errors', data: rows.map(r => r.errors), backgroundColor: '#dc3545', borderRadius: 4, maxBarThickness: 36 },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        layout: { padding: { top: 22 } },
        plugins: {
          legend: LEGEND,
          tooltip: TOOLTIP,
          datalabels: {
            display: ctx => (ctx.dataset.data[ctx.dataIndex] as number) > 0,
            color: '#212529',
            font: { size: 11, weight: 'bold' },
            anchor: 'end',
            align: 'end',
            clamp: true,
            formatter: (v: number) => v.toLocaleString(),
          },
        },
        scales: {
          x: { grid: { display: false }, ticks: { autoSkip: false, maxRotation: 40, minRotation: 0 } },
          y: { beginAtZero: true, grace: '10%', ticks: { precision: 0 } },
        },
      },
    };
  }

  private pathwayConfig(a: AnalyticsSummary): ChartConfiguration<'doughnut'> | null {
    const rows = a.byPathway;
    if (rows.length === 0) return null;
    const total = rows.reduce((sum, r) => sum + r.totalRecords, 0);

    return {
      type: 'doughnut',
      data: {
        labels: rows.map(r => `${this.titleCasePipe.transform(r.sourceCrm)} \u2192 ${this.titleCasePipe.transform(r.targetCrm)}`),
        datasets: [{
          data: rows.map(r => r.totalRecords),
          backgroundColor: rows.map((_, i) => PALETTE[i % PALETTE.length]),
          borderWidth: 2,
          borderColor: '#ffffff',
          hoverOffset: 6,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        cutout: '58%',
        plugins: {
          legend: { ...LEGEND, labels: { ...LEGEND.labels, padding: 12 } },
          tooltip: {
            ...TOOLTIP,
            callbacks: {
              label: (ctx) => {
                const value = (ctx.parsed as number) ?? 0;
                const pct = total ? ((value / total) * 100).toFixed(1) : '0.0';
                return `${ctx.label}: ${value.toLocaleString()} records (${pct}%)`;
              },
            },
          },
          datalabels: {
            display: true,
            color: '#fff',
            font: { size: 11, weight: 'bold' },
            textStrokeColor: 'rgba(0,0,0,0.55)',
            textStrokeWidth: 3,
            formatter: (value: number) => {
              const pct = total ? (value / total) * 100 : 0;
              return pct < 4 ? '' : `${value.toLocaleString()}\n(${pct.toFixed(1)}%)`;
            },
          },
        },
      },
    };
  }

  private errorConfig(a: AnalyticsSummary): ChartConfiguration<'bar'> | null {
    const rows = a.topErrors;
    if (rows.length === 0) return null;

    return {
      type: 'bar',
      data: {
        labels: rows.map(r => r.category),
        datasets: [{ label: 'Occurrences', data: rows.map(r => r.count), backgroundColor: '#dc3545', borderRadius: 4, maxBarThickness: 28 }],
      },
      options: {
        indexAxis: 'y',
        responsive: true,
        maintainAspectRatio: false,
        layout: { padding: { right: 44 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...TOOLTIP,
            callbacks: {
              afterLabel: (ctx) => {
                const sample = rows[ctx.dataIndex]?.sample;
                return sample ? `e.g. "${sample}"` : '';
              },
            },
          },
          datalabels: {
            display: true,
            color: '#212529',
            font: { size: 11, weight: 'bold' },
            anchor: 'end',
            align: 'end',
            clamp: true,
            formatter: (v: number) => v.toLocaleString(),
          },
        },
        scales: {
          x: { beginAtZero: true, grace: '8%', ticks: { precision: 0 }, grid: { display: true } },
          y: { grid: { display: false } },
        },
      },
    };
  }
}