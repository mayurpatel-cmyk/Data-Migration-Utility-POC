import { Component, OnDestroy, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, Router } from '@angular/router';
import { Subscription } from 'rxjs';

export type DocTab = 'overview' | 'workflow' | 'features' | 'crms' | 'dataprep' | 'recovery' | 'faq' | 'technical';
type CrmName = 'salesforce' | 'zoho' | 'zendesk' | 'hubspot';
type SourceChoice = CrmName | 'csv';
type FeatureCategory = 'Plan' | 'Map' | 'Validate' | 'Migrate' | 'Recover' | 'Review';

interface GuideNavigationItem {
  id: DocTab;
  label: string;
  description: string;
}

interface WorkflowStep {
  id: string;
  title: string;
  summary: string;
  actions: string[];
  caution?: string;
}

interface FeatureCard {
  title: string;
  category: FeatureCategory;
  summary: string;
  details: string[];
  keywords: string[];
}

interface CrmProfile {
  id: CrmName;
  name: string;
  query: string;
  keyField: string;
  writeBehavior: string;
  fileSupport: string;
  limits: string[];
  keywords: string[];
}

interface GuideQuestion {
  question: string;
  answer: string;
  keywords: string[];
}

interface SearchResult {
  title: string;
  summary: string;
  tab: DocTab;
  crm?: CrmName;
}

const CRM_NAMES: readonly CrmName[] = ['salesforce', 'zoho', 'zendesk', 'hubspot'];
const LEGACY_TABS: Record<string, DocTab> = {
  specs: 'technical',
  salesforce: 'crms',
  zendesk: 'crms',
  hubspot: 'crms',
  zoho: 'crms',
  dataprep: 'dataprep',
  faq: 'faq'
};

const CRM_PROFILES: Record<CrmName, CrmProfile> = {
  salesforce: {
    id: 'salesforce',
    name: 'Salesforce',
    query: 'SOQL',
    keyField: 'Salesforce upsert requires a target field marked as External ID. Choose the correct production or sandbox org when connecting.',
    writeBehavior: 'Update uses the Salesforce upsert path and reverts rows that did not match; review the migration report for created, updated, and failed rows.',
    fileSupport: 'Salesforce file adapters support linked files. Bulk ZIP is available only when both source and target are Salesforce; other CRM pairs use REST.',
    limits: ['Default Bulk API write batches are 5,000 records.', 'Large file support and upload limits depend on the adapter path and Salesforce API limits.'],
    keywords: ['soql', 'bulk zip', 'external id', 'sandbox', 'files', 'attachments']
  },
  zoho: {
    id: 'zoho',
    name: 'Zoho CRM',
    query: 'COQL',
    keyField: 'Upsert uses a target field and duplicate-check configuration. Confirm the selected field is appropriate for matching.',
    writeBehavior: 'Update uses the Zoho upsert path and reverts rows that did not match; review the report before treating the operation as update-only.',
    fileSupport: 'Zoho has a registered linked-file adapter. Supported file behavior and limits depend on the selected object and API permissions.',
    limits: ['COQL query results are capped at 200 records per request.', 'Bulk upsert batches contain up to 100 records.'],
    keywords: ['coql', 'duplicate check', 'picklist', 'file', 'attachment']
  },
  zendesk: {
    id: 'zendesk',
    name: 'Zendesk',
    query: 'Search API syntax for supported resources; custom objects use their supported object filter format.',
    keyField: 'Zendesk matching uses its external_id or the adapter-specific key. Verify the target field and uniqueness before an update.',
    writeBehavior: 'Update uses Zendesk-specific update endpoints. Rate limits can pause work; use the saved run to resume when it is safe.',
    fileSupport: 'Linked attachments are supported on tickets. Other object/file combinations may be skipped by the adapter.',
    limits: ['Zendesk API rate limits vary by account and endpoint.', 'The file adapter supports ticket attachments; check the target upload limit and required scopes.'],
    keywords: ['search api', 'tickets', 'organization', 'external_id', 'attachments', 'rate limit']
  },
  hubspot: {
    id: 'hubspot',
    name: 'HubSpot',
    query: 'Search API filterGroups JSON',
    keyField: 'Upsert uses a target idProperty. Choose a property that correctly identifies the record.',
    writeBehavior: 'Update uses HubSpot-specific update endpoints. Standard associations can be mapped with the supported __assoc__<object> pseudo-fields.',
    fileSupport: 'HubSpot has a registered file adapter. File migration requires the appropriate file scopes and is subject to HubSpot object and upload limits.',
    limits: ['Batch upsert/create calls contain up to 100 records.', 'Only the standard association pseudo-fields exposed by the UI are covered; arbitrary custom association types are not implied.'],
    keywords: ['filtergroups', 'associations', 'idproperty', 'files', 'attachments', 'pseudo-fields']
  }
};

