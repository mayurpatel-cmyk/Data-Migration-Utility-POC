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
    return this.http.post<any>(`${this.baseUrl}/validate`, formData).pipe(timeout(300000));
  }

  revalidateData(payload: any): Observable<any> {
    return this.http.post<any>(`${this.baseUrl}/revalidate`, payload).pipe(timeout(60000));
  }
}