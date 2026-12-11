import { Component, OnInit, OnDestroy, NgZone, inject, ChangeDetectorRef, HostListener } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { CardComponent } from 'src/app/theme/shared/components/card/card.component';
import { ToastrService } from 'ngx-toastr';
import { Router } from '@angular/router';
import { firstValueFrom } from 'rxjs';
import Swal from 'sweetalert2';

import { ValidationApiService } from 'src/app/services/validation-api.service';
import { MigrationService } from 'src/app/services/migration.service';
import { DataTransferService } from 'src/app/services/data-transfer.service';
import { AuthService } from '../../Services/auth.service';
import { MappingApiService } from 'src/app/services/mapping-api.service';

interface ValidationJob {
  sheetName: string;
  targetObject: string;
  rawData: any[];
  csvHeaders: string[];
  mappings: any[];
  dedupeKey: string;
  operationMode: string;
  sourceFileId?: string;
  results?: any;
  errorMessage?: string;
  status?: 'pending' | 'validating' | 'done' | 'error';
  progress?: ValidationProgress;
}

interface ValidationProgress {
  phase?: string;
  phaseLabel?: string;
  percent?: number | null;
  rowsProcessed?: number;
  rowsTotal?: number | null;
  rowsPerSecond?: number;
  etaSeconds?: number;
  validCount?: number;
  invalidCount?: number;
}

@Component({
  selector: 'app-data-validation',
  standalone: true,
  imports: [CommonModule, FormsModule, CardComponent],
  templateUrl: './data-validation.component.html'
})
export class DataValidationComponent implements OnInit, OnDestroy {
  private toastr = inject(ToastrService);
  private router = inject(Router);
  private validationApi = inject(ValidationApiService);
  private migrationService = inject(MigrationService);
  private dataTransfer = inject(DataTransferService);
  private authService = inject(AuthService);
  private cdr = inject(ChangeDetectorRef);
  private mappingApi = inject(MappingApiService);

  currentStep = 1;
  selectedFile: File | null = null;
  stagedFileId: string | null = null;
  isStagingFile = false;
  fileUploadProgress = 0;
  availableSheets: string[] = [];
  allHeadersMap: { [sheetName: string]: string[] } = {};

  // Current Form State
  selectedSheetName = '';
  csvHeaders: string[] = [];
  rawData: any[] = [];
  sfObjects: any[] = [];
  selectedObject = '';
  sfFields: any[] = [];
  dedupeKey = '';
  operationMode: string = 'insert';
  selectedDateFormat = '';
  targetCrmId: string = 'salesforce';

  mappings: { csvField: string, sfField: string, type: string, isActive?: boolean, isDropdownOpen?: boolean, searchQuery?: string, dateFormat?: string, massUpdateValue?: string,
    isRequired?: boolean, picklistValues?: string[],
    syncPicklistValues?: boolean,
    parentObjectName?: string,
    relationalExtIdField?: string,
    isLoadingParentFields?: boolean,
    isParentDropdownOpen?: boolean,
    parentSearchQuery?: string,
    maxLength?: number,
    _isAiProcessing?: boolean,
    _mappedBy?: 'rule' | 'ai'
   }[] = [];

  // AI Auto-Map / Review Panel State
  isAutoMapping = false;
  autoMapProgress = { current: 0, total: 0 };
  showReviewPanel = false;
  reviewPanelMinimized = false;
  reviewPanelExpanded = false;
  reviewFilter: 'mapped' | 'unmapped' | 'ignored' = 'mapped';
  reviewSearch = '';
  reviewSourceFilter: 'all' | 'rule' | 'ai' | 'manual' = 'all';
  readonly reviewPanelDefaultWidth = 920;
  readonly reviewPanelDefaultHeight = 640;
  reviewPanelTop = 80;
  reviewPanelLeft = 80;
  reviewPanelDragging = false;
  private reviewPanelMoved = false;
  private reviewPanelDragStart = { x: 0, y: 0 };
  private reviewPanelDragOffset = { x: 0, y: 0 };
  private reviewUsedTargets = new Set<string>();
  private zone = inject(NgZone);
  private destroyed = false;
  private stopReviewDrag: (() => void) | null = null;

   // Dropdown UI Trackers
  isObjectDropdownOpen = false;
  objectSearchQuery = '';
  isLoadingObjects = false;

  parentObjectFieldsCache: { [objectName: string]: any[] } = {};

  // Queue State
  validationQueue: ValidationJob[] = [];
  isValidating = false;
  activeValidationJobId: string | null = null;
  isCancellingValidation = false;
  aggregateStats = { total: 0, valid: 0, invalid: 0, duplicates: 0 };
  showingValidPreview: { [key: number]: boolean } = {};
  selectedErrorJobIndex: number = -1;
  errorCurrentPage: number = 1;
  errorPageSize: number = 50;

  toggleValidPreview(index: number) {
    this.showingValidPreview[index] = !this.showingValidPreview[index];
  }

  getPreviewRecords(records: any[]): any[] {
    return records ? records.slice(0, 50) : [];
  }

  ngOnInit() {
    const navState = history.state;
    this.targetCrmId = navState?.targetCrm || localStorage.getItem('target_crm_slot') || 'salesforce';
    
    localStorage.setItem('target_crm_slot', this.targetCrmId);
    localStorage.setItem('source_crm_slot', 'csv');

    setTimeout(() => {
      if (this.authService.isLoggedIn()) {
        this.loadTargetObjects();
      } else {
        this.router.navigate(['/login']);
      }
    }, 0);
  }

  private loadTargetObjects() {
    this.isLoadingObjects = true;
    this.cdr.detectChanges();

    this.migrationService.getAllObjects(this.targetCrmId, 'target').subscribe({
      next: (objects: any) => {
        this.sfObjects = Array.isArray(objects) ? objects : (objects.objects || objects.data || []);
        this.sfObjects.sort((a, b) => (a.label || a.name || '').localeCompare(b.label || b.name || ''));
        this.isLoadingObjects = false;
        this.cdr.detectChanges();
      },
      error: (err) => {
        this.isLoadingObjects = false;
        if (err.status === 401) {
          this.toastr.error('Session expired. Please log in again.');
          this.router.navigate(['/login']);
        } else {
          this.toastr.error(`Could not load objects for ${this.targetCrmId.toUpperCase()}.`, 'API Error');
        }
        this.cdr.detectChanges();
      }
    });
  }

  @HostListener('document:click', ['$event'])
  clickout(event: Event) {
    this.closeAllDropdowns();
  }

  closeAllDropdowns() {
    this.isObjectDropdownOpen = false;
    this.mappings.forEach(m => m.isDropdownOpen = false);
  }

  toggleObjectDropdown(event: Event) {
    event.stopPropagation();
    const wasOpen = this.isObjectDropdownOpen;
    this.closeAllDropdowns();
    this.isObjectDropdownOpen = !wasOpen;
    if (this.isObjectDropdownOpen) this.objectSearchQuery = '';
  }