const WORKFLOW_STEPS: readonly WorkflowStep[] = [
  {
    id: 'connect',
    title: 'Connect the source and target',
    summary: 'Authorize the CRM that contains your data as Source and the destination CRM as Target.',
    actions: [
      'Open Connections and authorize each required slot using the CRM OAuth flow.',
      'A slot holds one active CRM connection; connecting another CRM to that slot replaces it.',
      'Use an account with the CRM permissions and file scopes required for the objects and features you plan to use.'
    ],
    caution: 'For CSV → CRM, only a Target connection is required. Recovery actions must use the same source and target organizations as the saved run.'
  },
  {
    id: 'choose-data',
    title: 'Choose a migration path and data scope',
    summary: 'Use a live CRM query or upload a CSV/XLSX file, then choose the objects and records to include.',
    actions: [
      'For CRM → CRM, select source and target objects and preview your CRM-native query before running.',
      'For CSV → CRM, upload the file and map its headers to target fields.',
      'Use the date-range filter for inclusive date windows. It is supported across Salesforce, Zoho, Zendesk, and HubSpot.',
      'For children of previously migrated parents, use {{MIGRATED:<Object>}} only in supported Salesforce or Zendesk queries and keep the same CRM organization pair.'
    ],
    caution: 'The migrated-parent token is not a general query feature for Zoho or HubSpot. Relative-date filters are not supported.'
  },
  {
    id: 'map',
    title: 'Map fields and relationships',
    summary: 'Review every suggested mapping, required target field, match key, and relationship before validating.',
    actions: [
      'Use AI Auto-Map as a starting point; review suggestions and manually resolve important or low-confidence fields.',
      'Set the target match key for Update/Upsert paths that require keyed matching. Salesforce external-ID fields must be configured as External ID.',
      'For parent/child jobs, map the relationship key and review the automatically ordered job queue.',
      'For HubSpot standard associations, use the supported __assoc__<object> pseudo-fields where available.'
    ],
    caution: 'AI mapping suggestions are not guaranteed to be correct. Relationship metadata can vary by CRM; verify custom Salesforce relationship names.'
  },
  {
    id: 'prepare',
    title: 'Validate and prepare values',
    summary: 'Validate against the target schema, correct rejected values, and revalidate before writing.',
    actions: [
      'Run validation and inspect row-level reasons for missing required fields, invalid types, duplicates, and picklist values.',
      'Correct supported values in the UI and revalidate the same session instead of uploading the same file again.',
      'Enable picklist synchronization when you intend to create missing target values; use CSV picklist analysis to preview without writing.',
      'Check date formats, booleans, IDs, empty values, and duplicate match keys in your source.'
    ],
    caution: 'Validation does not migrate records. It uses temporary staging data; validation sessions are normally cleaned up after seven days.'
  },
  {
    id: 'run',
    title: 'Run the migration',
    summary: 'Choose the operation mode, run a small representative job first, and monitor progress and errors.',
    actions: [
      'Choose Insert, Update, or Upsert based on the target CRM behavior and your match-key configuration.',
      'Review the dependency-sorted job order before starting multi-object migrations.',
      'For files, review the separate source/target API-budget estimate and choose full, reduced, or cancel scope.',
      'Keep the browser connection available during execution and save the run ID for recovery.'
    ],
    caution: 'File migration has separate quota estimates and adapter-specific limits. Do not treat its precheck as a guarantee for ordinary record-write API budgets.'
  },
  {
    id: 'review',
    title: 'Review reports and finish cutover',
    summary: 'Reconcile counts and report files, resolve failures, then cut users over only when results are acceptable.',
    actions: [
      'Review Migration History, the audit PDF (run identity, source-to-target scope, outcome, and success/failure/skip counts), and success/error CSV reports.',
      'Confirm source, success, failure, skipped, and duplicate counts make sense for the selected scope.',
      'Use Analytics to compare pathways, objects, trends, validation rates, and common errors.',
      'If reports were queued while Supabase was unavailable, retry pending report synchronization from Migration History.'
    ],
    caution: 'SureShift is an on-demand migration tool, not a continuous bidirectional synchronization service.'
  }
];

