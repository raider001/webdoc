<!--
  The full-screen sign-in / registration screen.

  Supports password login, passwordless Email OTP login, and built-in TOTP 2FA
  (both verification and mandatory first-time enrollment with local SVG QR).

  NOT A MODAL, and not built on Modal.svelte. `.auth-wall` has no Escape handler
  and no click-to-dismiss on purpose. All server messages and user inputs are
  rendered strictly as text through {expr} — never {@html}.
-->
<script lang="ts">
  import { state as appState } from '/js/app-shell.js';
  import * as authApi from '/js/auth.js';
  import type { QrMatrix } from '/js/auth.js';
  import { authView } from './stores/auth.svelte.js';

  type Props = {
    onSignedIn: () => void;
  };

  let { onSignedIn }: Props = $props();
  const uid = $props.id();

  type SignInMode = 'sign-in' | 'register';
  type SignInMethod = 'auto' | 'password' | 'email_otp';
  type SignInStep = 'credentials' | 'otp-code' | 'totp-verify' | 'totp-enroll' | 'recovery-codes';

  let mode = $state<SignInMode>(authView.needsBootstrap ? 'register' : 'sign-in');
  let method = $state<SignInMethod>('auto');
  let step = $state<SignInStep>('credentials');

  let username = $state('');
  let password = $state('');
  let display = $state('');
  let email = $state('');
  let otpCode = $state('');
  let totpCode = $state('');

  let challengeToken = $state('');
  let enrollSecret = $state('');
  let enrollQr: QrMatrix | null = $state(null);
  let recoveryCodes: string[] = $state([]);

  let busy = $state(false);
  let message = $state('');
  let messageKind: '' | 'is-error' | 'is-ok' = $state('');

  let userBox: HTMLInputElement | undefined = $state();
  let passBox: HTMLInputElement | undefined = $state();
  let emailBox: HTMLInputElement | undefined = $state();
  let codeBox: HTMLInputElement | undefined = $state();

  const registering = $derived(mode === 'register');
  const registerEmailOnly = $derived(registering && authView.loginMode === 'email_otp');
  const showRegisterEmail = $derived(registering && authView.loginMode !== 'password');
  const useEmailOtp = $derived(
    !registering && (
      authView.loginMode === 'email_otp'
      || (authView.loginMode === 'both' && method === 'email_otp')
    )
  );
  const canSwitchMethod = $derived(!registering && authView.loginMode === 'both' && step === 'credentials');
  const switchHidden = $derived(!authView.allowRegistration || authView.needsBootstrap || step !== 'credentials');

  const hint = $derived(
    authView.needsBootstrap
      ? 'Create the first administrator offline with bootstrap_admin.py.'
      : step === 'otp-code'
        ? 'Check your email for the 8-digit sign-in code (valid for 10 minutes).'
        : step === 'totp-verify'
          ? 'Open your authenticator app or enter one of your single-use recovery codes.'
          : step === 'totp-enroll'
            ? 'Scan this QR code with Aegis, Bitwarden, Apple Passwords, or Google Authenticator.'
            : !registering
              ? (useEmailOtp ? 'Enter your invited email address to receive a one-time sign-in code.' : '')
              : authView.requireApproval
                ? 'New accounts must be approved by an administrator before they can sign in.'
                : registerEmailOnly
                  ? 'Enter a username and email address to create a passwordless account.'
                  : 'Passwords must be at least ' + authView.passwordMinLength + ' characters.');

  $effect(() => {
    const t = window.setTimeout(() => {
      if (step === 'credentials') {
        if (useEmailOtp && emailBox) emailBox.focus();
        else if (userBox) userBox.focus();
      } else if (codeBox) {
        codeBox.focus();
      }
    }, 30);
    return () => window.clearTimeout(t);
  });

  function toggleMode(): void {
    mode = registering ? 'sign-in' : 'register';
    step = 'credentials';
    message = '';
    messageKind = '';
  }

  function toggleMethod(): void {
    method = useEmailOtp ? 'password' : 'email_otp';
    step = 'credentials';
    message = '';
    messageKind = '';
  }

  function resetToCredentials(): void {
    step = 'credentials';
    otpCode = '';
    totpCode = '';
    challengeToken = '';
    enrollSecret = '';
    enrollQr = null;
    message = '';
    messageKind = '';
  }

  function handleFactor1Reply(result: authApi.AuthReply): void {
    if (result.totpRequired && result.challengeToken) {
      challengeToken = result.challengeToken;
      step = 'totp-verify';
      totpCode = '';
      messageKind = 'is-ok';
      message = result.message || 'Enter your 6-digit authenticator code.';
      return;
    }
    if (result.totpEnrollRequired && result.challengeToken) {
      challengeToken = result.challengeToken;
      enrollSecret = result.secret || '';
      enrollQr = result.qr || null;
      step = 'totp-enroll';
      totpCode = '';
      messageKind = 'is-ok';
      message = result.message || 'Set up two-factor authentication to continue.';
      return;
    }
    onSignedIn();
  }

  async function onSubmit(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    if (busy) return;
    busy = true;
    messageKind = '';

    if (step === 'totp-verify' || step === 'totp-enroll') {
      message = 'Verifying…';
      const result = await authApi.verifyTotpChallenge(challengeToken, totpCode.trim());
      busy = false;
      if (!result.ok) {
        messageKind = 'is-error';
        message = result.error || 'That code did not work.';
        totpCode = '';
        if (codeBox) codeBox.focus();
        return;
      }
      if (result.recoveryCodes && result.recoveryCodes.length) {
        recoveryCodes = result.recoveryCodes;
        step = 'recovery-codes';
        messageKind = 'is-ok';
        message = 'Two-factor authentication is now enabled. Save these single-use recovery codes before continuing.';
        return;
      }
      onSignedIn();
      return;
    }

    if (step === 'otp-code') {
      message = 'Verifying sign-in code…';
      const result = await authApi.verifyOtp(email.trim(), otpCode.trim());
      busy = false;
      if (!result.ok) {
        messageKind = 'is-error';
        message = result.error || 'Invalid or expired code.';
        otpCode = '';
        if (codeBox) codeBox.focus();
        return;
      }
      handleFactor1Reply(result);
      return;
    }

    if (useEmailOtp) {
      message = 'Sending sign-in code…';
      const result = await authApi.requestOtp(email.trim());
      busy = false;
      if (!result.ok) {
        messageKind = 'is-error';
        message = result.error || 'Could not send a sign-in code.';
        return;
      }
      step = 'otp-code';
      otpCode = '';
      messageKind = 'is-ok';
      message = result.message || 'If an account exists for that email, a sign-in code has been sent.';
      return;
    }

    message = registering ? 'Creating your account…' : 'Signing in…';
    const result = registering
      ? (showRegisterEmail
          ? await authApi.register(username.trim(), registerEmailOnly ? '' : password, display.trim(), email.trim())
          : await authApi.register(username.trim(), password, display.trim()))
      : await authApi.signIn(username.trim(), password);
    busy = false;

    if (!result.ok) {
      messageKind = 'is-error';
      message = result.error || 'That did not work.';
      password = '';
      if (passBox) passBox.focus();
      return;
    }
    if (result.pendingApproval) {
      messageKind = 'is-ok';
      message = result.message || 'Your account is waiting for approval.';
      mode = 'sign-in';
      password = '';
      return;
    }
    handleFactor1Reply(result);
  }
