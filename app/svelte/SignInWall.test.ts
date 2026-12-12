import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { ComponentProps } from 'svelte';
import { render, fireEvent } from '@testing-library/svelte';

// auth.js is the only thing faked: it is the server, and there is none here.
// The mirror store, the form, the mode switch and the id generation are all real.
const signIn = vi.fn();
const register = vi.fn();
const requestOtp = vi.fn();
const verifyOtp = vi.fn();
const verifyTotpChallenge = vi.fn();
const auth = {
  enabled: true, loaded: true, user: null, csrf: null, needsBootstrap: false,
  policy: {
    allowRegistration: true, requireApproval: false, passwordMinLength: 12,
    loginMode: 'password' as 'password' | 'email_otp' | 'both',
    totp: 'optional' as 'off' | 'optional' | 'admins' | 'required',
    groups: [],
  },
};
vi.mock('/js/auth.js', () => ({
  auth,
  onAuthChange: () => {},
  signIn: (...a: unknown[]) => signIn(...a),
  register: (...a: unknown[]) => register(...a),
  requestOtp: (...a: unknown[]) => requestOtp(...a),
  verifyOtp: (...a: unknown[]) => verifyOtp(...a),
  verifyTotpChallenge: (...a: unknown[]) => verifyTotpChallenge(...a),
}));

const { default: SignInWall } = await import('./SignInWall.svelte');
const { startAuthSync } = await import('./stores/auth.svelte.js');

// islands/auth.ts calls startAuthSync() before mounting the wall, and the wall
// reads the policy through that mirror rather than through auth.js directly - so
// a test that mounts it without syncing first is testing the store's defaults.
// Every render goes through here, after whatever the test has done to `auth`.
function mountWall(props: ComponentProps<typeof SignInWall>) {
  startAuthSync();
  return render(SignInWall, { props });
}

beforeEach(() => {
  signIn.mockReset();
  register.mockReset();
  requestOtp.mockReset();
  verifyOtp.mockReset();
  verifyTotpChallenge.mockReset();
  auth.needsBootstrap = false;
  auth.policy.allowRegistration = true;
  auth.policy.requireApproval = false;
  auth.policy.loginMode = 'password';
  auth.policy.totp = 'optional';
});

const wallOf = (container: HTMLElement): Element => container.querySelector('.auth-wall')!;