const FEATURE_CARDS: readonly FeatureCard[] = [
  {
    title: 'CRM connections and schema discovery',
    category: 'Plan',
    summary: 'Connect Salesforce, Zoho CRM, Zendesk, or HubSpot and discover live objects and fields.',
    details: [
      'Source and Target are two active connection slots; a new connection replaces the existing CRM in that slot.',
      'CRM OAuth tokens are refreshed and retried on supported requests when they expire.',
      'Available objects, fields, required flags, picklists, and relationship metadata come from each connected CRM.'
    ],
    keywords: ['oauth', 'connection', 'metadata', 'objects', 'fields', 'token refresh']
  },
  {
    title: 'Query preview, date filters, and parent scope',
    category: 'Plan',
    summary: 'Preview records with CRM-specific query formats, date windows, and supported migrated-parent filters.',
    details: [
      'Query formats include SOQL, COQL, Zendesk search syntax, and HubSpot filterGroups JSON.',
      'Inclusive date-range filters are translated for all four CRMs, with UTC-offset handling where required.',
      'The {{MIGRATED:<Object>}} token uses SureShift ID maps for supported Salesforce and Zendesk queries; it is not universal across CRM query engines.'
    ],
    keywords: ['query', 'soql', 'coql', 'zendesk search', 'filtergroups', 'date', 'parent', 'migrated']
  },
  {
    title: 'AI-assisted field mapping',
    category: 'Map',
    summary: 'Combine exact, conceptual, lexical, semantic, type, picklist, and role signals to suggest mappings.',
    details: [
      'Auto-map returns suggested mappings and highlights unmapped required target fields.',
      'Ollama embeddings power local semantic suggestions. Exact/concept/lexical/type matching remains available without Ollama.',
      'Optional LLM reranking requires a separately configured local model. Always review generated mappings.'
    ],
    keywords: ['ai', 'ollama', 'auto map', 'mapping', 'embedding', 'semantic']
  },
  {
    title: 'CSV/XLSX and live CRM validation',
    category: 'Validate',
    summary: 'Validate uploaded files or stream CRM records through target-aware checks before migration.',
    details: [
      'CSV/XLSX validation is processed in chunks; live CRM validation streams in 1,000-row chunks.',
      'Validation stores session rows in local SQLite staging and supports correcting rows and revalidating the same session.',
      'Validation reports valid, invalid, duplicate, and row-level error information. Staging files are swept hourly after seven days by default.'
    ],
    keywords: ['csv', 'xlsx', 'validation', 'staging', 'revalidate', 'errors', 'duplicates']
  },
  {
    title: 'Picklist analysis and synchronization',
    category: 'Validate',
    summary: 'Preview missing CSV picklist values or synchronize eligible source values before writing records.',
    details: [
      'CSV picklist analysis is read-only and shows missing values before you decide what to synchronize.',
      'Picklist synchronization is CRM-specific and requires appropriate target metadata permissions.',
      'Salesforce target picklist values are checked before record writes; unknown values can reject affected rows.'
    ],
    keywords: ['picklist', 'dropdown', 'values', 'csv analysis', 'salesforce']
  },
  {
    title: 'Dependency-aware records and relationships',
    category: 'Migrate',
    summary: 'Order related object jobs, resolve parent IDs, and handle self/circular references in later passes.',
    details: [
      'The job queue is sorted based on mapped relationships so parents are available before children.',
      'A persistent per-user, per-organization-pair ID map supports relationships across separate runs.',
      'HubSpot standard associations are read/written using supported __assoc__<object> pseudo-fields after target records exist.'
    ],
    keywords: ['relationships', 'references', 'dependency', 'parent', 'child', 'id map', 'hubspot associations']
  },
  {
    title: 'CRM-specific Insert, Update, and Upsert behavior',
    category: 'Migrate',
    summary: 'Write behavior differs by CRM; choose a match key and verify the resulting report.',
    details: [
      'Salesforce and Zoho use upsert-based Update paths with a revert step for rows that did not match.',
      'HubSpot and Zendesk use update-specific API paths.',
      'Duplicate unique keys inside a write batch are deduped last-row-wins and reported; do not assume every CRM interprets Update identically.'
    ],
    keywords: ['insert', 'update', 'upsert', 'external id', 'dedupe', 'duplicate']
  },
  {
    title: 'Resumable runs and failed-row recovery',
    category: 'Recover',
    summary: 'Resume saved work, retry failed rows, correct values, or intentionally restart a run.',
    details: [
      'Run state stores frozen source rows and segment results in local SQLite so resume does not re-extract frozen jobs.',
      'Recovery supports failure groups, row edits, bulk corrections, requeue/discard, and retrying failed rows.',
      'Org identity is checked before recovery. Same-org colleagues may recover eligible runs when connected to the same organization pair.',
      'Restart replays from the saved configuration and can duplicate target data; use it only intentionally.'
    ],
    keywords: ['resume', 'retry', 'restart', 'cancel', 'failed rows', 'run id', 'same org']
  },
  {
    title: 'File and attachment migration',
    category: 'Migrate',
    summary: 'Move linked files through the four registered adapters with a separate quota estimate and checkpoint.',
    details: [
      'File adapters are registered for Salesforce, Zoho, Zendesk, and HubSpot; supported objects and file semantics differ by adapter.',
      'Zendesk attachments are ticket-only. HubSpot requires file scopes. Check the selected CRM adapter for its target size limits.',
      'The file estimator checks source and target budgets independently and can offer a safe reduced record scope.',
      'Bulk ZIP is only available Salesforce-to-Salesforce; other supported CRM pairs use REST. File IDs are checkpointed for resume.'
    ],
    keywords: ['file', 'attachment', 'bulk zip', 'rest', 'api budget', 'quota', 'scope']
  },
  {
    title: 'History, reports, analytics, and maintenance',
    category: 'Review',
    summary: 'Review migration and validation history, explore analytics, and recover report uploads.',
    details: [
      'History supports CRM, object, and date filters; analytics include totals, pathways, trends, validation rates, and common errors.',
      'PDF and CSV reports are stored through Supabase Storage. Pending uploads can be spooled locally and synchronized later.',
      'A daily Supabase network probe is configurable. Validation staging is cleaned after seven days by default; run databases and ID maps have no default age cleanup.'
    ],
    keywords: ['history', 'reports', 'analytics', 'dashboard', 'supabase', 'network probe', 'cleanup']
  }
];

