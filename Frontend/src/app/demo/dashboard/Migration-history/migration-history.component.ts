import { Component, OnDestroy, OnInit, inject, Injector, NgZone, afterNextRender, signal, computed } from '@angular/core';
import { CommonModule, DatePipe, TitleCasePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Subscription, forkJoin } from 'rxjs';
import {
  MigrationApiService,
  MigrationHistoryRecord,
  ValidationHistoryRecord,
  HistoryFilters,
} from '../../../services/migration-history.service';
import { HistoryFilterBarComponent } from './../../../theme/shared/history-filter-bar.component';

type HistoryTab = 'migrations' | 'validations';

@Component({
  selector: 'app-migration-history',
  standalone: true,
  imports: [CommonModule, FormsModule, HistoryFilterBarComponent],
  providers: [DatePipe, TitleCasePipe],
  templateUrl: './migration-history.component.html',
  styleUrls: ['./migration-history.component.scss']
})
export class MigrationHistoryComponent implements OnInit, OnDestroy {
  private migrationApi = inject(MigrationApiService);
  private injector = inject(Injector);
  private zone = inject(NgZone);

  // ==========================================
  // REACTIVE STATE
  // ==========================================
  activeTab = signal<HistoryTab>('migrations');

  migrationLogs = signal<MigrationHistoryRecord[]>([]);
  validationLogs = signal<ValidationHistoryRecord[]>([]);

  isLoading = signal(true);
  errorMessage = signal<string | null>(null);
  lastUpdated = signal<Date | null>(null);

  private filters: HistoryFilters = {};
  private request?: Subscription;

  /** Only show the "Top Errors" column when at least one validation run (on any page) actually has error categories. */
  readonly hasValidationErrors = computed<boolean>(() =>
    this.validationLogs().some(l => (l.error_summary?.length ?? 0) > 0)
  );

  // ==========================================
  // PAGINATION (client-side, per tab)
  // ==========================================
  readonly pageSizeOptions: readonly number[] = [5, 10];
  pageSize = signal<number>(10);
  private pages = signal<Record<HistoryTab, number>>({ migrations: 1, validations: 1 });

  readonly currentTotal = computed<number>(() =>
    this.activeTab() === 'migrations' ? this.migrationLogs().length : this.validationLogs().length
  );

  readonly totalPages = computed<number>(() =>
    Math.max(1, Math.ceil(this.currentTotal() / this.pageSize()))
  );

  readonly currentPage = computed<number>(() => this.clampPage(this.activeTab(), this.currentTotal()));

  readonly pagedMigrations = computed<MigrationHistoryRecord[]>(() => {
    const size = this.pageSize();
    const page = this.clampPage('migrations', this.migrationLogs().length);
    return this.migrationLogs().slice((page - 1) * size, page * size);
  });

  readonly pagedValidations = computed<ValidationHistoryRecord[]>(() => {
    const size = this.pageSize();
    const page = this.clampPage('validations', this.validationLogs().length);
    return this.validationLogs().slice((page - 1) * size, page * size);
  });

  readonly pageStart = computed<number>(() =>
    this.currentTotal() === 0 ? 0 : (this.currentPage() - 1) * this.pageSize() + 1
  );

  readonly pageEnd = computed<number>(() =>
    Math.min(this.currentPage() * this.pageSize(), this.currentTotal())
  );

  readonly visiblePages = computed<number[]>(() => {
    const total = this.totalPages();
    const current = this.currentPage();
    const windowSize = Math.min(5, total);
    const start = Math.max(1, Math.min(current - Math.floor(windowSize / 2), total - windowSize + 1));
    return Array.from({ length: windowSize }, (_, i) => start + i);
  });

  private readonly crmColorMap: Record<string, string> = {
    salesforce: '#00A1E0',
    zendesk: '#17494D',
    hubspot: '#FF7A59',
    zoho: '#E42527',
    csv: '#6c757d',
  };

  ngOnInit(): void {
    this.fetchHistory();
    this.syncPendingReports();
  }

  /** Reports the server queued while the network blocked Supabase get synced now; reload the list if any landed. */
  private syncPendingReports(): void {
    this.migrationApi.syncPendingReports().subscribe({
      next: (res) => { if (res.synced > 0) this.fetchHistory(); },
      error: () => { /* best effort: the server retries on the next report or the next visit */ }
    });
  }

  ngOnDestroy(): void {
    this.request?.unsubscribe();
  }

  // ==========================================
  // DATA LOADING
  // ==========================================
  fetchHistory(): void {
    // Cancel the previous in-flight pair of requests so repeated Apply/Reset clicks can't race each other
    // (an abandoned request failing used to flash the error banner over a perfectly good newer result).
    this.request?.unsubscribe();
    this.isLoading.set(true);
    this.errorMessage.set(null);

    this.request = forkJoin({
      migrations: this.migrationApi.getMigrationHistory(this.filters),
      validations: this.migrationApi.getValidationHistory(this.filters),
    }).subscribe({
      next: ({ migrations, validations }) => {
        this.migrationLogs.set(migrations.history || []);
        this.validationLogs.set(validations.history || []);
        this.pages.set({ migrations: 1, validations: 1 });
        this.isLoading.set(false);
        this.lastUpdated.set(new Date());
        this.reinitIcons();
      },
      error: (err) => {
        console.error('Failed to load history', err);
        this.errorMessage.set('Unable to load audit logs. Please try again later.');
        this.isLoading.set(false);
      }
    });
  }

