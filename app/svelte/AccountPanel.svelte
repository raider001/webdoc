<!--
  The "Your account" dialog: identity, access groups, TOTP 2FA setup/disable,
  scoped API / MCP token management, and password change (when password mode
  is on). Kept completely separate from the Admin Console.
-->
<script lang="ts">
  import {
    changePassword, setupTotp, confirmTotp, disableTotp,
    listTokens, createToken, updateToken, revokeToken, formatDomainScope,
  } from '/js/auth.js';
  import type { QrMatrix, ApiTokenRecord, TokenProjectOption } from '/js/auth.js';
  import { uniqueStrings } from '/js/lists.js';
  import { authView } from './stores/auth.svelte.js';
  import Modal from './Modal.svelte';
  import GroupChip from './GroupChip.svelte';

  type Props = {
    onClose: () => void;
    onSignOut: () => void;
  };

  let { onClose, onSignOut }: Props = $props();
  const uid = $props.id();

  const user = $derived(authView.user);
  const displayName = $derived(user ? user.displayName : '');
  const username = $derived(user ? user.username : '');
  const userEmail = $derived((user && user.email) || '');
  const isAdmin = $derived(!!(user && user.admin));
  const isDomainAdmin = $derived(!!(user && user.domainAdmin));
  const adminDomains = $derived((user && user.adminDomains) || []);
  const groups = $derived((user && user.groups) || []);
  const totpEnabled = $derived(!!(user && user.totpEnabled));
  const showPasswordForm = $derived(authView.loginMode !== 'email_otp');
  const showTotpSection = $derived(authView.totp !== 'off');

  // Password change state
  let current = $state('');
  let next = $state('');
  let busy = $state(false);
  let message = $state('');
  let messageKind: '' | 'is-error' | 'is-ok' = $state('');

  // TOTP 2FA state
  let totpSetupSecret = $state('');
  let totpQr: QrMatrix | null = $state(null);
  let totpCode = $state('');
  let totpDisableCode = $state('');
  let totpRecoveryCodes: string[] = $state([]);
  let totpMsg = $state('');
  let totpMsgKind: '' | 'is-error' | 'is-ok' = $state('');
  let totpBusy = $state(false);

  // Scoped MCP / API Tokens state
  let tokens: ApiTokenRecord[] | null = $state(null);
  let allScopes: string[] = $state(['docs:read', 'docs:write', 'images:write', 'assets:write', 'assets:delete', 'docs:delete']);
  let availableProjects: TokenProjectOption[] = $state([]);
  let maxDays = $state(90);
  let newTokenName = $state('');
  let newTokenDays = $state(30);
  let selectedProjects: string[] = $state([]);
  let newTokenPrefixes = $state('');
  let selectedScopes: string[] = $state(['docs:read']);
  let mintedToken = $state('');
  let tokenMsg = $state('');
  let tokenMsgKind: '' | 'is-error' | 'is-ok' = $state('');
  let tokenBusy = $state(false);
  let editingTokenId: string | null = $state(null);
  let editTokenName = $state('');
  let editTokenProjects: string[] = $state([]);
  let editTokenScopes: string[] = $state([]);
  let editTokenPrefixes = $state('');
  let editTokenBusy = $state(false);

  async function refreshTokens(): Promise<void> {
    const res = await listTokens();
    if (!res) { tokens = []; return; }
    tokens = res.tokens;
    allScopes = res.allScopes;
    availableProjects = res.projects || [];
    maxDays = res.maxDays || 90;
  }

  function projectTitle(slug: string): string {
    const found = availableProjects.find(p => p.name === slug);
    return found ? found.title : slug;
  }

  refreshTokens();

  async function onChange(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    busy = true;
    messageKind = '';
    message = 'Changing…';
    const r = await changePassword(current, next);
    busy = false;
    messageKind = r.ok ? 'is-ok' : 'is-error';
    message = r.ok ? 'Password changed.' : (r.error || 'That did not work.');
    if (r.ok) { current = ''; next = ''; }
  }

  async function onStartTotp(): Promise<void> {
    totpBusy = true;
    totpMsg = '';
    totpRecoveryCodes = [];
    const r = await setupTotp();
    totpBusy = false;
    if (!r.ok) {
      totpMsgKind = 'is-error';
      totpMsg = r.error || 'Could not start 2FA setup.';
      return;
    }
    totpSetupSecret = r.secret || '';
    totpQr = r.qr || null;
    totpCode = '';
  }

  async function onConfirmTotp(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    totpBusy = true;
    totpMsg = '';
    const r = await confirmTotp(totpSetupSecret, totpCode.trim());
    totpBusy = false;
    if (!r.ok) {
      totpMsgKind = 'is-error';
      totpMsg = r.error || 'Code did not match.';
      return;
    }
    totpSetupSecret = '';
    totpQr = null;
    totpCode = '';
    totpRecoveryCodes = r.recoveryCodes || [];
    totpMsgKind = 'is-ok';
    totpMsg = 'Two-factor authentication enabled. Save your single-use recovery codes below.';
  }

  async function onDisableTotp(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    totpBusy = true;
    totpMsg = '';
    const r = await disableTotp(totpDisableCode.trim());
    totpBusy = false;
    totpMsgKind = r.ok ? 'is-ok' : 'is-error';
    totpMsg = r.ok ? 'Two-factor authentication disabled.' : (r.error || 'Could not disable 2FA.');
    if (r.ok) totpDisableCode = '';
  }

  function toggleScope(scope: string, checked: boolean): void {
    selectedScopes = checked
      ? uniqueStrings([...selectedScopes, scope])
      : selectedScopes.filter(s => s !== scope);
  }

  function toggleProject(projectName: string, checked: boolean): void {
    selectedProjects = checked
      ? uniqueStrings([...selectedProjects, projectName])
      : selectedProjects.filter(p => p !== projectName);
  }

  async function onCreateToken(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    tokenBusy = true;
    tokenMsg = '';
    mintedToken = '';
    const prefixes = newTokenPrefixes.split(',').map(s => s.trim()).filter(Boolean);
    const r = await createToken({
      name: newTokenName.trim(),
      scopes: selectedScopes,
      expiresDays: Number(newTokenDays) || 30,
      ...(selectedProjects.length ? { projects: selectedProjects } : {}),
      ...(prefixes.length ? { pathPrefixes: prefixes } : {}),
    });
    tokenBusy = false;
    if (!r.ok) {
      tokenMsgKind = 'is-error';
      tokenMsg = r.error || 'Could not create token.';
      return;
    }
    mintedToken = r.token || '';
    newTokenName = '';
    selectedProjects = [];
    newTokenPrefixes = '';
    tokenMsgKind = 'is-ok';
    tokenMsg = 'Token created. Copy it now — it will not be shown again.';
    refreshTokens();
  }

  async function onRevokeToken(id: string): Promise<void> {
    if (!window.confirm('Revoke API token ' + id + '? Any MCP client using it will immediately lose access.')) return;
    if (editingTokenId === id) editingTokenId = null;
    const r = await revokeToken(id);
    tokenMsgKind = r.ok ? 'is-ok' : 'is-error';
    tokenMsg = r.ok ? 'Token revoked.' : (r.error || 'Could not revoke token.');
    refreshTokens();
  }

  function startEditToken(tok: ApiTokenRecord): void {
    editingTokenId = tok.id;
    editTokenName = tok.name;
    editTokenProjects = [...(tok.projects || [])];
    editTokenScopes = [...(tok.scopes || [])];
    editTokenPrefixes = (tok.pathPrefixes || []).join(', ');
    tokenMsg = '';
  }

  function cancelEditToken(): void {
    editingTokenId = null;
  }

  function toggleEditProject(projectName: string, checked: boolean): void {
    editTokenProjects = checked
      ? uniqueStrings([...editTokenProjects, projectName])
      : editTokenProjects.filter(p => p !== projectName);
  }

  function toggleEditScope(scope: string, checked: boolean): void {
    editTokenScopes = checked
      ? uniqueStrings([...editTokenScopes, scope])
      : editTokenScopes.filter(s => s !== scope);
  }

  function staleProjectsForEdit(): string[] {
    const known = new Set(availableProjects.map(p => p.name));
    return editTokenProjects.filter(slug => !known.has(slug));
  }

  async function onSaveTokenEdit(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    if (!editingTokenId) return;
    editTokenBusy = true;
    tokenMsg = '';
    const prefixes = editTokenPrefixes.split(',').map(s => s.trim()).filter(Boolean);
    const r = await updateToken(editingTokenId, {
      name: editTokenName.trim(),
      projects: editTokenProjects,
      scopes: editTokenScopes,
      pathPrefixes: prefixes,
    });
    editTokenBusy = false;
    if (!r.ok) {
      tokenMsgKind = 'is-error';
      tokenMsg = r.error || 'Could not update token.';
      return;
    }
    editingTokenId = null;
    tokenMsgKind = 'is-ok';
    tokenMsg = 'Token permissions updated — changes apply immediately.';
    refreshTokens();
  }
