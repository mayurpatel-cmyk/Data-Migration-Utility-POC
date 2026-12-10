import { HttpErrorResponse, HttpInterceptorFn, HttpRequest } from '@angular/common/http';
import { inject } from '@angular/core';
import { Observable, throwError } from 'rxjs';
import { catchError, finalize, map, shareReplay, switchMap } from 'rxjs/operators';
import { AuthService } from './auth.service';
import { environment } from 'src/environments/environment';

let refresh$: Observable<void> | null = null;

function refreshOnce(authService: AuthService): Observable<void> {
  if (!refresh$) {
    refresh$ = authService.refreshToken().pipe(
      map((res) => {
        if (!res?.success) throw new Error('Token refresh failed.');
      }),
      finalize(() => { refresh$ = null; }),
      shareReplay(1)
    );
  }
  return refresh$;
}

function errorCode(error: HttpErrorResponse): string | null {
  const detail = error?.error?.detail;
  return detail && typeof detail === 'object' ? String(detail.code ?? '') : null;
}

function withAuth(req: HttpRequest<unknown>, authService: AuthService): HttpRequest<unknown> {
  const csrfToken = authService.csrfToken();
  return req.clone({
    withCredentials: true,
    setHeaders: csrfToken ? { 'X-CSRF-Token': csrfToken } : {}
  });
}

const PUBLIC_AUTH_SUFFIXES = [
  '/api/auth/csrf',
  '/api/auth/login',
  '/api/auth/mfa/verify',
  '/api/auth/signup',
  '/api/auth/refresh',
  '/api/auth/logout',
  '/api/auth/forgot-password'
];

export const authInterceptor: HttpInterceptorFn = (req, next) => {
  const authService = inject(AuthService);

  const isApiRequest = environment.apiUrl
    ? req.url.startsWith(environment.apiUrl)
    : req.url.startsWith('/') && !req.url.startsWith('//');
  if (!isApiRequest) return next(req);

  if (PUBLIC_AUTH_SUFFIXES.some((suffix) => req.url.endsWith(suffix))) {
    return next(withAuth(req, authService));
  }

  return next(withAuth(req, authService)).pipe(
    catchError((error: HttpErrorResponse) => {
      const code = errorCode(error);
      if (code === 'MFA_REQUIRED') {
        authService.forceLogout();
        return throwError(() => error);
      }
      if (error.status !== 401 || code === 'CRM_SESSION_EXPIRED') {
        return throwError(() => error);
      }
      return refreshOnce(authService).pipe(
        catchError((err) => {
          authService.forceLogout();
          return throwError(() => err);
        }),
        // rebuild the request so it carries the CSRF token rotated by /refresh
        switchMap(() => next(withAuth(req, authService)))
      );
    })
  );
};