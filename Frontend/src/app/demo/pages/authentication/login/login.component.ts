import { Component, inject, signal } from '@angular/core';
import { RouterModule, Router } from '@angular/router';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ToastrService } from 'ngx-toastr';
import { AuthService, LoginMfaFactor } from 'src/app/demo/Services/auth.service';

@Component({
  selector: 'app-login',
  standalone: true,
  imports: [CommonModule, RouterModule, FormsModule],
  templateUrl: './login.component.html',
  styleUrls: ['./login.component.scss']
})
export class LoginComponent {
  private authService = inject(AuthService);
  private toastr = inject(ToastrService);
  private router = inject(Router);

  loading = signal(false);
  error = signal('');
  isSignUpMode = signal(false);
  isForgotPasswordMode = signal(false);
  showPassword = signal(false);
  mfaRequired = signal(false);
  mfaFactors = signal<LoginMfaFactor[]>([]);
  selectedMfaFactorId = signal('');
  mfaCode = signal('');

  fullName = signal('');
  email = signal('');
  password = signal('');

  toggleMode() {
    this.isSignUpMode.set(!this.isSignUpMode());
    this.isForgotPasswordMode.set(false);
    this.error.set('');
    this.fullName.set('');
    this.showPassword.set(false);
  }

  toggleForgotPassword() {
    this.isForgotPasswordMode.set(!this.isForgotPasswordMode());
    this.isSignUpMode.set(false);
    this.error.set('');
    this.showPassword.set(false);
  }

  togglePasswordVisibility() {
    this.showPassword.set(!this.showPassword());
  }

  onSubmit(event: Event) {
    event.preventDefault();
    this.error.set('');

    if (this.mfaRequired()) {
      this.submitMfaCode();
      return;
    }

    if (this.isForgotPasswordMode()) {
      if (!this.email()) {
        this.error.set('Please enter your email address.');
        return;
      }

      this.loading.set(true);
      this.authService.forgotPassword(this.email()).subscribe({
        next: (res) => {
          this.toastr.success(res.message, 'Email Sent');
          this.toggleForgotPassword();
          this.loading.set(false);
        },
        error: () => {
          this.toastr.success('If that email exists, a reset link has been sent.', 'Email Sent');
          this.toggleForgotPassword();
          this.loading.set(false);
        }
      });
      return;
    }

    if (this.isSignUpMode()) {
      const signUpData = {
        email: this.email(),
        password: this.password(),
        full_name: this.fullName()
      };

      this.loading.set(true);
      this.authService.signup(signUpData).subscribe({
        next: () => {
          this.toastr.success('Account created successfully! Please log in.', 'Success');
          this.loading.set(false);
          this.toggleMode();
        },
        error: (err) => {
          this.error.set(err.error?.detail || 'Sign up failed. Please try again.');
          this.loading.set(false);
        }
      });
      return;
    }

    const loginCredentials = { email: this.email(), password: this.password() };
    this.loading.set(true);

    this.authService.login(loginCredentials).subscribe({
      next: (res) => {
        if (res.mfa_required) {
          const factors = res.factors ?? [];
          if (!factors.length) {
            this.error.set('MFA is required but no authenticator is enrolled for this account.');
            this.loading.set(false);
            return;
          }
          this.mfaFactors.set(factors);
          this.selectedMfaFactorId.set(factors[0].id);
          this.mfaCode.set('');
          this.password.set('');
          this.mfaRequired.set(true);
          this.loading.set(false);
          return;
        }
        this.toastr.success('Welcome back!', 'Success');
        this.loading.set(false);
        this.router.navigate(['/connection']);
      },
      error: (err) => {
        this.error.set(err.error?.detail || 'Invalid credentials.');
        this.loading.set(false);
      }
    });
  }

  cancelMfa(): void {
    this.mfaRequired.set(false);
    this.mfaFactors.set([]);
    this.selectedMfaFactorId.set('');
    this.mfaCode.set('');
    this.error.set('');
  }

  private submitMfaCode(): void {
    if (!this.selectedMfaFactorId() || !/^\d{6}$/.test(this.mfaCode())) {
      this.error.set('Enter the six-digit code from your authenticator app.');
      return;
    }

    this.loading.set(true);
    this.authService.verifyLoginMfa(this.selectedMfaFactorId(), this.mfaCode()).subscribe({
      next: () => {
        this.toastr.success('Welcome back!', 'Success');
        this.loading.set(false);
        this.router.navigate(['/connection']);
      },
      error: (err) => {
        this.error.set(err.error?.detail || 'MFA verification failed. Please try again.');
        this.mfaCode.set('');
        this.loading.set(false);
      }
    });
  }
}