</script>

<Modal title="Your account" wide {onClose}>
  {#snippet body()}
    <div class="auth-panel-body">
      <div class="auth-who">
        <div class="auth-who-name">{displayName}</div>
        <div class="auth-who-id">@{username}{#if userEmail} · {userEmail}{/if}</div>
        {#if isAdmin}<span class="auth-badge">Administrator</span>{/if}
        {#if isDomainAdmin}<span class="auth-badge">Domain Admin</span>{/if}
        {#if totpEnabled}<span class="auth-badge">2FA Active</span>{/if}
      </div>
      {#if adminDomains.length}
        <p class="auth-label">Administered domains</p>
        <div class="group-chips">
          {#each adminDomains as scope (scope.type + ':' + scope.project + ':' + (scope.source || '') + ':' + (scope.path || ''))}
            <span class="admin-domain-chip">{formatDomainScope(scope)}</span>
          {/each}
        </div>
      {/if}
      <p class="auth-label">Your access groups</p>
      <div class="group-chips">
        {#each uniqueStrings(groups) as group (group)}<GroupChip name={group} />{:else}<span class="auth-muted">No groups</span>{/each}
      </div>

      {#if showTotpSection}
        <hr class="auth-rule" />
        <p class="auth-label">Two-Factor Authentication (Authenticator App — TOTP)</p>
        {#if !totpEnabled}
          {#if !totpSetupSecret}
            <p class="auth-hint">Protect your account with any free authenticator app (Aegis, Bitwarden, Apple Passwords, Google Authenticator).</p>
            <div class="auth-actions">
              <button class="btn" type="button" onclick={onStartTotp} disabled={totpBusy}>Set up 2FA</button>
            </div>
          {:else}
            {#if totpQr}
              <div class="auth-qr-box">
                <svg
                  class="auth-qr-svg"
                  viewBox="{-totpQr.quiet} {-totpQr.quiet} {totpQr.size + totpQr.quiet * 2} {totpQr.size + totpQr.quiet * 2}"
                  shape-rendering="crispEdges"
                  role="img"
                  aria-label="2FA QR code"
                >
                  <rect x={-totpQr.quiet} y={-totpQr.quiet} width={totpQr.size + totpQr.quiet * 2} height={totpQr.size + totpQr.quiet * 2} fill="#ffffff" />
                  {#each totpQr.dark as pt, idx (idx)}
                    <rect x={pt[0]} y={pt[1]} width="1" height="1" fill="#000000" />
                  {/each}
                </svg>
              </div>
            {/if}
            <p class="auth-secret-line">Manual key: <code>{totpSetupSecret}</code></p>
            <form class="auth-pw" onsubmit={onConfirmTotp}>
              <div class="modal-field">
                <label for="{uid}-totp-confirm">Enter 6-digit code to verify</label>
                <input type="text" id="{uid}-totp-confirm" inputmode="numeric" autocomplete="one-time-code" required bind:value={totpCode} />
              </div>
              <div class="auth-actions">
                <button class="btn btn-primary" type="submit" disabled={totpBusy}>Enable 2FA</button>
                <button class="btn" type="button" onclick={() => { totpSetupSecret = ''; totpQr = null; }}>Cancel</button>
              </div>
            </form>
          {/if}
        {:else}
          <p class="auth-hint">2FA is active on your account.</p>
          <form class="auth-pw" onsubmit={onDisableTotp}>
            <div class="modal-field">
              <label for="{uid}-totp-disable">Current 6-digit or recovery code</label>
              <input type="text" id="{uid}-totp-disable" autocomplete="one-time-code" bind:value={totpDisableCode} />
            </div>
            <div class="auth-actions">
              <button class="btn btn-danger btn-sm" type="submit" disabled={totpBusy}>Disable 2FA</button>
            </div>
          </form>
        {/if}
        {#if totpRecoveryCodes.length}
          <div class="auth-recovery-grid">
            {#each totpRecoveryCodes as code (code)}
              <code class="auth-recovery-code">{code}</code>
            {/each}
          </div>
        {/if}
        {#if totpMsg}
          <p class="auth-status" class:is-error={totpMsgKind === 'is-error'} class:is-ok={totpMsgKind === 'is-ok'}>{totpMsg}</p>
        {/if}
      {/if}

      <hr class="auth-rule" />
      <p class="auth-label">API / MCP Tokens</p>
      <p class="auth-hint">Scoped Bearer tokens for AI / MCP clients (`POST /mcp`). Tokens inherit your live permissions and expire automatically.</p>
      <form class="auth-pw" onsubmit={onCreateToken}>
        <div class="modal-field">
          <label for="{uid}-tok-name">Token label</label>
          <input type="text" id="{uid}-tok-name" placeholder="e.g. Claude Desktop" required bind:value={newTokenName} />
        </div>
        <div class="modal-field">
          <label for="{uid}-tok-days">Expires in (days, max {maxDays})</label>
          <input type="number" id="{uid}-tok-days" min="1" max={maxDays} bind:value={newTokenDays} />
        </div>
        {#if availableProjects.length}
          <div class="modal-field">
            <span class="auth-field-label">Allowed projects</span>
            <p class="auth-field-hint">Select one or more projects to isolate this token. Leave all unchecked to allow every project you can access.</p>
            <div class="auth-project-list">
              {#each availableProjects as proj (proj.name)}
                <label class="auth-project-item">
                  <input
                    type="checkbox"
                    checked={selectedProjects.includes(proj.name)}
                    onchange={ev => toggleProject(proj.name, ev.currentTarget.checked)}
                  />
                  <span>{proj.title}</span>
                  {#if proj.title !== proj.name}<code class="auth-project-slug">{proj.name}</code>{/if}
                </label>
              {/each}
            </div>
          </div>
        {/if}
        <div class="modal-field">
          <span class="auth-field-label">Scopes</span>
          <div class="auth-scope-list">
            {#each allScopes as scope (scope)}
              <label class="auth-scope-item">
                <input
                  type="checkbox"
                  checked={selectedScopes.includes(scope)}
                  onchange={ev => toggleScope(scope, ev.currentTarget.checked)}
                />
                <code>{scope}</code>
              </label>
            {/each}
          </div>
        </div>
        <details class="auth-advanced">
          <summary>Advanced: restrict to specific folder / path prefixes</summary>
          <div class="modal-field">
            <label for="{uid}-tok-pre">Optional path prefixes (comma-separated, e.g. Docs/engineering)</label>
            <input type="text" id="{uid}-tok-pre" placeholder="Leave blank for entire allowed project(s)" bind:value={newTokenPrefixes} />
          </div>
        </details>
        <div class="auth-actions">
          <button class="btn" type="submit" disabled={tokenBusy}>Create token</button>
        </div>
      </form>
      {#if mintedToken}
        <div class="auth-minted-box">
          <p class="auth-label">Copy your new Bearer token now:</p>
          <code class="auth-minted-token">{mintedToken}</code>
        </div>
      {/if}
      {#if tokenMsg}
        <p class="auth-status" class:is-error={tokenMsgKind === 'is-error'} class:is-ok={tokenMsgKind === 'is-ok'}>{tokenMsg}</p>
      {/if}
      {#if tokens && tokens.length}
        <div class="auth-token-list">
          {#each tokens as tok (tok.id)}
            <div class="auth-token-card" class:is-revoked={tok.revoked || tok.expired} class:is-editing={editingTokenId === tok.id}>
              <div class="auth-token-head">
                <div class="auth-token-meta">
                  <strong>{tok.name}</strong> <code>{tok.id}</code>
                  {#if isAdmin && tok.owner !== username}<span class="auth-muted">(@{tok.owner})</span>{/if}
                  <div class="auth-muted">
                    Projects: {tok.projects && tok.projects.length ? tok.projects.map(projectTitle).join(', ') : 'All accessible'} ·
                    Scopes: {tok.scopes.join(', ')} · Expires: {tok.expiresAt.slice(0, 10)}
                    {#if tok.pathPrefixes.length} · Prefixes: {tok.pathPrefixes.join(', ')}{/if}
                  </div>
                </div>
                {#if !tok.revoked && !tok.expired}
                  <div class="auth-token-actions">
                    <button
                      class="btn btn-sm"
                      type="button"
                      onclick={() => editingTokenId === tok.id ? cancelEditToken() : startEditToken(tok)}
                    >{editingTokenId === tok.id ? 'Close' : 'Edit'}</button>
                    <button class="btn btn-danger btn-sm" type="button" onclick={() => onRevokeToken(tok.id)}>Revoke</button>
                  </div>
                {:else}
                  <span class="auth-badge is-warn">{tok.revoked ? 'Revoked' : 'Expired'}</span>
                {/if}
              </div>
              {#if editingTokenId === tok.id && !tok.revoked && !tok.expired}
                <form class="auth-token-editor" onsubmit={onSaveTokenEdit}>
                  <div class="modal-field">
                    <label for="{uid}-edit-name-{tok.id}">Token label</label>
                    <input type="text" id="{uid}-edit-name-{tok.id}" required bind:value={editTokenName} />
                  </div>
                  {#if availableProjects.length || staleProjectsForEdit().length}
                    <div class="modal-field">
                      <span class="auth-field-label">Allowed projects</span>
                      <p class="auth-field-hint">Leave all unchecked to allow every project the owner can access.</p>
                      <div class="auth-project-list">
                        {#each availableProjects as proj (proj.name)}
                          <label class="auth-project-item">
                            <input
                              type="checkbox"
                              checked={editTokenProjects.includes(proj.name)}
                              onchange={ev => toggleEditProject(proj.name, ev.currentTarget.checked)}
                            />
                            <span>{proj.title}</span>
                            {#if proj.title !== proj.name}<code class="auth-project-slug">{proj.name}</code>{/if}
                          </label>
                        {/each}
                        {#each staleProjectsForEdit() as slug (slug)}
                          <label class="auth-project-item">
                            <input
                              type="checkbox"
                              checked={editTokenProjects.includes(slug)}
                              onchange={ev => toggleEditProject(slug, ev.currentTarget.checked)}
                            />
                            <code class="auth-project-slug">{slug}</code>
                          </label>
                        {/each}
                      </div>
                    </div>
                  {/if}
                  <div class="modal-field">
                    <span class="auth-field-label">Scopes</span>
                    <div class="auth-scope-list">
                      {#each allScopes as scope (scope)}
                        <label class="auth-scope-item">
                          <input
                            type="checkbox"
                            checked={editTokenScopes.includes(scope)}
                            onchange={ev => toggleEditScope(scope, ev.currentTarget.checked)}
                          />
                          <code>{scope}</code>
                        </label>
                      {/each}
                    </div>
                  </div>
                  <details class="auth-advanced" open={Boolean(editTokenPrefixes.trim())}>
                    <summary>Advanced: folder / path prefixes</summary>
                    <div class="modal-field">
                      <label for="{uid}-edit-pre-{tok.id}">Optional path prefixes (comma-separated, e.g. Docs/engineering)</label>
                      <input type="text" id="{uid}-edit-pre-{tok.id}" placeholder="Leave blank for entire allowed project(s)" bind:value={editTokenPrefixes} />
                    </div>
                  </details>
                  <div class="auth-actions">
                    <button class="btn btn-primary btn-sm" type="submit" disabled={editTokenBusy || !editTokenScopes.length}>Save changes</button>
                    <button class="btn btn-sm" type="button" onclick={cancelEditToken} disabled={editTokenBusy}>Cancel</button>
                  </div>
                </form>
              {/if}
            </div>
          {/each}
        </div>
      {/if}

      {#if showPasswordForm}
        <hr class="auth-rule" />
        <p class="auth-label">Password</p>
        <form class="auth-pw" onsubmit={onChange}>
          <div class="modal-field">
            <label for="{uid}-current">Current password</label>
            <input type="password" id="{uid}-current" autocomplete="current-password" bind:value={current} />
          </div>
          <div class="modal-field">
            <label for="{uid}-next">New password</label>
            <input type="password" id="{uid}-next" autocomplete="new-password" bind:value={next} />
          </div>
          <div class="auth-actions">
            <button class="btn" type="submit" disabled={busy}>Change password</button>
          </div>
        </form>
        <p class="auth-status" class:is-error={messageKind === 'is-error'} class:is-ok={messageKind === 'is-ok'}>{message}</p>
      {/if}
    </div>
  {/snippet}
  {#snippet bar()}
    <button class="btn" onclick={onSignOut}>Sign out</button>
    <button class="btn btn-primary" onclick={onClose}>Done</button>
  {/snippet}
</Modal>