describe('SignInWall', () => {
  it('reproduces the wall DOM contract, including the dialog semantics', () => {
    const { container } = mountWall({ onSignedIn: () => {} });
    const wall = wallOf(container);
    expect(wall.getAttribute('role')).toBe('dialog');
    expect(wall.getAttribute('aria-modal')).toBe('true');
    expect(wall.getAttribute('aria-label')).toBe('Sign in');
    expect(container.querySelector('.auth-card .auth-form')).toBeTruthy();
  });

  // THE POINT OF THE COMPONENT. Modal.svelte closes on Escape and on a scrim
  // click; this screen must do neither, because boot() is suspended behind it and
  // a dismissed wall means an empty shell firing library requests the server will
  // refuse one at a time.
  it('cannot be dismissed by Escape', async () => {
    const onSignedIn = vi.fn();
    const { container } = mountWall({ onSignedIn });
    await fireEvent.keyDown(document, { key: 'Escape' });
    await fireEvent.keyDown(wallOf(container), { key: 'Escape' });
    expect(onSignedIn).not.toHaveBeenCalled();
    expect(wallOf(container)).toBeTruthy();
  });

  it('cannot be dismissed by clicking its backdrop', async () => {
    const onSignedIn = vi.fn();
    const { container } = mountWall({ onSignedIn });
    await fireEvent.click(wallOf(container));
    expect(onSignedIn).not.toHaveBeenCalled();
    expect(wallOf(container)).toBeTruthy();
  });

  it('generates UNIQUE input ids, so two of these screens do not collide', () => {
    const a = mountWall({ onSignedIn: () => {} });
    const b = mountWall({ onSignedIn: () => {} });
    const ids = (root: HTMLElement) =>
      [...root.querySelectorAll('input')].map(i => i.id);
    const first = ids(a.container);
    const second = ids(b.container);
    expect(first).toHaveLength(3);
    expect(new Set([...first, ...second]).size).toBe(6);
    // And every label still points at its own box - the thing duplicate ids broke.
    for (const label of a.container.querySelectorAll('label')) {
      expect(first).toContain(label.getAttribute('for'));
    }
  });

  it('signs in, and reports success only once there is a session', async () => {
    signIn.mockResolvedValue({ ok: true });
    const onSignedIn = vi.fn();
    const { container } = mountWall({ onSignedIn });
    const [user, pass] = container.querySelectorAll('input');
    await fireEvent.input(user, { target: { value: '  ada  ' } });
    await fireEvent.input(pass, { target: { value: 'hunter2hunter2' } });
    await fireEvent.submit(container.querySelector('form')!);
    expect(signIn).toHaveBeenCalledWith('ada', 'hunter2hunter2');
    expect(onSignedIn).toHaveBeenCalledTimes(1);
  });

  it('stays up on a 202, because an unapproved account has no session', async () => {
    auth.policy.requireApproval = true;
    register.mockResolvedValue({ ok: true, pendingApproval: true, message: 'Waiting for approval.' });
    const onSignedIn = vi.fn();
    const { container } = mountWall({ onSignedIn });
    await fireEvent.click(container.querySelector('.auth-link')!);   // switch to register
    await fireEvent.submit(container.querySelector('form')!);
    expect(onSignedIn).not.toHaveBeenCalled();
    expect(container.querySelector('.auth-status')!.textContent).toBe('Waiting for approval.');
    expect(container.querySelector('.auth-status')!.classList.contains('is-ok')).toBe(true);
  });

  it("renders the server's refusal as TEXT - it quotes back what was typed", async () => {
    signIn.mockResolvedValue({ ok: false, error: '<img src=x onerror=alert(1)> is not a user' });
    const { container } = mountWall({ onSignedIn: () => {} });
    await fireEvent.submit(container.querySelector('form')!);
    expect(container.querySelector('img')).toBeNull();
    const status = container.querySelector('.auth-status')!;
    expect(status.textContent).toBe('<img src=x onerror=alert(1)> is not a user');
    expect(status.classList.contains('is-error')).toBe(true);
  });

  it('opens on the register form during bootstrap, and offers no way back', () => {
    auth.needsBootstrap = true;
    const { container } = mountWall({ onSignedIn: () => {} });
    expect(container.querySelector('button[type="submit"]')!.textContent).toBe('Create account');
    // The first account is not a choice, so "I already have an account" is hidden.
    expect(container.querySelector<HTMLElement>('.auth-switch')!.hidden).toBe(true);
    expect(container.querySelector('.auth-hint')!.textContent)
      .toContain('Create the first administrator offline with bootstrap_admin.py.');
  });

  it('hides the display-name field until it is registering, and quotes the real minimum length', async () => {
    const { container } = mountWall({ onSignedIn: () => {} });
    const nameField = container.querySelectorAll<HTMLElement>('.modal-field')[2];
    expect(nameField.hidden).toBe(true);
    await fireEvent.click(container.querySelector('.auth-link')!);
    expect(nameField.hidden).toBe(false);
    expect(container.querySelector('.auth-hint')!.textContent).toBe('Passwords must be at least 12 characters.');
  });

  it('supports passwordless Email OTP login and mandatory TOTP SVG QR enrollment', async () => {
    auth.policy.loginMode = 'email_otp';
    auth.policy.allowRegistration = false;
    requestOtp.mockResolvedValue({ ok: true, message: 'Code sent.' });
    verifyOtp.mockResolvedValue({
      ok: true,
      totpEnrollRequired: true,
      challengeToken: 'ch_123',
      secret: 'JBSWY3DPEHPK3PXP',
      qr: { version: 1, size: 21, quiet: 4, dark: [[0, 0], [1, 1], [2, 2]] },
    });
    verifyTotpChallenge.mockResolvedValue({
      ok: true,
      recoveryCodes: ['ABCDE-FGHIJ', 'KLMNP-QRSTU'],
    });
    const onSignedIn = vi.fn();
    const { container } = mountWall({ onSignedIn });

    // Step 1: submit email address
    const emailInput = container.querySelector<HTMLInputElement>('input[type="email"]')!;
    expect(emailInput).toBeTruthy();
    await fireEvent.input(emailInput, { target: { value: 'admin@example.com' } });
    await fireEvent.submit(container.querySelector('form')!);
    expect(requestOtp).toHaveBeenCalledWith('admin@example.com');

    // Step 2: submit 8-digit OTP code -> transitions to TOTP enrollment with SVG QR
    const otpInput = container.querySelector<HTMLInputElement>('input')!;
    await fireEvent.input(otpInput, { target: { value: '1234-5678' } });
    await fireEvent.submit(container.querySelector('form')!);
    expect(verifyOtp).toHaveBeenCalledWith('admin@example.com', '1234-5678');

    // Pure SVG QR renders dark modules without innerHTML/{@html}
    const qrSvg = container.querySelector('.auth-qr-box svg')!;
    expect(qrSvg).toBeTruthy();
    expect(qrSvg.querySelectorAll('rect').length).toBeGreaterThanOrEqual(4);

    // Step 3: confirm 6-digit TOTP -> shows one-time recovery codes
    const totpInput = container.querySelector<HTMLInputElement>('input')!;
    await fireEvent.input(totpInput, { target: { value: '654321' } });
    await fireEvent.submit(container.querySelector('form')!);
    expect(verifyTotpChallenge).toHaveBeenCalledWith('ch_123', '654321');
    expect(container.textContent).toContain('ABCDE-FGHIJ');
    expect(onSignedIn).not.toHaveBeenCalled();

    // Step 4: clicking Continue finishes sign-in
    const continueBtn = container.querySelector<HTMLButtonElement>('button.btn-primary')!;
    await fireEvent.click(continueBtn);
    expect(onSignedIn).toHaveBeenCalledTimes(1);
  });

  it('collects an email address without password when registering in email_otp mode', async () => {
    auth.policy.loginMode = 'email_otp';
    auth.policy.allowRegistration = true;
    register.mockResolvedValue({ ok: true, pendingApproval: true, message: 'Awaiting approval.' });
    const { container } = mountWall({ onSignedIn: vi.fn() });

    const switchBtn = [...container.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => /create an account/i.test(b.textContent || ''))!;
    await fireEvent.click(switchBtn);

    const userInput = container.querySelector<HTMLInputElement>('input[autocomplete="username"]')!;
    const emailInput = container.querySelector<HTMLInputElement>('input[type="email"]')!;
    const passInput = container.querySelector<HTMLInputElement>('input[type="password"]');
    expect(userInput).toBeTruthy();
    expect(emailInput).toBeTruthy();
    expect(passInput).toBeNull();

    await fireEvent.input(userInput, { target: { value: 'alice' } });
    await fireEvent.input(emailInput, { target: { value: 'alice@example.com' } });
    await fireEvent.submit(container.querySelector('form')!);
    expect(register).toHaveBeenCalledWith('alice', '', '', 'alice@example.com');
  });
});