  toggleDropdown(mapping: any, event: Event) {
    event.stopPropagation();
    const wasOpen = mapping.isDropdownOpen;
    this.closeAllDropdowns();
    mapping.isDropdownOpen = !wasOpen;
    if (mapping.isDropdownOpen) mapping.searchQuery = '';
  }

  get errorJobs() {
    return this.validationQueue
      .map((job, index) => ({ job, index }))
      .filter(item => item.job.results?.stats?.invalid > 0);
  }

  get paginatedErrorRecords() {
    if (this.selectedErrorJobIndex === -1 || !this.validationQueue[this.selectedErrorJobIndex]) return [];
    return this.validationQueue[this.selectedErrorJobIndex].results.invalidRecords || [];
  }

  get errorTotalPages() {
    if (this.selectedErrorJobIndex === -1 || !this.validationQueue[this.selectedErrorJobIndex]) return 1;
    const total = this.validationQueue[this.selectedErrorJobIndex].results.stats.invalid;
    return Math.ceil(total / this.errorPageSize) || 1;
  }

  get currentErrorMaxBound() {
    if (this.selectedErrorJobIndex === -1) return 0;
    const total = this.validationQueue[this.selectedErrorJobIndex].results.stats.invalid;
    return Math.min(this.errorCurrentPage * this.errorPageSize, total);
  }

  async selectErrorJob(index: number) {
    this.selectedErrorJobIndex = index;
    this.errorCurrentPage = 1;
    await this.loadInvalidRecordsPage();
  }

  async nextErrorPage() {
    if (this.errorCurrentPage >= this.errorTotalPages) return;
    this.errorCurrentPage++;
    await this.loadInvalidRecordsPage();
  }

  async prevErrorPage() {
    if (this.errorCurrentPage <= 1) return;
    this.errorCurrentPage--;
    await this.loadInvalidRecordsPage();
  }

  private async loadInvalidRecordsPage() {
    const job = this.validationQueue[this.selectedErrorJobIndex];
    if (!job?.results?.validationId) return;
    try {
      const offset = (this.errorCurrentPage - 1) * this.errorPageSize;
      const page = await firstValueFrom(
        this.validationApi.getInvalidRecords(job.results.validationId, offset, this.errorPageSize)
      );
      job.results.invalidRecords = page.records;
      this.cdr.detectChanges();
    } catch (error) {
      this.toastr.error('Could not load this page of validation errors.', 'Validation Results');
      this.errorCurrentPage = Math.max(1, this.errorCurrentPage - 1);
    }
  }

  getSfFieldMeta(fieldName: string): any {
    if (!fieldName) return null;
    return this.sfFields.find((f) => f.name === fieldName);
  }

  onOperationModeChange() {
    if (this.operationMode === 'insert') {
      this.dedupeKey = '';
    }
  }

  private isExternalIdEligible(field: any): boolean {
    const crm = (this.targetCrmId || '').toLowerCase();
    if (crm === 'hubspot') {
      return field.name === 'id' || field.name === 'hs_object_id' || !!field.unique || !!field.externalId;
    }
    if (crm === 'zendesk') {
      return !!field.externalId;
    }
    return field.name === 'Id' || !!field.externalId || !!field.idLookup || !!field.unique;
  }

  getExternalIdEligibleFields(): any[] {
    if (!this.sfFields) return [];
    return this.sfFields.filter((f) => this.isExternalIdEligible(f));
  }

  getTotalRequiredFieldsCount(): number {
    if (!this.sfFields || this.sfFields.length === 0) return 0;
    const requiredFields = this.sfFields.filter(f => f.isRequired === true);
    return requiredFields.length;
  }

  getMissingRequiredFields(): string[] {
    if (!this.sfFields || this.sfFields.length === 0) return [];
    const currentlyMapped = this.mappings
      .filter(m => m.isActive && m.sfField && m.sfField !== '')
      .map(m => m.sfField);
    const missingFields = this.sfFields.filter(f => {
      return f.isRequired === true && !currentlyMapped.includes(f.name);
    });
    return missingFields.map(f => f.label || f.name);
  }

  getSfObjectLabel(objName: string): string {
    if (!objName) return '';
    const obj = this.sfObjects.find((o) => o.name === objName);
    return obj ? `${obj.label} (${obj.name})` : objName;
  }

  getFilteredSfObjects(): any[] {
    if (!this.objectSearchQuery) return this.sfObjects;
    const lowerQuery = this.objectSearchQuery.toLowerCase();
    return this.sfObjects.filter((o) => o.label?.toLowerCase().includes(lowerQuery) || o.name?.toLowerCase().includes(lowerQuery));
  }

  getSfFieldLabel(fieldName: string): string {
    if (!fieldName) return '';
    const field = this.sfFields.find((f) => f.name === fieldName);
    return field ? `${field.label} (${field.name})` : fieldName;
  }

  getFilteredSfFields(query?: string): any[] {
    if (!query) return this.sfFields;
    const lowerQuery = query.toLowerCase();
    return this.sfFields.filter((f) => f.label?.toLowerCase().includes(lowerQuery) || f.name?.toLowerCase().includes(lowerQuery));
  }

  selectTargetObject(objName: string) {
    this.selectedObject = objName;
    this.isObjectDropdownOpen = false;
    this.onObjectChange();
  }

  selectField(mapping: any, fieldName: string) {
    mapping._mappedBy = undefined;
    mapping.sfField = fieldName;
    mapping.isDropdownOpen = false;
    this.updateFieldType(mapping, fieldName);
    this.onSfFieldChange(mapping);
  }

  async onFileSelected(event: any) {
    const file = event.target.files[0];
    if (!file) return;

    const previousMappings = [...this.mappings];
    const previousSheet = this.selectedSheetName;

    this.selectedFile = file;
    this.stagedFileId = null;
    this.isStagingFile = true;
    this.fileUploadProgress = 0;
    this.availableSheets = [];
    this.csvHeaders = [];

    if ((file.name.endsWith('.xlsx') || file.name.endsWith('.xls')) && file.size > 50 * 1024 * 1024) {
      this.toastr.warning(
        'Large Excel files process slowly. For best performance, consider converting this file to .CSV before uploading.',
        'Large File Warning',
        { timeOut: 8000 }
      );
    }

    try {
      this.toastr.info('Uploading file for server-side inspection...', 'Preparing File');
      const res: any = await firstValueFrom(
        this.migrationService.stageMigrationFile(file, progress => {
          this.fileUploadProgress = progress;
          this.cdr.detectChanges();
        })
      );

      this.stagedFileId = res.fileId;
      this.fileUploadProgress = 100;
      this.availableSheets = res.sheets;
      this.allHeadersMap = res.headersMap;

      if (this.availableSheets.length > 0) {
        if (previousSheet && this.availableSheets.includes(previousSheet)) {
          this.restoreSheetAndMappings(previousSheet, previousMappings);
          this.toastr.success('File updated. Previous mappings restored!', 'Smart Upload');
        } else {
          this.onSheetSelect(this.availableSheets[0]);
        }
      }
    } catch (error) {
      this.stagedFileId = null;
      this.fileUploadProgress = 0;
      const detail = (error as any)?.error?.detail;
      this.toastr.error(typeof detail === 'string' ? detail : 'Failed to upload or inspect the file. Check its format and try again.');
    } finally {
      this.isStagingFile = false;
      this.cdr.detectChanges();
    }
  }

