import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpEventType, HttpParams, HttpResponse } from '@angular/common/http';
import { Observable, filter, map, tap, timeout } from 'rxjs';
import { environment } from 'src/environments/environment';

export interface StagedMigrationFile {
  fileId: string;
  originalName: string;
  extension: string;
  sizeBytes: number;
  sheets: string[];
  headersMap: Record<string, string[]>;
  sampleRows: Record<string, Record<string, unknown>[]>;
  rowCounts: Record<string, number | null>;
}

export interface RunFailurePage {
  total: number;
  rows: Array<{
    jobIdx: number;
    rowIdx: number;
    error: string | null;
    record: Record<string, unknown>;
  }>;
}

@Injectable({
  providedIn: 'root'
})
export class MigrationService {
  private http = inject(HttpClient);
  private baseUrl = `${environment.apiUrl}/api`;

  getAllObjects(crmId: string, role: 'source' | 'target' = 'target'): Observable<any[]> {
    const params = new HttpParams().set('role', role);
    return this.http.get<any[]>(`${this.baseUrl}/metadata/${crmId.toLowerCase()}/objects`, { params }).pipe(timeout(30000));
  }

  getObjectFields(crmId: string, objectName: string, role: 'source' | 'target' = 'target'): Observable<any> {
    const params = new HttpParams().set('role', role);
    return this.http.get<any>(`${this.baseUrl}/metadata/${crmId.toLowerCase()}/fields/${objectName}`, {
      params: params
    }).pipe(timeout(30000));
  }

  migrateDataViaHttp(payload: any): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/migration/migrate-data`, payload);
  }

  stageMigrationFile(file: File, onProgress: (progress: number) => void): Observable<StagedMigrationFile> {
    const formData = new FormData();
    formData.append('file', file, file.name);

    return this.http.post<StagedMigrationFile>(`${this.baseUrl}/migration/upload`, formData, {
      observe: 'events',
      reportProgress: true
    }).pipe(
      tap((event) => {
        if (event.type === HttpEventType.UploadProgress && event.total) {
          onProgress(Math.round((event.loaded / event.total) * 100));
        }
      }),
      filter((event): event is HttpResponse<StagedMigrationFile> => event.type === HttpEventType.Response),
      map((event) => {
        if (!event.body) throw new Error('Migration file upload returned no response.');
        return event.body;
      }),
      timeout(2 * 60 * 60 * 1000)
    );
  }

  resultExportUrl(runId: string, state: 'success' | 'error'): string {
    return `${this.baseUrl}/runs/${encodeURIComponent(runId)}/export/${state}`;
  }

  getRunFailures(runId: string, offset: number, limit: number): Observable<RunFailurePage> {
    const params = new HttpParams()
      .set('state', 'error')
      .set('offset', offset)
      .set('limit', limit);
    return this.http.get<RunFailurePage>(`${this.baseUrl}/runs/${encodeURIComponent(runId)}/failures`, { params })
      .pipe(timeout(30000));
  }
}