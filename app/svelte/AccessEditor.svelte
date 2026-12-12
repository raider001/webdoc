<!--
  Shared inline ACL editor used for both Document Permissions and Domain Permissions.
-->
<script lang="ts">
  import type { GroupSpec, DeclaredAccess, AdminDirectoryUser, AdminDocEffective } from '/js/auth.js';
  import { uniqueBy } from '/js/lists.js';
  import GroupChip from './GroupChip.svelte';

  type Props = {
    declared: DeclaredAccess | null;
    groups: GroupSpec[];
    users: AdminDirectoryUser[];
    enclosing?: AdminDocEffective | null;
    clearLabel?: string;
    saving?: boolean;
    onSave: (access: DeclaredAccess | null) => void;
    onCancel: () => void;
  };

  let {
    declared,
    groups,
    users,
    enclosing = null,
    clearLabel = 'All signed-in',
    saving = false,
    onSave,
    onCancel,
  }: Props = $props();

  const UNPARSABLE = '\u0000unparsable';

  function cleanList(items: string[] | null | undefined): string[] {
    if (!items) return [];
    return items.filter(x => x && x !== UNPARSABLE);
  }

  let adminsOnly = $state(false);
  let readGroups: string[] = $state([]);
  let readUsers: string[] = $state([]);
  let writeGroups: string[] = $state([]);
  let writeUsers: string[] = $state([]);
  let hidden = $state(false);
  let userFilter = $state('');

  $effect(() => {
    const dec = declared;
    const rg = cleanList(dec?.read);
    const ru = cleanList(dec?.readUsers);
    const wg = cleanList(dec?.write);
    const wu = cleanList(dec?.writeUsers);
    const hasReadDecl = !!(dec && (dec.read !== undefined || dec.readUsers !== undefined));
    readGroups = rg;
    readUsers = ru;
    writeGroups = wg;
    writeUsers = wu;
    hidden = !!(dec && dec.hidden);
    adminsOnly = !!(dec?.adminsOnly) || (hasReadDecl && rg.length === 0 && ru.length === 0);
  });

  function toggleItem(list: string[], value: string, checked: boolean): string[] {
    if (checked) return list.includes(value) ? list : [...list, value];
    return list.filter(v => v !== value);
  }

  function isReadOnlyGroup(spec: GroupSpec): boolean {
    return !!spec.readOnly || spec.name.toLowerCase() === 'guest';
  }

  const writableGroups = $derived(uniqueBy(groups, g => g.name).filter(g => !isReadOnlyGroup(g)));

  function applyPreset(preset: 'clear' | 'admins_only' | 'public_guest'): void {
    if (preset === 'clear') {
      adminsOnly = false;
      readGroups = [];
      readUsers = [];
      writeGroups = [];
      writeUsers = [];
      hidden = false;
    } else if (preset === 'public_guest') {
      adminsOnly = false;
      readGroups = ['guest'];
      readUsers = [];
      writeGroups = writeGroups.filter(g => g !== 'guest');
      hidden = false;
    } else {
      adminsOnly = true;
      readGroups = [];
      readUsers = [];
      writeGroups = [];
      writeUsers = [];
      hidden = true;
    }
  }

  function submit(): void {
    if (adminsOnly) {
      onSave({ adminsOnly: true, hidden });
      return;
    }
    const cleanWriteGroups = writeGroups.filter(g => g.toLowerCase() !== 'guest');
    const acc: DeclaredAccess = {};
    if (readGroups.length) acc.read = readGroups;
    if (readUsers.length) acc.readUsers = readUsers;
    if (cleanWriteGroups.length) acc.write = cleanWriteGroups;
    if (writeUsers.length) acc.writeUsers = writeUsers;
    if (hidden) acc.hidden = true;
    onSave(Object.keys(acc).length ? acc : null);
  }

  const pickableUsers = $derived.by(() => {
    const q = userFilter.trim().toLowerCase();
    return uniqueBy(users.filter(u => !u.admin), u => u.username.toLowerCase()).filter(u => {
      if (!q) return true;
      return u.username.toLowerCase().includes(q) || (u.displayName || '').toLowerCase().includes(q);
    });
  });

  const enclosingSummary = $derived.by(() => {
    if (!enclosing) return '';
    const bits: string[] = [];
    const rg = cleanList(enclosing.read);
    const ru = cleanList(enclosing.readUsers);
    const wg = cleanList(enclosing.write);
    const wu = cleanList(enclosing.writeUsers);
    if (enclosing.read !== null || enclosing.readUsers !== null) {
      const allowed = [...rg, ...ru.map(u => '@' + u)];
      bits.push('Read: ' + (allowed.length ? allowed.join(', ') : 'Admins only'));
    }
    if (enclosing.write !== null || enclosing.writeUsers !== null) {
      const allowedW = [...wg, ...wu.map(u => '@' + u)];
      bits.push('Write: ' + (allowedW.length ? allowedW.join(', ') : 'Admins only'));
    }
    if (enclosing.hidden) bits.push('Hidden');
    return bits.join(' · ');
  });