  restoreSheetAndMappings(sheetName: string, previousMappings: any[]) {
    this.selectedSheetName = sheetName;
    this.csvHeaders = this.allHeadersMap[sheetName] || [];

    this.mappings = this.csvHeaders.map(header => {
      const existing = previousMappings.find(m => m.csvField === header);
      return existing
        ? { ...existing } 
        : {
            csvField: header,
            sfField: '',
            type: 'string',
            dateFormat: '',
            isActive: true,
            massUpdateValue: ''
          };
    });
    this.cdr.detectChanges();
  }

 onSheetSelect(sheetName: string) {
    this.selectedSheetName = sheetName;
    this.csvHeaders = this.allHeadersMap[sheetName] || [];
    this.mappings = this.csvHeaders.map(header => ({
      csvField: header,
      sfField: '',
      type: 'string',
      dateFormat: '',
      isActive: true,
      massUpdateValue: ''
    }));
    this.cdr.detectChanges();
  }

  onObjectChange() {
    if (!this.selectedObject) return;
    this.isLoadingObjects = true;
    
    this.migrationService.getObjectFields(this.targetCrmId, this.selectedObject, 'target').subscribe({
      next: (res: any) => {
        this.sfFields = res.fields || res || [];
        this.mappings = this.csvHeaders.map(header => ({ csvField: header, sfField: '', type: 'string', dateFormat: '', isActive: true, massUpdateValue: '' }));
        this.isLoadingObjects = false;
        this.cdr.detectChanges();
      },
      error: (err) => {
        this.isLoadingObjects = false;
        this.toastr.error(`Failed to load fields for ${this.selectedObject}.`);
        this.cdr.detectChanges();
      }
    });
  }

  applyMassUpdate(job: any, csvField: string, value: string | undefined) {
    if (value === undefined) value = '';
    if (!job.results || !job.results.invalidRecords || job.results.invalidRecords.length === 0) return;

    let updatedCount = 0;

    job.results.invalidRecords.forEach((record: any) => {
      if (this.hasCellError(record, csvField)) {
        record.originalRow[csvField] = value;
        this.markAsEdited(record, csvField);
        updatedCount++;
      }
    });

    if (updatedCount > 0) {
      this.toastr.success(`Updated '${csvField}' across ${updatedCount} visible records. Correct data was left untouched!`, 'Smart Update Applied');
    } else {
      this.toastr.info(`No records had an error in '${csvField}', so nothing was changed.`, 'No Updates Needed');
    }

    this.cdr.detectChanges();
  }

  hasErrorsInColumn(job: any, csvField: string): boolean {
    if (!job || !job.results || !job.results.invalidRecords) return false;
    const searchStr = `[${csvField}:`;
    return job.results.invalidRecords.some((record: any) => record.errors.includes(searchStr));
  }

  hasCellError(record: any, csvField: string): boolean {
    if (!record || !record.errors) return false;
    const searchStr = `[${csvField}:`;
    return record.errors.includes(searchStr);
  }

  get allMappingsActive(): boolean {
    return this.mappings.length > 0 && this.mappings.every(m => m.isActive);
  }

  toggleMappingActive(mapping: any) {
    if (!mapping.isActive) {
      mapping.sfField = '';
      mapping._mappedBy = undefined;
      mapping.isDropdownOpen = false;
    }
  }

  toggleAllMappings(event: any) {
    const isChecked = event.target.checked;
    this.mappings.forEach(mapping => {
      mapping.isActive = isChecked;
      if (!isChecked) {
        mapping.sfField = '';
        mapping._mappedBy = undefined;
        mapping.isDropdownOpen = false;
      }
    });
  }

  updateFieldType(mapping: any, sfFieldName: string) {
    if (!sfFieldName) {
      mapping.type = 'string';
      return;
    }
    const fieldMeta = this.sfFields.find(f => f.name === sfFieldName);
    if (fieldMeta) {
      mapping.type = fieldMeta.type;
    }
  }

  getConfirmedCount(): number {
    return this.mappings.filter((m) => m.sfField && m.sfField !== '').length;
  }

  private getSimilarity(s1: string, s2: string): number {
    let longer = s1; let shorter = s2;
    if (s1.length < s2.length) { longer = s2; shorter = s1; }
    const longerLength = longer.length;
    if (longerLength === 0) return 1.0;

    const costs = new Array();
    for (let i = 0; i <= longer.length; i++) {
      let lastValue = i;
      for (let j = 0; j <= shorter.length; j++) {
        if (i == 0) costs[j] = j;
        else {
          if (j > 0) {
            let newValue = costs[j - 1];
            if (longer.charAt(i - 1) != shorter.charAt(j - 1))
              newValue = Math.min(Math.min(newValue, lastValue), costs[j]) + 1;
            costs[j - 1] = lastValue;
            lastValue = newValue;
          }
        }
      }
      if (i > 0) costs[shorter.length] = lastValue;
    }
    return (longerLength - costs[shorter.length]) / parseFloat(longerLength.toString());
  }

