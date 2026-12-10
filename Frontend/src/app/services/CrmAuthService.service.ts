import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable } from 'rxjs';
import { ToastrService } from 'ngx-toastr';
import { environment } from 'src/environments/environment';

export interface CrmConnection {
  id?: string;
  user_id?: string;
  crm_type: string;
  connection_role: 'source' | 'target';
  subdomain?: string;
  region?: string;
  instance_url?: string;
  api_domain?: string;
  accounts_server?: string;
  environment?: string;
  token_expired?: boolean;
  status?: 'connected' | 'expired';
}

@Injectable({
  providedIn: 'root'
})
export class CrmAuthService {
  private http = inject(HttpClient);
  private toastr = inject(ToastrService);

  private apiBaseUrl = `${environment.apiUrl}/api/crm`;

  getUserConnections(): Observable<CrmConnection[]> {
    return this.http.get<CrmConnection[]>(`${this.apiBaseUrl}/connections`);
  }

  connectCrm(crmId: string, side: 'source' | 'target', subdomain?: string, region?: string, environment: string = 'production'): void {
    const safeCrmId = crmId.toLowerCase();

    let requestUrl = `${this.apiBaseUrl}/auth/${safeCrmId}/login?side=${side}`;

    if (subdomain) {
      requestUrl += `&subdomain=${encodeURIComponent(subdomain)}`;
    }
    if (safeCrmId === 'zoho' && region) {
      requestUrl += `&region=${encodeURIComponent(region)}`;
    }
    if (safeCrmId === 'salesforce') {
      requestUrl += `&environment=${encodeURIComponent(environment)}`;
    }

    this.http.get<{ url: string }>(requestUrl).subscribe({
      next: (response) => {
        if (response?.url) {
          window.location.href = response.url;
        } else {
          console.error(`Backend failed to generate a valid OAuth URL for ${crmId}.`);
        }
      },
      error: (error: HttpErrorResponse) => {
        const reason = error.status === 401
          ? 'Your SureShift session is missing or expired. Sign in to SureShift again.'
          : `The request failed${error.status ? ` with HTTP ${error.status}` : ''}.`;
        console.error(`Failed to initialize ${safeCrmId} ${side} CRM authentication: ${reason}`);
        this.toastr.error(reason, 'CRM authentication could not start');
      }
    });
  }

  disconnectCrm(side: 'source' | 'target'): Observable<any> {
    return this.http.delete(`${this.apiBaseUrl}/connections/${side}`);
  }
}