</script>

<div class="auth-wall" role="dialog" aria-modal="true" aria-label="Sign in">
  <div class="auth-card">
    <div class="auth-brand">{(appState.site && appState.site.siteTitle) || 'Documentation'}</div>
    <h1 class="auth-title">Sign in to continue</h1>
    <p class="auth-sub">This library is private. Sign in to read and edit documents.</p>

    {#if step === 'recovery-codes'}
      <div class="auth-form">
        <p class="auth-status is-ok">{message}</p>
        <div class="auth-recovery-grid">
          {#each recoveryCodes as code (code)}
            <code class="auth-recovery-code">{code}</code>
          {/each}
        </div>
        <div class="auth-actions">
          <button class="btn btn-primary" type="button" onclick={onSignedIn}>I have saved my recovery codes</button>
        </div>
      </div>
    {:else}
      <form class="auth-form" onsubmit={onSubmit}>
        {#if step === 'totp-enroll'}
          {#if enrollQr}
            <div class="auth-qr-box">
              <svg
                class="auth-qr-svg"
                viewBox="{-enrollQr.quiet} {-enrollQr.quiet} {enrollQr.size + enrollQr.quiet * 2} {enrollQr.size + enrollQr.quiet * 2}"
                shape-rendering="crispEdges"
                role="img"
                aria-label="Authenticator QR code"
              >
                <rect x={-enrollQr.quiet} y={-enrollQr.quiet} width={enrollQr.size + enrollQr.quiet * 2} height={enrollQr.size + enrollQr.quiet * 2} fill="#ffffff" />
                {#each enrollQr.dark as pt, idx (idx)}
                  <rect x={pt[0]} y={pt[1]} width="1" height="1" fill="#000000" />
                {/each}
              </svg>
            </div>
          {/if}
          <p class="auth-secret-line">Manual key: <code>{enrollSecret}</code></p>
          <div class="modal-field">
            <label for="{uid}-totp">6-digit authenticator code</label>
            <input type="text" id="{uid}-totp" inputmode="numeric" autocomplete="one-time-code" required bind:value={totpCode} bind:this={codeBox} />
          </div>
        {:else if step === 'totp-verify'}
          <div class="modal-field">
            <label for="{uid}-totp">Authenticator or recovery code</label>
            <input type="text" id="{uid}-totp" autocomplete="one-time-code" required bind:value={totpCode} bind:this={codeBox} />
          </div>
        {:else if step === 'otp-code'}
          <div class="modal-field">
            <label for="{uid}-otp">One-time email code for {email}</label>
            <input type="text" id="{uid}-otp" inputmode="numeric" autocomplete="one-time-code" placeholder="1234-5678" required bind:value={otpCode} bind:this={codeBox} />
          </div>
        {:else if useEmailOtp}
          <div class="modal-field">
            <label for="{uid}-email">Email address</label>
            <input type="email" id="{uid}-email" autocomplete="email" required bind:value={email} bind:this={emailBox} />
          </div>
        {:else}
          <div class="modal-field">
            <label for="{uid}-user">Username</label>
            <input type="text" id="{uid}-user" autocomplete="username" required bind:value={username} bind:this={userBox} />
          </div>
          {#if showRegisterEmail}
            <div class="modal-field">
              <label for="{uid}-reg-email">Email address{registerEmailOnly ? '' : ' (optional)'}</label>
              <input type="email" id="{uid}-reg-email" autocomplete="email" required={registerEmailOnly} bind:value={email} />
            </div>
          {/if}
          {#if !registerEmailOnly}
            <div class="modal-field">
              <label for="{uid}-pass">Password</label>
              <input
                type="password"
                id="{uid}-pass"
                autocomplete={registering ? 'new-password' : 'current-password'}
                required
                bind:value={password}
                bind:this={passBox}
              />
            </div>
          {/if}
          <div class="modal-field" hidden={!registering}>
            <label for="{uid}-name">Display name (optional)</label>
            <input type="text" id="{uid}-name" autocomplete="name" bind:value={display} />
          </div>
        {/if}

        <p class="auth-status" class:is-error={messageKind === 'is-error'} class:is-ok={messageKind === 'is-ok'}>{message}</p>
        <div class="auth-actions">
          <button class="btn btn-primary" type="submit" disabled={busy}>
            {#if step === 'totp-verify' || step === 'totp-enroll' || step === 'otp-code'}Verify{:else if useEmailOtp}Send sign-in code{:else if registering}Create account{:else}Sign in{/if}
          </button>
          {#if step !== 'credentials'}
            <button class="btn" type="button" onclick={resetToCredentials}>Back</button>
          {/if}
        </div>
        {#if canSwitchMethod}
          <p class="auth-switch">
            <button class="auth-link" type="button" onclick={toggleMethod}
              >{useEmailOtp ? 'Sign in with password instead' : 'Sign in with email code instead'}</button>
          </p>
        {/if}
        <p class="auth-switch" hidden={switchHidden}>
          <button class="auth-link" type="button" onclick={toggleMode}
            >{registering ? 'I already have an account' : 'Create an account'}</button>
        </p>
        <p class="auth-hint">{hint}</p>
      </form>
    {/if}
  </div>
</div>