  autoMapFields() {
    if (!this.sfFields || this.sfFields.length === 0) return;

    setTimeout(() => {
      // =========================================================
      // PHASE 1: SYNCHRONOUS LOCAL TEXT MATCHING
      // =========================================================
      let ruleMatchCount = 0;
      const normalizeString = (str: string) => String(str).toLowerCase().replace(/__c$/g, '').replace(/id$/g, '').replace(/[^a-z0-9]/g, '');

      this.mappings.forEach(mapping => {
        if (mapping.isActive && !mapping.sfField) {
          const normalCsv = normalizeString(mapping.csvField);
          let bestMatch = null;
          let highestScore = 0;

          const currentlyMappedSfFields = this.mappings.filter(m => m.sfField).map(m => m.sfField);

          for (const field of this.sfFields) {
            if (currentlyMappedSfFields.includes(field.name)) continue;

            const normalName = normalizeString(field.name);
            const normalLabel = normalizeString(field.label);

            if (normalCsv === normalName || normalCsv === normalLabel) {
              bestMatch = field;
              highestScore = 1.0;
              break;
            }

            const bestFieldScore = Math.max(this.getSimilarity(normalCsv, normalLabel), this.getSimilarity(normalCsv, normalName));
            if (bestFieldScore >= 0.8 && bestFieldScore > highestScore) {
              highestScore = bestFieldScore;
              bestMatch = field;
            }
          }

          if (bestMatch) {
            this.selectField(mapping, bestMatch.name);
            mapping._mappedBy = 'rule';
            ruleMatchCount++;
          }
        }
      });

      this.mappings = [...this.mappings];
      this.cdr.detectChanges();

      // =========================================================
      // PHASE 2: AI SEMANTIC MATCHING FOR WHATEVER RULES MISSED
      // =========================================================
      const unmappedRows = this.mappings.filter(m => m.isActive && !m.sfField);

      if (unmappedRows.length === 0) {
        this.finishAutoMap(ruleMatchCount, 0);
        return;
      }

      this.isAutoMapping = true;
      this.autoMapProgress = { current: 0, total: unmappedRows.length };
      unmappedRows.forEach(m => (m._isAiProcessing = true));
      this.mappings = [...this.mappings];
      this.cdr.detectChanges();

      const sourceFieldPayload = unmappedRows.map(m => ({ name: m.csvField, label: m.csvField }));
      const CHUNK_SIZE = 50;
      let currentIndex = 0;
      let aiMatchCount = 0;

      const processNextChunk = () => {
        if (currentIndex >= sourceFieldPayload.length) {
          this.finishAutoMap(ruleMatchCount, aiMatchCount);
          return;
        }

        const currentChunk = sourceFieldPayload.slice(currentIndex, currentIndex + CHUNK_SIZE);

        this.mappingApi.getAiAutoMapping(currentChunk, this.sfFields).subscribe({
          next: (response: any) => {
            if (response && Array.isArray(response.mappings)) {
              response.mappings.forEach((backendMap: any) => {
                const localRow = this.mappings.find(m => m.csvField === backendMap.sourceField);
                const targetAlreadyClaimed = this.mappings.some(
                  m => m.csvField !== backendMap.sourceField && m.sfField === backendMap.targetField
                );

                if (localRow && !localRow.sfField && backendMap.targetField && !targetAlreadyClaimed) {
                  this.selectField(localRow, backendMap.targetField);
                  localRow._mappedBy = 'ai';
                  aiMatchCount++;
                }
              });
            }

            currentChunk.forEach(field => {
              const mappingRow = this.mappings.find(m => m.csvField === field.name);
              if (mappingRow) mappingRow._isAiProcessing = false;
            });

            this.autoMapProgress.current += currentChunk.length;
            this.mappings = [...this.mappings];
            this.cdr.detectChanges();

            currentIndex += CHUNK_SIZE;
            processNextChunk();
          },
          error: (error: any) => {
            console.error('[FRONTEND ERROR]: AI Chunk failed.');
            this.isAutoMapping = false;
            this.mappings.forEach(m => (m._isAiProcessing = false));
            this.mappings = [...this.mappings];
            this.cdr.detectChanges();

            if (error.status === 404) {
              this.toastr.error('AI mapping endpoint not found (404).', 'Connection Error');
            } else {
              this.toastr.error('AI auto-mapping failed. Please map the remaining fields manually.', 'AI Error');
            }
          }
        });
      };

      processNextChunk();
    });
  }

  // =====================================================================
  // AUTO-MAP REVIEW PANEL
  // =====================================================================
  get reviewActiveMappings(): any[] {
    return this.mappings.filter((m: any) => m.isActive !== false);
  }

  private get reviewMappedRows(): any[] {
    return this.reviewActiveMappings.filter((m: any) => !!m.sfField);
  }

  get reviewMappedCount(): number {
    return this.reviewMappedRows.length;
  }

  get reviewUnmappedCount(): number {
    return this.reviewActiveMappings.length - this.reviewMappedCount;
  }

  get reviewIgnoredCount(): number {
    return this.mappings.filter((m: any) => m.isActive === false).length;
  }

  get reviewAutoCount(): number {
    return this.reviewMappedRows.filter((m: any) => m._mappedBy === 'rule').length;
  }

  get reviewAiCount(): number {
    return this.reviewMappedRows.filter((m: any) => m._mappedBy === 'ai').length;
  }

  get reviewManualCount(): number {
    return this.reviewMappedRows.filter((m: any) => !m._mappedBy).length;
  }

  get reviewProgressPct(): number {
    const total = this.reviewActiveMappings.length;
    return total ? Math.round((this.reviewMappedCount / total) * 100) : 0;
  }

  reviewPct(count: number): number {
    const total = this.reviewActiveMappings.length;
    return total ? (count / total) * 100 : 0;
  }

  get reviewMissing(): { count: number; text: string; extra: number } {
    const missing = this.getMissingRequiredFields();
    const shown = 5;
    return { count: missing.length, text: missing.slice(0, shown).join(', '), extra: Math.max(0, missing.length - shown) };
  }

  get reviewRows(): any[] {
    const q = this.reviewSearch.trim().toLowerCase();
    return this.mappings.filter((m: any) => {
      const ignored = m.isActive === false;
      if (this.reviewFilter === 'ignored') {
        if (!ignored) return false;
      } else {
        if (ignored) return false;
        const mapped = !!m.sfField;
        if (this.reviewFilter === 'mapped' ? !mapped : mapped) return false;
        if (this.reviewFilter === 'mapped' && this.reviewSourceFilter !== 'all') {
          if (this.reviewSourceFilter === 'manual' ? !!m._mappedBy : m._mappedBy !== this.reviewSourceFilter) return false;
        }
      }
      if (!q) return true;
      const meta = this.getSfFieldMeta(m.sfField);
      return [m.csvField, m.sfField, meta?.label].some((v) => (v || '').toString().toLowerCase().includes(q));
    });
  }

  get hasOpenReviewDropdown(): boolean {
    return this.mappings.some((m: any) => m.isDropdownOpen);
  }

  getFieldTypeBadge(type: string | undefined): string {
    if (!type) return 'bg-secondary';
    const t = type.toLowerCase();
    if (t.includes('string') || t.includes('text') || t.includes('email')) return 'bg-info text-dark';
    if (t.includes('number') || t.includes('int') || t.includes('double') || t.includes('currency')) return 'bg-success';
    if (t.includes('boolean')) return 'bg-warning text-dark';
    if (t.includes('reference') || t.includes('lookup')) return 'bg-primary';
    if (t.includes('date') || t.includes('time')) return 'bg-danger';
    return 'bg-secondary';
  }

  isLookupMeta(meta: any): boolean {
    const t = (meta?.type || '').toString().toLowerCase();
    return t === 'reference' || t === 'lookup';
  }

  isRequiredMeta(meta: any): boolean {
    return !!meta && (!!meta.isRequired || (!meta.nillable && !!meta.createable));
  }

  isReviewTargetUsed(fieldName: string): boolean {
    return this.reviewUsedTargets.has(fieldName);
  }

  setReviewFilter(filter: 'mapped' | 'unmapped' | 'ignored'): void {
    this.reviewFilter = filter;
    this.closeAllDropdowns();
  }

  clearReviewSearch(): void {
    this.reviewSearch = '';
  }

