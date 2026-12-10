import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Observable, timeout } from 'rxjs';
import { environment } from 'src/environments/environment';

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
}