const DATA_PREP_TIPS = [
  {
    title: 'Required fields and permissions',
    description: 'Map required target fields and confirm the connected user can create/update the selected objects and fields.'
  },
  {
    title: 'Dates, times, and time zones',
    description: 'Use parseable dates and select an inclusive date range with the intended UTC offset. Relative-date query filters are not supported.'
  },
  {
    title: 'IDs and spreadsheet safety',
    description: 'Format long CRM identifiers as text in Excel before editing or saving; spreadsheet numeric conversion can alter long IDs.'
  },
  {
    title: 'Picklists and booleans',
    description: 'Use values accepted by the target picklist and its active configuration. Preview CSV picklist differences before synchronization.'
  },
  {
    title: 'Empty values and data types',
    description: 'Empty-ish strings are normalized and type conversions can reject malformed data. Review validation errors instead of assuming coercion is lossless.'
  },
  {
    title: 'Duplicate match keys',
    description: 'Use a stable, unique target key for Update/Upsert. Duplicate keys in one write batch are collapsed last-row-wins and reported.'
  },
  {
    title: 'Large files and attachments',
    description: 'Keep source files linked to supported objects, request the needed CRM scopes, and budget disk space for temporary file staging.'
  }
] as const;

const GUIDE_QUESTIONS: readonly GuideQuestion[] = [
  {
    question: 'Does validation write records to my target CRM?',
    answer: 'No. Validation checks and stages rows before migration. Target writes happen when you start the migration job.',
    keywords: ['validate', 'validation', 'write', 'target']
  },
  {
    question: 'What should I do if the browser disconnects during a run?',
    answer: 'Use the saved run ID and choose Resume after reconnecting. The backend checkpoint stores frozen rows and segment outcomes; keep the run database on persistent storage.',
    keywords: ['disconnect', 'resume', 'run id', 'browser']
  },
  {
    question: 'Will Restart duplicate records?',
    answer: 'It can. Restart replays the saved configuration from the beginning. Prefer Resume for unsettled work and Retry failed for failed rows, and review the duplicate acknowledgment before restarting.',
    keywords: ['restart', 'duplicate', 'resume', 'retry']
  },
  {
    question: 'Can I retry only failed rows?',
    answer: 'Yes. Use Retry failed from a completed run or edit/requeue selected failure groups in the recovery panel.',
    keywords: ['retry', 'failed', 'failure', 'requeue']
  },
  {
    question: 'Why are some records skipped during file migration?',
    answer: 'Linked-file support depends on source and target adapters, object type, file scopes, and API budgets. Zendesk attachments are ticket-only; review the precheck and file-specific results.',
    keywords: ['file', 'attachment', 'skip', 'unsupported', 'scope']
  },
  {
    question: 'Why did an Update operation create or revert a record?',
    answer: 'Update behavior differs by CRM. Salesforce and Zoho use upsert plus a revert step for unmatched rows, while HubSpot and Zendesk use update-specific paths. Check the target key and the row report.',
    keywords: ['update', 'revert', 'created', 'upsert', 'key']
  },
  {
    question: 'Can I use a migrated-parent query on every CRM?',
    answer: 'No. The {{MIGRATED:<Object>}} token expands for Salesforce and supported Zendesk query objects. It is not a universal Zoho/HubSpot query feature.',
    keywords: ['migrated', 'parent', 'query', 'scope']
  },
  {
    question: 'How long are validation sessions and migration runs retained?',
    answer: 'Validation staging databases are swept hourly after seven days by default. Run databases and cross-run ID maps have no default age-based cleanup; keep them on persistent storage and define your own retention policy.',
    keywords: ['retention', 'staging', 'seven days', 'run database', 'id map']
  },
  {
    question: 'What if an audit report did not reach Supabase?',
    answer: 'Reports can be spooled locally while Supabase is unavailable. Use the pending-report synchronization action in Migration History after connectivity returns.',
    keywords: ['report', 'supabase', 'pending', 'history', 'sync']
  }
];