  reviewToggleDropdown(mapping: any, event: Event): void {
    const trigger = event.currentTarget as HTMLElement | null;
    const wasOpen = !!mapping.isDropdownOpen;
    this.toggleDropdown(mapping, event);
    if (wasOpen || !mapping.isDropdownOpen) return;

    // Snapshot which targets other columns already use so the dropdown can flag them.
    this.reviewUsedTargets = new Set(
      this.mappings.filter((m: any) => m !== mapping && m.isActive !== false && m.sfField).map((m: any) => m.sfField as string)
    );
    // Keep the dropdown fully visible inside the scrolling list and ready for typing.
    setTimeout(() => {
      const menu = trigger?.parentElement?.querySelector('.rp-dd') as HTMLElement | null;
      menu?.scrollIntoView({ block: 'nearest' });
      (menu?.querySelector('input') as HTMLInputElement | null)?.focus();
    });
  }

  restoreReviewMapping(mapping: any): void {
    mapping.isActive = true;
    this.mappings = [...this.mappings];
    if (this.reviewIgnoredCount === 0) this.reviewFilter = 'unmapped';
    this.cdr.detectChanges();
  }

  openReviewPanel(): void {
    this.reviewPanelMinimized = false;
    if (this.showReviewPanel) return;
    this.reviewPanelExpanded = false;
    const w = Math.min(this.reviewPanelDefaultWidth, window.innerWidth * 0.96);
    const h = Math.min(this.reviewPanelDefaultHeight, window.innerHeight * 0.92);
    this.reviewPanelLeft = Math.max(12, (window.innerWidth - w) / 2);
    this.reviewPanelTop = Math.max(12, (window.innerHeight - h) / 2);
    this.showReviewPanel = true;
  }

  closeReviewPanel(): void {
    this.showReviewPanel = false;
    this.reviewPanelExpanded = false;
    this.reviewSearch = '';
    this.reviewSourceFilter = 'all';
    this.closeAllDropdowns();
  }

  minimizeReviewPanel(): void {
    this.reviewPanelMinimized = true;
    this.reviewPanelExpanded = false;
    this.closeAllDropdowns();
  }

  restoreReviewPanel(): void {
    this.reviewPanelMinimized = false;
    this.clampReviewPanel();
  }

  toggleReviewPanelExpanded(): void {
    if (this.reviewPanelMinimized) return;
    this.reviewPanelExpanded = !this.reviewPanelExpanded;
    this.closeAllDropdowns();
  }

  onReviewHeaderClick(): void {
    // A drag on the minimized pill must not count as a click that restores it.
    if (this.reviewPanelMinimized && !this.reviewPanelMoved) this.restoreReviewPanel();
  }

  private clampReviewPanel(): void {
    const minVisible = 120;
    this.reviewPanelLeft = Math.min(Math.max(this.reviewPanelLeft, 0), Math.max(0, window.innerWidth - 320));
    this.reviewPanelTop = Math.min(Math.max(this.reviewPanelTop, 0), Math.max(0, window.innerHeight - minVisible));
  }

  startReviewPanelDrag(event: MouseEvent): void {
    if (event.button !== 0 || this.reviewPanelExpanded) return;
    if ((event.target as HTMLElement).closest('button')) return;
    const panelEl = (event.currentTarget as HTMLElement).closest('.floating-review-panel') as HTMLElement | null;
    if (!panelEl) return;

    const rect = panelEl.getBoundingClientRect();
    this.reviewPanelDragOffset = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    this.reviewPanelDragStart = { x: event.clientX, y: event.clientY };
    this.reviewPanelMoved = false;
    this.reviewPanelDragging = true;
    this.beginReviewDrag((e) => this.onReviewPanelDrag(e), () => (this.reviewPanelDragging = false));
    event.preventDefault();
  }

  private onReviewPanelDrag(event: MouseEvent): void {
    if (!this.reviewPanelDragging) return;
    if (Math.abs(event.clientX - this.reviewPanelDragStart.x) > 3 || Math.abs(event.clientY - this.reviewPanelDragStart.y) > 3) {
      this.reviewPanelMoved = true;
    }
    const margin = 60;
    this.reviewPanelLeft = Math.min(Math.max(event.clientX - this.reviewPanelDragOffset.x, 0), window.innerWidth - margin);
    this.reviewPanelTop = Math.min(Math.max(event.clientY - this.reviewPanelDragOffset.y, 0), window.innerHeight - margin);
  }

  // Runs the drag outside Angular's zone (one change-detection pass per animation frame instead of per mousemove).
  private beginReviewDrag(onMove: (e: MouseEvent) => void, onEnd: () => void): void {
    this.stopReviewDrag?.();
    this.zone.runOutsideAngular(() => {
      let raf = 0;
      const move = (e: MouseEvent) => {
        if (raf) return;
        raf = requestAnimationFrame(() => {
          raf = 0;
          if (this.destroyed) return;
          onMove(e);
          this.cdr.detectChanges();
        });
      };
      const cleanup = () => {
        document.removeEventListener('mousemove', move);
        document.removeEventListener('mouseup', up);
        if (raf) cancelAnimationFrame(raf);
        this.stopReviewDrag = null;
      };
      const up = () => {
        cleanup();
        if (this.destroyed) return;
        this.zone.run(onEnd);
      };
      document.addEventListener('mousemove', move);
      document.addEventListener('mouseup', up);
      this.stopReviewDrag = cleanup;
    });
  }

  @HostListener('document:keydown.escape')
  onReviewPanelEscape(): void {
    if (!this.showReviewPanel || this.reviewPanelMinimized || Swal.isVisible()) return;
    if (this.hasOpenReviewDropdown) {
      this.closeAllDropdowns();
      return;
    }
    this.minimizeReviewPanel();
  }

  @HostListener('window:resize')
  onReviewWindowResize(): void {
    if (this.showReviewPanel && !this.reviewPanelExpanded) this.clampReviewPanel();
  }

  ngOnDestroy(): void {
    this.destroyed = true;
    this.stopReviewDrag?.();
  }

  private finishAutoMap(ruleMatchCount: number, aiMatchCount: number) {
    this.isAutoMapping = false;
    const totalMapped = ruleMatchCount + aiMatchCount;

    if (totalMapped > 0) {
      this.toastr.success(`Successfully mapped ${totalMapped} fields!`, 'Hybrid Auto-Map Complete');
      this.reviewFilter = 'mapped';
    } else {
      this.toastr.info(`No matches found by rules or AI.`, 'Auto-Map Finished');
      this.reviewFilter = 'unmapped';
    }

    this.openReviewPanel();
    this.mappings = [...this.mappings];
    this.cdr.detectChanges();
  }

  clearMapping(mapping: any) {
    mapping.sfField = '';
    mapping._mappedBy = undefined;
    mapping.parentObjectName = undefined;
    mapping.relationalExtIdField = '';
    mapping.isDropdownOpen = false;
    this.mappings = [...this.mappings];
    this.cdr.detectChanges();
  }