</script>

<div class="admin-perm-editor">
  <div class="admin-preset-bar">
    <span class="auth-muted">Quick presets:</span>
    <button type="button" class="btn btn-sm" onclick={() => applyPreset('clear')}>{clearLabel}</button>
    {#if groups.some(g => g.name.toLowerCase() === 'guest')}
      <button type="button" class="btn btn-sm" onclick={() => applyPreset('public_guest')}>Public (guest read-only)</button>
    {/if}
    <button type="button" class="btn btn-sm" onclick={() => applyPreset('admins_only')}>Admins only (hidden)</button>
  </div>

  {#if enclosingSummary}
    <p class="auth-hint admin-enclosing-note">
      Enclosing domain restriction applies ({enclosingSummary}). Non-global admins can narrow within these bounds or clear overrides to inherit.
    </p>
  {/if}

  <label class="admin-flag">
    <input type="checkbox" bind:checked={adminsOnly} />
    Restrict to administrators only
  </label>

  {#if !adminsOnly}
    {#if users.length > 6}
      <input
        type="search"
        class="admin-search admin-search-compact"
        placeholder="Filter users for read/write…"
        aria-label="Filter users"
        bind:value={userFilter}
      />
    {/if}
    <div class="admin-perm-grid">
      <div class="admin-perm-col">
        <p class="auth-label">Who can read — Groups</p>
        <div class="admin-groups">
          {#each uniqueBy(groups, g => g.name) as spec (spec.name)}
            <label class="admin-group">
              <input
                type="checkbox"
                checked={readGroups.includes(spec.name)}
                onchange={ev => { readGroups = toggleItem(readGroups, spec.name, ev.currentTarget.checked); }}
              /><GroupChip name={spec.name} small />
            </label>
          {:else}
            <span class="auth-muted">No groups defined yet.</span>
          {/each}
        </div>
        <p class="auth-label">Who can read — Specific users</p>
        <div class="admin-user-picks">
          {#each pickableUsers as u (u.username)}
            {@const uname = u.username.toLowerCase()}
            <label class="admin-group">
              <input
                type="checkbox"
                checked={readUsers.includes(uname)}
                onchange={ev => { readUsers = toggleItem(readUsers, uname, ev.currentTarget.checked); }}
              /><code>@{u.username}</code>
            </label>
          {:else}
            <span class="auth-muted">No matching non-admin accounts.</span>
          {/each}
        </div>
      </div>

      <div class="admin-perm-col">
        <p class="auth-label">Who can edit — Groups</p>
        <div class="admin-groups">
          {#each writableGroups as spec (spec.name)}
            <label class="admin-group">
              <input
                type="checkbox"
                checked={writeGroups.includes(spec.name)}
                onchange={ev => { writeGroups = toggleItem(writeGroups, spec.name, ev.currentTarget.checked); }}
              /><GroupChip name={spec.name} small />
            </label>
          {/each}
        </div>
        {#if groups.some(g => isReadOnlyGroup(g))}
          <span class="auth-hint">Read-only groups (<code>guest</code>) can never be granted edit rights.</span>
        {/if}
        <p class="auth-label">Who can edit — Specific users</p>
        <div class="admin-user-picks">
          {#each pickableUsers as u (u.username)}
            {@const uname = u.username.toLowerCase()}
            <label class="admin-group">
              <input
                type="checkbox"
                checked={writeUsers.includes(uname)}
                onchange={ev => { writeUsers = toggleItem(writeUsers, uname, ev.currentTarget.checked); }}
              /><code>@{u.username}</code>
            </label>
          {:else}
            <span class="auth-muted">Leave empty to use default writer rules.</span>
          {/each}
        </div>
      </div>
    </div>
  {/if}

  <label class="admin-flag admin-hide-toggle">
    <input type="checkbox" bind:checked={hidden} />
    Hide completely (omit from tree, search, and map for users without read access)
  </label>
  <p class="auth-hint">Administrators always retain full access within their scope. Leave Read empty to inherit or allow all signed-in users.</p>

  <div class="auth-actions">
    <button type="button" class="btn btn-sm" onclick={onCancel}>Cancel</button>
    <button type="button" class="btn btn-primary btn-sm" disabled={saving} onclick={submit}>
      {saving ? 'Saving…' : 'Save permissions'}
    </button>
  </div>
</div>