const NAVIGATION: readonly GuideNavigationItem[] = [
  { id: 'overview', label: 'Start here', description: 'Choose your migration path and see what to expect.' },
  { id: 'workflow', label: 'Migration workflow', description: 'Follow the end-to-end migration steps.' },
  { id: 'features', label: 'Features', description: 'Browse the full feature and behavior reference.' },
  { id: 'crms', label: 'CRM reference', description: 'Compare query syntax, matching, and adapter notes.' },
  { id: 'dataprep', label: 'Data preparation', description: 'Prepare fields, files, dates, and keys.' },
  { id: 'recovery', label: 'Run recovery', description: 'Resume, retry failures, or restart safely.' },
  { id: 'faq', label: 'Troubleshooting', description: 'Search answers to common migration questions.' },
  { id: 'technical', label: 'Storage & requirements', description: 'Understand runtime requirements and persistent state.' }
];

@Component({
  selector: 'app-migration-docs',
  standalone: true,
  imports: [CommonModule],
  templateUrl: './migration-docs.component.html',
  styleUrls: ['./migration-docs.component.scss']
})
export class MigrationDocsComponent implements OnInit, OnDestroy {
  readonly navigation = NAVIGATION;
  readonly workflowSteps = WORKFLOW_STEPS;
  readonly featureCards = FEATURE_CARDS;
  readonly dataPrepTips = DATA_PREP_TIPS;
  readonly questions = GUIDE_QUESTIONS;
  readonly crmProfiles = CRM_PROFILES;
  readonly crmNames = CRM_NAMES;
  readonly featureCategories: readonly ('All' | FeatureCategory)[] = ['All', 'Plan', 'Map', 'Validate', 'Migrate', 'Recover', 'Review'];