  // Cancel: remove this field from mapping entirely (mirrors the API mapping screen's removeMapping action).
  // CSV columns can't be deleted from the grid, so "removing" a mapping here means excluding it from the
  // migration entirely, the same way unchecking the CSV Header checkbox does.
  removeMapping(mapping: any) {
    mapping.isActive = false;
    mapping.sfField = '';
    mapping._mappedBy = undefined;
    mapping.parentObjectName = undefined;
    mapping.relationalExtIdField = '';
    mapping.isDropdownOpen = false;
    this.mappings = [...this.mappings];
    this.cdr.detectChanges();
  }

  clearAllMappings() {
    Swal.fire({
      title: 'Are you sure?',
      text: "You will lose all your currently mapped fields!",
      icon: 'warning',
      showCancelButton: true,
      confirmButtonColor: '#dc3545',
      cancelButtonColor: '#6c757d',
      confirmButtonText: 'Yes, clear them!'
    }).then((result) => {
      if (result.isConfirmed) {
        this.mappings.forEach(m => {
          m.sfField = '';
          m._mappedBy = undefined;
        });
        this.toastr.info('All mappings have been reset.', 'Cleared');
        this.cdr.detectChanges();
      }
    });
  }

  private buildRulesDict(): any {
    const rules: any = {};
    if (this.sfFields) {
      this.sfFields.forEach(f => {
        rules[f.name] = f;
      });
    }
    return rules;
  }

  addToQueue() {
    const activeMappings = this.mappings.filter(m => m.isActive && m.sfField !== '');
    if (activeMappings.length === 0) {
      this.toastr.warning('Please map at least one field before queueing.', 'No Mappings');
      return;
    }

    const missingReqFields = this.getMissingRequiredFields();
    if (missingReqFields.length > 0) {
      Swal.fire({
        title: 'Missing Required Fields!',
        html: `The target CRM requires the following fields to create a <b>${this.selectedObject}</b>, but you haven't mapped them:<br><br>
               <div class="text-danger fw-bold text-start p-3 bg-light border rounded mt-2" style="max-height: 150px; overflow-y: auto;">
                 <i class="feather icon-alert-triangle me-1"></i> ${missingReqFields.join('<br><i class="feather icon-alert-triangle me-1"></i> ')}
               </div><br>
               <span class="small text-muted">Please map these columns or uncheck them to ignore.</span>`,
        icon: 'error',
        confirmButtonColor: '#0d6efd'
      });
      return;
    }

    const isDuplicate = this.validationQueue.some(job => job.targetObject === this.selectedObject && job.sheetName === this.selectedSheetName);
    if (isDuplicate) {
      this.toastr.error('This Sheet and Object combination is already in the queue.', 'Duplicate');
      return;
    }

    if ((this.operationMode === 'update' || this.operationMode === 'upsert') && !this.dedupeKey) {
      this.toastr.warning(
        `Please select an External ID field to match existing ${this.targetCrmId.toUpperCase()} records for ${this.operationMode.toUpperCase()}.`,
        'Missing External ID'
      );
      return;
    }

    const cleanMappings = activeMappings.map(m => {
      const meta = this.getSfFieldMeta(m.sfField);
      const isReq = meta ? (meta.isRequired === true) : false;

      const picklistVals = meta && meta.picklistValues
        ? meta.picklistValues
            .filter((p: any) => typeof p === 'string' || p.active)
            .map((p: any) => String(typeof p === 'string' ? p : p.value).toLowerCase())
        : [];

      const isZendeskStandardField = (this.targetCrmId || '').toLowerCase() === 'zendesk' && !!meta && meta.custom !== true;

        const fieldLength = meta ? meta.length : null;

      return {
        csvField: m.csvField,
        sfField: m.sfField,
        type: m.type,
        dateFormat: m.dateFormat || '',
        isActive: true,
        isRequired: isReq,
        picklistValues: picklistVals,
        // Missing picklist values are created in the target during migration, so validation must not reject them.
        syncPicklistValues: (meta?.type === 'picklist' || meta?.type === 'multipicklist') && !isZendeskStandardField,
        skipValidation: m.type === 'reference',
        maxLength: fieldLength,
        referenceTo: meta?.referenceTo,
        relationshipName: meta?.relationshipName,
        relationalExtIdField: m.relationalExtIdField || (m.type === 'reference' ? 'Id' : undefined),
        parentObjectName: m.parentObjectName
      };
    });

    this.validationQueue.push({
      sheetName: this.selectedSheetName,
      targetObject: this.selectedObject,
      rawData: [...this.rawData],
      csvHeaders: [...this.csvHeaders],
      mappings: cleanMappings,
      dedupeKey: this.dedupeKey,
      operationMode: this.operationMode,
      status: 'pending'
    });

    this.toastr.success(`${this.selectedObject} added to validation queue (${this.operationMode.toUpperCase()})!`, 'Queued');

    this.selectedObject = '';
    this.dedupeKey = '';
    this.operationMode = 'insert';
    this.mappings = this.csvHeaders.map(header => ({
      csvField: header, sfField: '', type: 'string',
      dateFormat: '', skipValidation: false, defaultValue: '', isActive: true, massUpdateValue: ''
    }));
    this.cdr.detectChanges();
  }

  editQueuedItem(index: number) {
    const itemToEdit = this.validationQueue.splice(index, 1)[0];
    this.selectedSheetName = itemToEdit.sheetName;
    this.selectedObject = itemToEdit.targetObject;
    this.rawData = [...itemToEdit.rawData];
    this.csvHeaders = [...itemToEdit.csvHeaders];
    this.dedupeKey = itemToEdit.dedupeKey || '';
    this.operationMode = itemToEdit.operationMode || 'insert';

    this.isLoadingObjects = true;
    this.migrationService.getObjectFields(this.targetCrmId, this.selectedObject, 'target').subscribe({
      next: (res: any) => {
        this.sfFields = res.fields || res || [];

        this.mappings = this.csvHeaders.map(header => {
          const existing = itemToEdit.mappings.find((m: any) => m.csvField === header);
          return existing
            ? {
                ...existing,
                isDropdownOpen: false,
                searchQuery: '',
                isActive: true 
              }
            : {
                csvField: header,
                sfField: '',
                type: 'string',
                isDropdownOpen: false,
                searchQuery: '',
                dateFormat: '',
                massUpdateValue: '',
                isActive: false
              };
        });

        this.currentStep = 1;
        this.isLoadingObjects = false;
        this.cdr.detectChanges();
        window.scrollTo({ top: 0, behavior: 'smooth' });

        this.toastr.info(`You can now edit the mapping rules for ${this.selectedObject}.`, 'Edit Mode');
      },
      error: () => {
        console.error("Field Fetch Error.");
        this.toastr.error('Failed to load fields for editing.', 'Error');
        this.isLoadingObjects = false;
      }
    });
  }

