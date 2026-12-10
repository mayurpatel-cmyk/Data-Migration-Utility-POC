/* eslint-disable @typescript-eslint/no-explicit-any */
import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpParams } from '@angular/common/http';
import { Observable, timeout } from 'rxjs';
import { environment } from 'src/environments/environment';

@Injectable({
  providedIn: 'root'
})
export class MappingApiService {
  private http = inject(HttpClient);
  private baseUrl = `${environment.apiUrl}/api`;

  getObjects(crmId: string, role: 'source' | 'target'): Observable<any[]> {
    const params = new HttpParams().set('role', role);
    
    return this.http.get<any[]>(`${this.baseUrl}/metadata/${crmId.toLowerCase()}/objects`, {
      params: params
    }).pipe(timeout(30000));
  }


  getFields(crmId: string, objectName: string, role: 'source' | 'target'): Observable<any> {
    const params = new HttpParams().set('role', role);
    
    return this.http.get<any>(`${this.baseUrl}/metadata/${crmId.toLowerCase()}/fields/${objectName}`, {
      params: params
    }).pipe(timeout(30000));
  }

  getAiAutoMapping(sourceFields: any[], targetFields: any[]): Observable<any> {
  return this.http.post<any>(
    `${this.baseUrl}/metadata/ai-auto-map`, 
    {
      sourceFields: sourceFields,
      targetFields: targetFields
    }
  );
}
}