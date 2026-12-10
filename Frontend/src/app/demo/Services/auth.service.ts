import { Injectable, inject, signal } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable, of, throwError } from 'rxjs';
import { catchError, finalize, map, shareReplay, switchMap, tap } from 'rxjs/operators';
import { Router } from '@angular/router';
import { environment } from 'src/environments/environment';

export interface AuthUser {
  id: string;
  email: string;
  full_name: string;
}

export interface AuthResponse {
  success: boolean;
  csrf_token?: string;
  message?: string;
  user?: AuthUser;
}

@Injectable({
  providedIn: 'root'
})
export class AuthService {
  private http = inject(HttpClient);
  private router = inject(Router);

  private apiUrl = `${environment.apiUrl}/api/auth`;
  private sessionCheck$: Observable<boolean> | null = null;

  currentUser = signal<AuthUser | null>(null);
  csrfToken = signal<string | null>(null);
  private sessionInitialized = signal(false);

  constructor() {
    localStorage.removeItem('supabase_token');
    localStorage.removeItem('supabase_refresh');
    localStorage.removeItem('supabase_user');
    if (localStorage.getItem('sureshift_browser_data_cleanup_v1') !== '1') {
      this.clearSensitiveBrowserData();
      localStorage.setItem('sureshift_browser_data_cleanup_v1', '1');
    }
  }

  private clearSensitiveBrowserData(): void {
    for (const key of Object.keys(localStorage)) {
      if (key === 'crm_query_history' || /_map_/i.test(key) || /_mapping_templates$/i.test(key)) {
        localStorage.removeItem(key);
      }
    }
  }

  private ensureCsrf(): Observable<string> {
    const existing = this.csrfToken();
    if (existing) return of(existing);

    return this.http.get<AuthResponse>(`${this.apiUrl}/csrf`).pipe(
      map((response) => {
        if (!response.csrf_token) throw new Error('CSRF token endpoint returned no token.');
        this.csrfToken.set(response.csrf_token);
        return response.csrf_token;
      })
    );
  }

  ensureSession(): Observable<boolean> {
    if (this.sessionInitialized()) return of(this.isLoggedIn());
    if (this.sessionCheck$) return this.sessionCheck$;

    this.sessionCheck$ = this.ensureCsrf().pipe(
      switchMap(() => this.http.get<AuthResponse>(`${this.apiUrl}/session`)),
      map((response) => {
        this.currentUser.set(response.user ?? null);
        if (response.csrf_token) this.csrfToken.set(response.csrf_token);
        this.sessionInitialized.set(true);
        return this.isLoggedIn();
      }),
      catchError((error) => {
        if (error?.status === 401) {
          this.currentUser.set(null);
          this.sessionInitialized.set(true);
          return of(false);
        }
        return throwError(() => error);
      }),
      finalize(() => { this.sessionCheck$ = null; }),
      shareReplay(1)
    );
    return this.sessionCheck$;
  }

  login(credentials: { email: string; password: string }): Observable<AuthResponse> {
    return this.ensureCsrf().pipe(
      switchMap(() => this.http.post<AuthResponse>(`${this.apiUrl}/login`, credentials)),
      tap((response) => {
        if (response.success) {
          this.currentUser.set(response.user ?? null);
          this.sessionInitialized.set(true);
          if (response.csrf_token) this.csrfToken.set(response.csrf_token);
        }
      })
    );
  }

  signup(data: { email: string; password: string; full_name: string }): Observable<AuthResponse> {
    return this.ensureCsrf().pipe(
      switchMap(() => this.http.post<AuthResponse>(`${this.apiUrl}/signup`, data))
    );
  }

  refreshToken(): Observable<AuthResponse> {
    return this.http.post<AuthResponse>(`${this.apiUrl}/refresh`, {}).pipe(
      tap((response) => {
        if (response.csrf_token) this.csrfToken.set(response.csrf_token);
      })
    );
  }

  updateEmail(newEmail: string): Observable<unknown> {
    return this.http.put(`${this.apiUrl}/update-email`, { new_email: newEmail });
  }

  isLoggedIn(): boolean {
    return !!this.currentUser();
  }

  forgotPassword(email: string): Observable<AuthResponse> {
    return this.ensureCsrf().pipe(
      switchMap(() => this.http.post<AuthResponse>(`${this.apiUrl}/forgot-password`, { email }))
    );
  }

  forceLogout(): void {
    this.clearLocalSession();
  }

  private clearLocalSession(): void {
    localStorage.removeItem('supabase_token');
    localStorage.removeItem('supabase_refresh');
    localStorage.removeItem('supabase_user');
    this.clearSensitiveBrowserData();
    this.currentUser.set(null);
    this.csrfToken.set(null);
    this.sessionInitialized.set(true);
    this.router.navigate(['/login'], { replaceUrl: true });
  }

  logout(): void {
    this.ensureCsrf().pipe(
      switchMap(() => this.http.post(`${this.apiUrl}/logout`, {}))
    ).subscribe({
      next: () => this.clearLocalSession(),
      error: () => this.clearLocalSession()
    });
  }
}