  removeFromQueue(index: number) {
    const removedItem = this.validationQueue.splice(index, 1)[0];
    this.toastr.info(`Removed ${removedItem.targetObject} from the queue.`, 'Item Removed');

    this.recalculateStats();

    if (this.currentStep === 2) {
      const nextErrorIdx = this.validationQueue.findIndex(j => j.results?.stats?.invalid > 0);
      this.selectedErrorJobIndex = nextErrorIdx !== -1 ? nextErrorIdx : -1;
      this.errorCurrentPage = 1;
    }

    if (this.validationQueue.length === 0) {
      this.currentStep = 1;
      this.aggregateStats = { total: 0, valid: 0, invalid: 0, duplicates: 0 };
    }
  }

  async runValidationQueue() {
    if (this.validationQueue.length === 0) return;

    this.isValidating = true;
    let queueHasErrors = false;
    let processedAtLeastOne = false;

    // Build the rules dictionary once per run
    const schemaRules = this.buildRulesDict();

    for (const job of this.validationQueue) {
      if (job.status === 'done') continue;

      processedAtLeastOne = true;
      job.status = 'validating';
      job.errorMessage = undefined;
      this.cdr.detectChanges();

      const config = {
        targetObject: job.targetObject,
        sheetName: job.sheetName,
        mappings: job.mappings,
        dedupeKey: job.dedupeKey,
        targetCrmId: this.targetCrmId,
        sfRules: schemaRules
      };

      try {
        if (!this.stagedFileId) {
          throw new Error('The selected file has not finished uploading.');
        }
        const res: any = await this.runValidationJob(job, this.stagedFileId, config);
        job.results = res;
        job.status = 'done';

      } catch (error: any) {
        if (error?.name === 'ValidationCancelled') {
          job.status = 'pending';
          job.progress = undefined;
          queueHasErrors = true;
          this.toastr.info('Validation cancelled. Nothing was saved.', 'Cancelled');
          break;
        }
        job.status = 'error';
        queueHasErrors = true;
        job.errorMessage = this.getValidationErrorMessage(error);
        this.toastr.error(job.errorMessage, `Validation Failed: ${job.targetObject}`);
      }

      const firstErrorIdx = this.validationQueue.findIndex(j => j.results?.stats?.invalid > 0);
      this.selectedErrorJobIndex = firstErrorIdx !== -1 ? firstErrorIdx : -1;
      this.errorCurrentPage = 1;

      this.cdr.detectChanges();
    }

    this.isValidating = false;
    this.recalculateStats();

    if (this.aggregateStats.total > 0 || !queueHasErrors) {
      this.currentStep = 2;

      if (processedAtLeastOne) {
        if (queueHasErrors) {
          this.toastr.warning(`Queue finished, but some objects failed.`, 'Partial Completion');
        } else {
          this.toastr.success(`Queue Validation Complete!`, 'Done');
        }
      } else {
        this.toastr.info(`All items in the queue are already up-to-date.`, 'No New Validation Needed');
      }
    } else {
      this.toastr.error('Validation failed. Review the failed queue items for details.', 'Failed');
    }

    this.cdr.detectChanges();
  }

  /**
   * Starts the server-side job and polls it. Survives short network blips (up to 8 failed polls in a row) and
   * shows live progress. Resolves with the final result, rejects with an HTTP-shaped error or ValidationCancelled.
   */
  private async runValidationJob(job: ValidationJob, fileId: string, config: any): Promise<any> {
    const started: any = await firstValueFrom(this.validationApi.startStagedValidation({ fileId, config }));
    const jobId: string = started.jobId;
    this.activeValidationJobId = jobId;
    this.isCancellingValidation = false;
    let failedPolls = 0;

    try {
      while (!this.destroyed) {
        await new Promise(resolve => setTimeout(resolve, 800));
        let status: any;
        try {
          status = await firstValueFrom(this.validationApi.getValidationJob(jobId));
          failedPolls = 0;
        } catch (pollError: any) {
          if (pollError?.status === 404 || pollError?.status === 401 || ++failedPolls >= 8) throw pollError;
          continue;
        }

        job.progress = status.progress;
        this.cdr.detectChanges();

        if (status.state === 'done') return status.result;
        if (status.state === 'cancelled') throw { name: 'ValidationCancelled' };
        if (status.state === 'error') throw { status: 400, error: { detail: status.error } };
      }
      throw { name: 'ValidationCancelled' };
    } finally {
      this.activeValidationJobId = null;
      this.isCancellingValidation = false;
    }
  }

  async cancelValidation() {
    if (!this.activeValidationJobId || this.isCancellingValidation) return;
    this.isCancellingValidation = true;
    try {
      await firstValueFrom(this.validationApi.cancelValidationJob(this.activeValidationJobId));
    } catch {
      this.isCancellingValidation = false;
      this.toastr.error('Could not cancel the validation. Try again.', 'Cancel failed');
    }
    this.cdr.detectChanges();
  }

  formatEta(seconds?: number): string {
    if (!seconds || seconds < 1) return '';
    if (seconds < 60) return `${Math.round(seconds)}s left`;
    const minutes = Math.floor(seconds / 60);
    return `${minutes}m ${Math.round(seconds % 60)}s left`;
  }

  private getValidationErrorMessage(error: any): string {
    if (error?.name === 'TimeoutError') {
      return `Validation is still processing ${this.selectedFile?.name || 'the selected file'} or the request timed out. Check the server logs before retrying.`;
    }

    const detail = error?.error?.detail;
    if (typeof detail === 'string' && detail.trim()) {
      return detail.trim().slice(0, 600);
    }
    if (Array.isArray(detail)) {
      const messages = detail
        .map((item: any) => typeof item === 'string' ? item : item?.msg || item?.message)
        .filter((message: unknown): message is string => typeof message === 'string' && !!message.trim());
      if (messages.length) return messages.join('; ').slice(0, 600);
    }
    if (detail && typeof detail === 'object') {
      const message = detail.message || detail.msg;
      if (typeof message === 'string' && message.trim()) return message.trim().slice(0, 600);
    }

    const status = Number(error?.status || 0);
    if (status === 0) return 'Could not reach the validation server. Check your connection and try again.';
    if (status === 413) return 'The file exceeds the server upload-size limit. Use a smaller file or split it into smaller files.';
    if (status === 401) return 'Your session expired. Log in again, then retry validation.';
    if (status === 403) return 'The validation request was rejected. Refresh your session and try again.';
    if (status === 504) return 'The validation server timed out. Check the server logs and retry the staged file.';
    if (status) return `Validation failed with HTTP ${status}. The server did not provide an error description.`;
    return 'Validation failed before the server returned an error description. Check your connection and try again.';
  }

  downloadCleanData() {
    const jobs = this.validationQueue.filter(job => job.results?.stats?.valid > 0);
    if (!jobs.length) {
      this.toastr.warning('No valid data available to download.', 'Empty');
      return;
    }
    this.downloadValidationFiles(jobs, 'valid');
  }

  downloadDuplicates() {
    const jobs = this.validationQueue.filter(job => job.results?.stats?.duplicates > 0);
    if (!jobs.length) {
      this.toastr.info('No duplicate records found to download.', 'Empty');
      return;
    }
    this.downloadValidationFiles(jobs, 'duplicates');
  }

