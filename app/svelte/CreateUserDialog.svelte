<!--
  "Add an account" - the administrator's way to invite/create an account directly.
  In passwordless email_otp mode, asks for Username + Email (no password needed).
-->
<script lang="ts">
  import { adminUser } from '/js/auth.js';
  import { authView } from './stores/auth.svelte.js';
  import Modal from './Modal.svelte';

  type Props = {
    onClose: () => void;
    onCreated: () => void;
  };

  let { onClose, onCreated }: Props = $props();
  const uid = $props.id();

  let username = $state('');
  let email = $state('');
  let password = $state('');
  let display = $state('');
  let busy = $state(false);
  let message = $state('');

  const passwordless = $derived(authView.loginMode === 'email_otp');

  let userBox: HTMLInputElement | undefined = $state();

  $effect(() => {
    const t = window.setTimeout(() => { if (userBox) userBox.focus(); }, 30);
    return () => window.clearTimeout(t);
  });

  async function create(): Promise<void> {
    busy = true;
    const payload: Record<string, unknown> = {
      username: username.trim(),
      displayName: display.trim(),
      ...(email.trim() ? { email: email.trim() } : {}),
    };
    if (!passwordless || password) payload.password = password;
    const r = await adminUser('create', payload);
    busy = false;
    if (!r.ok) {
      message = r.error || 'That did not work.';
      return;
    }
    onCreated();
    onClose();
  }
</script>

<Modal title="Add an account" {onClose}>
  {#snippet body()}
    <div class="auth-panel-body">
      <div class="modal-field">
        <label for="{uid}-user">Username</label>
        <input type="text" id="{uid}-user" autocomplete="off" bind:value={username} bind:this={userBox} />
      </div>
      <div class="modal-field">
        <label for="{uid}-email">Email address {passwordless ? '(required)' : '(optional)'}</label>
        <input type="email" id="{uid}-email" autocomplete="off" bind:value={email} />
      </div>
      {#if !passwordless}
        <div class="modal-field">
          <label for="{uid}-pass">Password</label>
          <input type="password" id="{uid}-pass" autocomplete="new-password" bind:value={password} />
        </div>
      {/if}
      <div class="modal-field">
        <label for="{uid}-name">Display name (optional)</label>
        <input type="text" id="{uid}-name" autocomplete="off" bind:value={display} />
      </div>
      <p class="auth-hint">The account starts with no groups. Assign them from the account list.</p>
      <p class="auth-status" class:is-error={!!message}>{message}</p>
    </div>
  {/snippet}
  {#snippet bar()}
    <button class="btn" onclick={onClose}>Cancel</button>
    <button class="btn btn-primary" onclick={create} disabled={busy}>Create</button>
  {/snippet}
</Modal>
