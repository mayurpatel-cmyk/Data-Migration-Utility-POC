import { ChangeDetectionStrategy, Component, EventEmitter, Input, Output } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { HistoryFilters } from '../../services/migration-history.service';

export const CRM_OPTIONS: readonly { id: string; name: string }[] = [
  { id: 'zendesk', name: 'Zendesk' },
  { id: 'salesforce', name: 'Salesforce' },
  { id: 'hubspot', name: 'HubSpot' },
  { id: 'zoho', name: 'Zoho CRM' },
  { id: 'csv', name: 'CSV' },
];

@Component({
  selector: 'app-history-filter-bar',
  standalone: true,
  imports: [FormsModule],
  changeDetection: ChangeDetectionStrategy.Default,
  template: `
    <div class="row mb-3">
      <div class="col-sm-12">
        <div class="bg-white p-3 rounded shadow-sm border">
          <div class="row g-2 align-items-end">
            <div class="col-6 col-md-2">
              <label class="form-label small text-muted mb-1">Source CRM</label>
              <select class="form-select form-select-sm" [(ngModel)]="filters.sourceCrm">
                <option [ngValue]="undefined">All sources</option>
                @for (crm of crmOptions; track crm.id) {
                <option [value]="crm.id">{{ crm.name }}</option>
                }
              </select>
            </div>
            <div class="col-6 col-md-2">
              <label class="form-label small text-muted mb-1">Target CRM</label>
              <select class="form-select form-select-sm" [(ngModel)]="filters.targetCrm">
                <option [ngValue]="undefined">All targets</option>
                @for (crm of crmOptions; track crm.id) {
                <option [value]="crm.id">{{ crm.name }}</option>
                }
              </select>
            </div>
            <div class="col-6 col-md-2">
              <label class="form-label small text-muted mb-1">Target Object</label>
              <input type="text" class="form-control form-control-sm" placeholder="e.g. Account"
                [(ngModel)]="filters.targetObject">
            </div>
            <div class="col-6 col-md-2">
              <label class="form-label small text-muted mb-1">From</label>
              <input type="date" class="form-control form-control-sm" [(ngModel)]="filters.startDate">
            </div>
            <div class="col-6 col-md-2">
              <label class="form-label small text-muted mb-1">To</label>
              <input type="date" class="form-control form-control-sm" [(ngModel)]="filters.endDate">
            </div>
            <div class="col-12 col-md-2 d-flex gap-2">
              <button class="btn btn-sm btn-primary flex-fill" [disabled]="busy" (click)="applyFilters()">Apply</button>
              <button class="btn btn-sm btn-outline-secondary" [disabled]="busy" (click)="resetFilters()" title="Reset filters">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"
                  stroke-linecap="round" stroke-linejoin="round">
                  <path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"></path>
                  <path d="M22 21H7"></path>
                  <path d="m5 11 9 9"></path>
                </svg>
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  `,
})
export class HistoryFilterBarComponent {
  /** True while the parent is loading: blocks repeated Apply / Reset clicks from stacking up requests. */
  @Input() busy = false;
  @Output() readonly apply = new EventEmitter<HistoryFilters>();

  readonly crmOptions = CRM_OPTIONS;
  filters: HistoryFilters = {};

  applyFilters(): void {
    this.apply.emit({ ...this.filters });
  }

  resetFilters(): void {
    this.filters = {};
    this.apply.emit({});
  }
}