  recalculateStats() {
    let totalValid = 0;
    let totalInvalid = 0;
    let totalDuplicates = 0;

    this.validationQueue.forEach(job => {
      if (job.results) {
        totalValid += job.results.stats?.valid || 0;
        totalInvalid += job.results.stats?.invalid || 0;
        totalDuplicates += job.results.stats?.duplicates || 0;
      }
    });

    this.aggregateStats = {
      total: this.validationQueue.reduce((total, job) => total + (job.results?.stats?.total || 0), 0),
      valid: totalValid,
      invalid: totalInvalid,
      duplicates: totalDuplicates
    };
  }

  async revalidateJob(jobIndex: number) {
    const job = this.validationQueue[jobIndex];
    if (!job?.results?.invalidRecords?.length) return;
    const previousInvalidCount = job.results.stats.invalid;

    this.isValidating = true;
    this.toastr.info(`Re-validating ${job.targetObject} records...`, 'Processing');
    this.cdr.detectChanges();

    try {
      const recordsToTest = job.results.invalidRecords.map((ir: any) => ({
        ...ir.originalRow,
        _originalRowNumber: ir.rowNumber
      }));
      const res: any = await firstValueFrom(
        this.validationApi.revalidateStagedRecords(job.results.validationId, recordsToTest)
      );

      job.results.stats = res.stats;
      job.results.invalidRecords = res.invalidRecords || [];
      this.errorCurrentPage = 1;

      this.recalculateStats();

      if (job.results.stats.invalid < previousInvalidCount) {
        this.toastr.success('Edited records were re-validated and saved.', 'Validation Updated');
      } else {
        this.toastr.warning('Records still contain errors. Please review them.', 'Still Invalid');
      }

    } catch {
      console.error("Re-validation Error.");
      this.toastr.error(`Re-validation failed for ${job.targetObject}.`, 'Server Error');
    }

    this.isValidating = false;
    if (job.results.stats.invalid === 0) {
      const nextErrorIdx = this.validationQueue.findIndex(j => j.results?.stats?.invalid > 0);
      this.selectedErrorJobIndex = nextErrorIdx !== -1 ? nextErrorIdx : -1;
      this.errorCurrentPage = 1;
    }
    this.cdr.detectChanges();
  }

  downloadErrorLog() {
    const jobs = this.validationQueue.filter(job => job.results?.stats?.invalid > 0);
    this.downloadValidationFiles(jobs, 'invalid');
  }

  private downloadValidationFiles(
    jobs: ValidationJob[],
    state: 'valid' | 'invalid' | 'duplicates'
  ) {
    jobs.forEach(job => {
      const link = document.createElement('a');
      link.href = this.validationApi.validationExportUrl(job.results.validationId, state);
      link.download = `${job.targetObject}_${state}.csv`;
      link.rel = 'noopener';
      document.body.appendChild(link);
      link.click();
      link.remove();
    });
  }

  markAsEdited(record: any, fieldName: string) {
    if (!record._editedFields) {
      record._editedFields = {};
    }
    record._editedFields[fieldName] = true;
  }

  routeToMigration() {
    const validJobs = this.validationQueue.filter(j => j.results?.stats?.valid > 0);

    if (validJobs.length === 0) {
      this.toastr.warning('No valid records to migrate! Please check the Error Logs.', 'Cannot Route');
      return;
    }

    if (this.aggregateStats.invalid > 0) {
      this.toastr.warning('Resolve all validation errors before sending the cleaned files to migration.', 'Unresolved Errors');
      return;
    }

    validJobs.forEach(job => {
      job.sourceFileId = job.results.cleanFileId;
      job.csvHeaders = job.csvHeaders || this.csvHeaders;
    });
    this.dataTransfer.setValidatedData(
      validJobs,
      `Cleaned_${this.selectedFile?.name || 'Batch.csv'}`,
      ''
    );

    this.toastr.info('Routing queue to Migration engine...', 'Transferring');

    this.router.navigateByUrl('/data-import').then(success => {
      if (!success) {
        console.error("Angular Router failed to navigate to /data-import");
        this.toastr.error('Navigation blocked by Angular Router.', 'Routing Error');
      }
    });
  }

  onSfFieldChange(mapping: any) {
    const fieldMeta = this.getSfFieldMeta(mapping.sfField);

    if (fieldMeta && fieldMeta.type === 'reference' && fieldMeta.referenceTo && fieldMeta.referenceTo.length > 0) {
      const parentObj = fieldMeta.referenceTo[0];
      mapping.parentObjectName = parentObj;

      if (!this.parentObjectFieldsCache[parentObj]) {
        mapping.isLoadingParentFields = true;
        this.cdr.detectChanges();

        this.migrationService.getObjectFields(this.targetCrmId, parentObj, 'target').subscribe({
          next: (response: any) => {
            const fieldsArray = response.fields ? response.fields : response || [];
            this.parentObjectFieldsCache[parentObj] = fieldsArray.sort((a: any, b: any) => (a.label || '').localeCompare(b.label || ''));
            mapping.isLoadingParentFields = false;
            this.cdr.detectChanges();
          },
          error: () => {
            mapping.isLoadingParentFields = false;
            console.error("Parent Field Fetch Error.");
            this.toastr.error(`Failed to load fields for parent object: ${parentObj}`);
            this.cdr.detectChanges();
          }
        });
      }
    } else {
      mapping.parentObjectName = undefined;
      mapping.relationalExtIdField = '';
    }
  }

  getParentFieldLabel(mapping: any, fieldName?: string): string {
    if (!fieldName) return '';
    if (fieldName === 'Id') return `Id (Standard ${this.targetCrmId.toUpperCase()} ID)`;
    
    if (!mapping.parentObjectName) return fieldName;
    const parentFields = this.parentObjectFieldsCache[mapping.parentObjectName] || [];
    const field = parentFields.find((f: any) => f.name === fieldName);
    return field ? `${field.label} (${field.name})` : fieldName;
  }

  getFilteredParentFields(mapping: any): any[] {
    if (!mapping.parentObjectName) return [];
    const parentFields = this.parentObjectFieldsCache[mapping.parentObjectName] || [];

    if (!mapping.parentSearchQuery) return parentFields;
    const query = mapping.parentSearchQuery.toLowerCase();
    return parentFields.filter(f => f.label.toLowerCase().includes(query) || f.name.toLowerCase().includes(query));
  }

  toggleParentDropdown(mapping: any, event: Event) {
    event.stopPropagation();
    const wasOpen = mapping.isParentDropdownOpen;
    this.closeAllDropdowns();
    mapping.isParentDropdownOpen = !wasOpen;
    if (mapping.isParentDropdownOpen) mapping.parentSearchQuery = '';
  }

  selectParentField(mapping: any, fieldName: string) {
    mapping.relationalExtIdField = fieldName;
    mapping.isParentDropdownOpen = false;
  }
}