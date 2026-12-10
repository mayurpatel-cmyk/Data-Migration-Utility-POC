import { CommonModule } from '@angular/common';
import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { DomSanitizer, SafeUrl } from '@angular/platform-browser';
import { ToastrService } from 'ngx-toastr';
import { AuthService, MfaFactor } from 'src/app/demo/Services/auth.service';

@Component({
  selector: 'app-mfa-settings',
  standalone: true,
  imports: [CommonModule, FormsModule],
  templateUrl: './mfa-settings.component.html'
})
export class MfaSettingsComponent implements OnInit {
  private readonly authService = inject(AuthService);
  private readonly toastr = inject(ToastrService);
  private readonly sanitizer = inject(DomSanitizer);

  factors = signal<MfaFactor[]>([]);
  enrollment = signal<{ factor_id: string; qr_code: string; secret: string } | null>(null);
  verificationCode = signal('');
  loading = signal(false);

  // Angular's URL sanitizer rewrites data:image/svg+xml to "unsafe:...", so Supabase's QR image never renders.
  // The value comes from our own backend and is only used inside <img>, where SVG cannot run scripts.
  qrCodeUrl = computed<SafeUrl | null>(() => {
    const qr = this.enrollment()?.qr_code;
    if (!qr || !qr.startsWith('data:image/svg+xml')) return null;
    const body = qr.replace(/^data:image\/svg\+xml;(?:charset=)?utf-8,/i, '');
    let markup = body;
    if (!body.trimStart().startsWith('<')) {
      try { markup = decodeURIComponent(body); } catch { return null; }
    }
    return this.sanitizer.bypassSecurityTrustUrl('data:image/svg+xml;charset=utf-8,' + encodeURIComponent(markup));
  });

  ngOnInit(): void {
    this.loadFactors();
  }

  startEnrollment(): void {
    this.loading.set(true);
    this.authService.startMfaEnrollment().subscribe({
      next: (response) => {
        if (!response.factor_id || !response.qr_code || !response.secret) {
          this.toastr.error('The authenticator setup response was incomplete.', 'MFA Setup');
          this.loading.set(false);
          return;
        }
        this.enrollment.set({
          factor_id: response.factor_id,
          qr_code: response.qr_code,
          secret: response.secret
        });
        this.loading.set(false);
      },
      error: (error) => {
        this.toastr.error(error.error?.detail || 'Could not start authenticator setup.', 'MFA Setup');
        this.loading.set(false);
      }
    });
  }

  verifyEnrollment(): void {
    const setup = this.enrollment();
    const code = this.verificationCode();
    if (!setup || !/^\d{6}$/.test(code)) {
      this.toastr.error('Enter the six-digit code from your authenticator app.', 'MFA Setup');
      return;
    }

    this.loading.set(true);
    this.authService.verifyMfaEnrollment(setup.factor_id, code).subscribe({
      next: () => {
        this.enrollment.set(null);
        this.verificationCode.set('');
        this.toastr.success('Authenticator enabled.', 'MFA Setup');
        this.loadFactors();
      },
      error: (error) => {
        this.toastr.error(error.error?.detail || 'The authenticator code could not be verified.', 'MFA Setup');
        this.verificationCode.set('');
        this.loading.set(false);
      }
    });
  }

  removeFactor(factor: MfaFactor): void {
    if (!window.confirm(`Remove ${factor.friendly_name} from your account?`)) return;

    this.loading.set(true);
    this.authService.removeMfaFactor(factor.id).subscribe({
      next: () => {
        this.toastr.success('Authenticator removed.', 'MFA Setup');
        this.loadFactors();
      },
      error: (error) => {
        this.toastr.error(error.error?.detail || 'Could not remove the authenticator.', 'MFA Setup');
        this.loading.set(false);
      }
    });
  }

  private loadFactors(): void {
    this.loading.set(true);
    this.authService.getMfaFactors().subscribe({
      next: (response) => {
        this.factors.set(response.factors ?? []);
        this.loading.set(false);
      },
      error: (error) => {
        this.toastr.error(error.error?.detail || 'Could not load authenticator settings.', 'MFA Setup');
        this.loading.set(false);
      }
    });
  }
}