  activeTab: DocTab = 'overview';
  selectedCrm: CrmName = 'salesforce';
  sourceChoice: SourceChoice = 'salesforce';
  targetCrm: CrmName = 'zoho';
  activeCategory: 'All' | FeatureCategory = 'All';
  searchTerm = '';
  completedStepIds: string[] = [];
  isPrinting = false;
  printError = '';

  private routeSub?: Subscription;
  private printFallbackTimer?: number;
  private readonly onAfterPrint = () => this.finishPrinting();

  constructor(
    private readonly route: ActivatedRoute,
    private readonly router: Router
  ) {}

  ngOnInit(): void {
    this.routeSub = this.route.queryParamMap.subscribe((params) => {
      const requested = params.get('tab') ?? '';
      const crmParam = params.get('crm');
      const legacyCrm = this.isCrmName(requested) ? requested : undefined;

      this.activeTab = this.isDocTab(requested) ? requested : (LEGACY_TABS[requested] ?? 'overview');
      if (legacyCrm) {
        this.selectedCrm = legacyCrm;
      } else if (crmParam && this.isCrmName(crmParam)) {
        this.selectedCrm = crmParam;
      }
    });
    window.addEventListener('afterprint', this.onAfterPrint);
  }

  ngOnDestroy(): void {
    this.routeSub?.unsubscribe();
    window.removeEventListener('afterprint', this.onAfterPrint);
    if (this.printFallbackTimer !== undefined) {
      window.clearTimeout(this.printFallbackTimer);
    }
  }

  get progressCount(): number {
    return this.completedStepIds.length;
  }

  get progressPercent(): number {
    return Math.round((this.progressCount / this.workflowSteps.length) * 100);
  }

  get filteredFeatures(): readonly FeatureCard[] {
    const query = this.normalize(this.searchTerm);
    return this.featureCards.filter((feature) => {
      const matchesCategory = this.activeCategory === 'All' || feature.category === this.activeCategory;
      const text = this.normalize([
        feature.title,
        feature.category,
        feature.summary,
        ...feature.details,
        ...feature.keywords
      ].join(' '));
      return matchesCategory && (!query || text.includes(query));
    });
  }

  get filteredQuestions(): readonly GuideQuestion[] {
    const query = this.normalize(this.searchTerm);
    if (!query) {
      return this.questions;
    }
    return this.questions.filter((item) =>
      this.normalize(`${item.question} ${item.answer} ${item.keywords.join(' ')}`).includes(query)
    );
  }

  get searchResults(): readonly SearchResult[] {
    const query = this.normalize(this.searchTerm);
    if (query.length < 2) {
      return [];
    }

    const candidates: SearchResult[] = [
      ...this.workflowSteps.map((step) => ({
        title: step.title,
        summary: step.summary,
        tab: 'workflow' as const
      })),
      ...this.featureCards.map((feature) => ({
        title: feature.title,
        summary: feature.summary,
        tab: 'features' as const
      })),
      ...this.dataPrepTips.map((tip) => ({
        title: tip.title,
        summary: tip.description,
        tab: 'dataprep' as const
      })),
      ...this.questions.map((item) => ({
        title: item.question,
        summary: item.answer,
        tab: 'faq' as const
      })),
      ...this.crmNames.map((crm) => ({
        title: this.crmProfiles[crm].name,
        summary: `${this.crmProfiles[crm].query}. ${this.crmProfiles[crm].fileSupport}`,
        tab: 'crms' as const,
        crm
      }))
    ];

    return candidates
      .filter((item) => this.normalize(`${item.title} ${item.summary}`).includes(query))
      .slice(0, 7);
  }