  onFiltersApplied(filters: HistoryFilters): void {
    this.filters = filters;
    this.fetchHistory();
  }

  setTab(tab: HistoryTab): void {
    this.activeTab.set(tab);
    this.reinitIcons();
  }

  // ==========================================
  // PAGINATION ACTIONS
  // ==========================================
  private clampPage(tab: HistoryTab, total: number): number {
    const totalPages = Math.max(1, Math.ceil(total / this.pageSize()));
    return Math.min(Math.max(1, this.pages()[tab]), totalPages);
  }

  goToPage(page: number): void {
    const target = Math.min(Math.max(1, page), this.totalPages());
    if (target === this.currentPage()) return;
    const tab = this.activeTab();
    this.pages.update(p => ({ ...p, [tab]: target }));
    this.reinitIcons();
  }

  prevPage(): void {
    this.goToPage(this.currentPage() - 1);
  }

  nextPage(): void {
    this.goToPage(this.currentPage() + 1);
  }

  setPageSize(size: number): void {
    const next = Number(size);
    if (!this.pageSizeOptions.includes(next) || next === this.pageSize()) return;
    this.pageSize.set(next);
    this.pages.set({ migrations: 1, validations: 1 });
    this.reinitIcons();
  }

  // ==========================================
  // DISPLAY HELPERS
  // ==========================================
  getCrmIcon(crmName: string | null | undefined): string {
    const crm = (crmName || '').toLowerCase();
    if (crm === 'salesforce') return 'icon-cloud text-primary';
    if (crm === 'zendesk') return 'icon-headphones text-success';
    if (crm === 'hubspot') return 'icon-share-2 text-warning';
    if (crm === 'zoho') return 'icon-layout text-info';
    if (crm === 'csv') return 'icon-file-text text-secondary';
    return 'icon-database text-dark';
  }

  getCrmColor(crmName: string | null | undefined): string {
    return this.crmColorMap[(crmName || '').toLowerCase()] || '#6c757d';
  }

  getCrmBadgeStyle(crmName: string | null | undefined): { [klass: string]: string } {
    const hex = this.getCrmColor(crmName);
    const { r, g, b } = this.hexToRgb(hex);
    return {
      'background-color': `rgba(${r}, ${g}, ${b}, 0.12)`,
      'color': hex,
      'border': `1px solid rgba(${r}, ${g}, ${b}, 0.35)`,
    };
  }

  private hexToRgb(hex: string): { r: number; g: number; b: number } {
    const bigint = parseInt(hex.replace('#', ''), 16);
    return { r: (bigint >> 16) & 255, g: (bigint >> 8) & 255, b: bigint & 255 };
  }

  passRate(log: ValidationHistoryRecord): number {
    if (!log.total_records) return 0;
    return Math.round((log.valid_count / log.total_records) * 1000) / 10;
  }

  topErrorCategories(summary: { category: string; count: number }[] | null | undefined, limit = 2): string {
    if (!summary || summary.length === 0) return '';
    return summary.slice(0, limit).map(s => `${s.category} (${s.count})`).join(', ');
  }

  migrationModeLabel(log: MigrationHistoryRecord): string {
    if (log.migration_mode) return log.migration_mode;
    return (log.source_crm || '').toLowerCase() === 'csv' ? 'CSV / Excel Upload' : 'Direct API Sync';
  }

  migrationModeClass(log: MigrationHistoryRecord): string {
    const mode = (log.migration_mode || '').toLowerCase();
    if (mode.includes('csv')) return 'mode-csv';
    if (mode.includes('staged')) return 'mode-staged';
    if (mode.includes('api')) return 'mode-api';
    return (log.source_crm || '').toLowerCase() === 'csv' ? 'mode-csv' : 'mode-api';
  }

  migrationModeIcon(log: MigrationHistoryRecord): string {
    const mode = (log.migration_mode || '').toLowerCase();
    if (mode.includes('csv')) return 'icon-file-text';
    if (mode.includes('staged')) return 'icon-database';
    if (mode.includes('api')) return 'icon-zap';
    return (log.source_crm || '').toLowerCase() === 'csv' ? 'icon-file-text' : 'icon-zap';
  }

  private reinitIcons(): void {
    afterNextRender(
      () => this.zone.runOutsideAngular(() => {
        const featherLib = (window as any).feather;
        if (featherLib && typeof featherLib.replace === 'function') {
          featherLib.replace();
        }
      }),
      { injector: this.injector }
    );
  }
}