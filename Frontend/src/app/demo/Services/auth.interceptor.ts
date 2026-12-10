import { HttpInterceptorFn, HttpErrorResponse } from '@angular/common/http';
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

function isCrmSessionError(error: HttpErrorResponse): boolean {
  const detail = error?.error?.detail;
  return !!detail && typeof detail === 'object' && detail.code === 'CRM_SESSION_EXPIRED';
}


const PUBLIC_AUTH_SUFFIXES = [
  '/api/auth/csrf',
  '/api/auth/login',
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
  if (!isApiRequest) {
    return next(req);
  }

  const headers: Record<string, string> = {};
  const csrfToken = authService.csrfToken();
  if (csrfToken) {
    headers['X-CSRF-Token'] = csrfToken;
  }

  if (PUBLIC_AUTH_SUFFIXES.some((suffix) => req.url.endsWith(suffix))) {
    return next(req.clone({ withCredentials: true, setHeaders: headers }));
  }

  const authReq = req.clone({ withCredentials: true, setHeaders: headers });

  return next(authReq).pipe(
    catchError((error: HttpErrorResponse) => {
      if (error.status !== 401 || isCrmSessionError(error)) {
        return throwError(() => error);
      }

      return refreshOnce(authService).pipe(
        catchError((err) => {
          authService.forceLogout();
          return throwError(() => err);
        }),
        switchMap(() => next(authReq))
      );
    })
  );
};