  get sourceLabel(): string {
    return this.sourceChoice === 'csv' ? 'CSV / XLSX file' : this.crmProfiles[this.sourceChoice].name;
  }

  get targetLabel(): string {
    return this.crmProfiles[this.targetCrm].name;
  }

  get selectedSourceProfile(): CrmProfile | undefined {
    return this.sourceChoice === 'csv' ? undefined : this.crmProfiles[this.sourceChoice];
  }

  get pathwayNotes(): readonly string[] {
    const notes = this.sourceChoice === 'csv'
      ? [
          'Upload a CSV/XLSX file; a Target CRM connection is still required.',
          'Header extraction lets you prepare mappings before validating all rows.',
          'CSV picklist analysis previews missing values without changing the target.'
        ]
      : [
          `Use ${this.selectedSourceProfile?.query} or the source CRM’s supported query format to scope records.`,
          'Both source and target connections are required. Preview your query and inspect the object count before running.',
          'Date-range filters are available for all four CRM adapters.'
        ];

    if (this.sourceChoice === 'salesforce' && this.targetCrm === 'salesforce') {
      return [...notes, 'Salesforce-to-Salesforce is the only pair with the Bulk ZIP file strategy; REST is also available.'];
    }
    return [...notes, 'File migration uses REST for supported pairs other than Salesforce-to-Salesforce Bulk ZIP.'];
  }

  setActiveTab(tab: DocTab): void {
    this.activeTab = tab;
    this.router.navigate([], {
      relativeTo: this.route,
      queryParams: tab === 'crms' ? { tab, crm: this.selectedCrm } : { tab },
      queryParamsHandling: 'merge',
      replaceUrl: true
    });
  }

  selectCrm(crm: CrmName): void {
    this.selectedCrm = crm;
    if (this.activeTab === 'crms') {
      this.setActiveTab('crms');
    }
  }

  selectSource(event: Event): void {
    const value = (event.target as HTMLSelectElement).value;
    if (value === 'csv' || this.isCrmName(value)) {
      this.sourceChoice = value;
    }
  }

  selectTarget(event: Event): void {
    const value = (event.target as HTMLSelectElement).value;
    if (this.isCrmName(value)) {
      this.targetCrm = value;
    }
  }

  updateSearch(event: Event): void {
    this.searchTerm = (event.target as HTMLInputElement).value;
  }

  toggleStep(stepId: string, event: Event): void {
    const checked = (event.target as HTMLInputElement).checked;
    this.completedStepIds = checked
      ? [...new Set([...this.completedStepIds, stepId])]
      : this.completedStepIds.filter((id) => id !== stepId);
  }

  isStepComplete(stepId: string): boolean {
    return this.completedStepIds.includes(stepId);
  }

  resetChecklist(): void {
    this.completedStepIds = [];
  }

  setCategory(category: 'All' | FeatureCategory): void {
    this.activeCategory = category;
  }

  openSearchResult(result: SearchResult): void {
    if (result.crm) {
      this.selectedCrm = result.crm;
    }
    this.setActiveTab(result.tab);
  }

  downloadPDF(): void {
    this.printError = '';
    this.isPrinting = true;
    this.printFallbackTimer = window.setTimeout(() => {
      if (this.isPrinting) {
        this.printError = 'Print preview did not open. Check your browser pop-up/print settings and try again.';
        this.isPrinting = false;
      }
    }, 10000);
    window.setTimeout(() => window.print(), 150);
  }

  private finishPrinting(): void {
    this.isPrinting = false;
    if (this.printFallbackTimer !== undefined) {
      window.clearTimeout(this.printFallbackTimer);
      this.printFallbackTimer = undefined;
    }
  }

  private isDocTab(value: string): value is DocTab {
    return this.navigation.some((item) => item.id === value);
  }

  private isCrmName(value: string): value is CrmName {
    return CRM_NAMES.includes(value as CrmName);
  }

  private normalize(value: string): string {
    return value.toLocaleLowerCase().trim();
  }
}
