import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable, timeout } from 'rxjs';
import { environment } from 'src/environments/environment';

@Injectable({
  providedIn: 'root'
})
export class ValidationApiService {
  private http = inject(HttpClient);
  
  private baseUrl = `${environment.apiUrl}/api/python`;

  extractHeaders(formData: FormData): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/extract-headers`, formData).pipe(timeout(60000));
  }

  validateData(formData: FormData): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/validate`, formData).pipe(timeout(2 * 60 * 60 * 1000));
  }

  validateStagedData(payload: { fileId: string; config: any }): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/validate-staged`, payload).pipe(timeout(2 * 60 * 60 * 1000));
  }

  /** Starts validation as a background job on the server; returns immediately with { jobId, validationId }. */
  startStagedValidation(payload: { fileId: string; config: any }): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/validate-staged/start`, payload).pipe(timeout(60000));
  }

  /** { state: queued|running|done|error|cancelled, progress: {...}, result?, error? } */
  getValidationJob(jobId: string): Observable<any> {
    return this.http.get<any>(`${this.baseUrl}/validate-staged/${encodeURIComponent(jobId)}/status`).pipe(timeout(15000));
  }

  cancelValidationJob(jobId: string): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/validate-staged/${encodeURIComponent(jobId)}/cancel`, {}).pipe(timeout(15000));
  }

  getInvalidRecords(validationId: string, offset: number, limit: number): Observable<any> {
    const params = { offset, limit };
    return this.http.get<any>(`${this.baseUrl}/validation/${encodeURIComponent(validationId)}/invalid-records`, { params })
      .pipe(timeout(30000));
  }

  revalidateStagedRecords(validationId: string, records: any[]): Observable<any> {
    return this.http.post<any>(
      `${this.baseUrl}/validation/${encodeURIComponent(validationId)}/revalidate`,
      { records }
    ).pipe(timeout(60000));
  }

  validationExportUrl(validationId: string, state: 'valid' | 'invalid' | 'duplicates'): string {
    return `${this.baseUrl}/validation/${encodeURIComponent(validationId)}/export/${state}`;
  }

  revalidateData(payload: any): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/revalidate`, payload).pipe(timeout(60000));
  }
}