<!--
  Dynamic User Groups Tab:
    - Create, edit (label, validated hex color, description), and delete user groups.
    - Assign and view group members directly inside each group card.
    - Respects Global vs Domain-owned scopes and protected configuration invariants.
-->
<script lang="ts">
  import {
    createAdminGroup, updateAdminGroup, deleteAdminGroup, updateGroupMembers,
    formatDomainScope,
  } from '/js/auth.js';
  import type {
    AdminGroupsResponse, GroupSpec, DomainScope, AdminDirectoryUser,
  } from '/js/auth.js';
  import { uniqueBy } from '/js/lists.js';
  import GroupChip from './GroupChip.svelte';

  type Props = {
    data: AdminGroupsResponse | null;
    failed?: boolean;
    onChanged: () => Promise<void> | void;
  };

  let { data, failed = false, onChanged }: Props = $props();
  const uid = $props.id();

  let query = $state('');
  let msg = $state('');
  let msgKind: '' | 'is-error' | 'is-ok' = $state('');
  let busy = $state(false);

  // Create form state
  let showCreate = $state(false);
  let newName = $state('');
  let newLabel = $state('');
  let newDesc = $state('');
  let newColor = $state('');
  let newColorPick = $state('#0ea5e9');
  let newScopeChoice = $state('global');
  let newFolderSource = $state('');
  let newFolderPath = $state('');

  // Edit group details state
  let editingName: string | null = $state(null);
  let editLabel = $state('');
  let editDesc = $state('');
  let editColor = $state('');
  let editColorPick = $state('#0ea5e9');

  // Manage members state
  let membersGroupName: string | null = $state(null);
  let draftMembers: string[] = $state([]);
  let memberFilter = $state('');

  const scopeOptions = $derived.by(() => {
    const opts: { key: string; label: string; scope: DomainScope | null }[] = [];
    if (!data) return opts;
    if (data.isGlobalAdmin) {
      opts.push({ key: 'global', label: 'Global (all projects & domains)', scope: null });
      for (const p of data.projects) {
        opts.push({ key: 'project:' + p.name, label: 'Project: ' + p.name, scope: { type: 'project', project: p.name } });
        for (const s of p.sources) {
          opts.push({
            key: 'source:' + s,
            label: 'Source: ' + s + ' (' + p.name + ')',
            scope: { type: 'source', project: p.name, source: s },
          });
        }
      }
      if (data.projects.some(p => p.sources.length)) {
        opts.push({ key: 'custom-folder', label: 'Folder domain…', scope: null });
      }
    } else {
      for (const sc of data.adminDomains) {
        const key = sc.type + ':' + sc.project + ':' + (sc.source || '') + ':' + (sc.path || '');
        opts.push({ key, label: formatDomainScope(sc), scope: sc });
      }
    }
    return opts;
  });

  $effect(() => {
    if (!data) return;
    if (!data.isGlobalAdmin && scopeOptions.length && newScopeChoice === 'global') {
      newScopeChoice = scopeOptions[0].key;
    }
    if (!newFolderSource && data.projects.length && data.projects[0].sources.length) {
      newFolderSource = data.projects[0].sources[0];
    }
  });

  function resolveNewScope(): { scope: DomainScope | null; error?: string } {
    if (!data) return { scope: null };
    if (newScopeChoice === 'global') {
      if (!data.isGlobalAdmin) return { scope: null, error: 'Domain admins must pick a domain scope.' };
      return { scope: null };
    }
    if (newScopeChoice === 'custom-folder') {
      const clean = newFolderPath.trim().replace(/^\/+|\/+$/g, '');
      if (!newFolderSource || !clean) return { scope: null, error: 'Choose a source and enter a folder path.' };
      const ownerProj = data.projects.find(p => p.sources.includes(newFolderSource));
      if (!ownerProj) return { scope: null, error: 'Unknown source.' };
      const rel = clean.toLowerCase().startsWith((newFolderSource + '/').toLowerCase())
        ? clean.slice(newFolderSource.length + 1)
        : clean;
      if (!rel) return { scope: null, error: 'Enter a subfolder path inside ' + newFolderSource + '.' };
      return {
        scope: { type: 'folder', project: ownerProj.name, source: newFolderSource, path: newFolderSource + '/' + rel },
      };
    }
    const found = scopeOptions.find(o => o.key === newScopeChoice);
    return { scope: found ? found.scope : null };
  }

  function resetCreate(): void {
    newName = '';
    newLabel = '';
    newDesc = '';
    newColor = '';
    newFolderPath = '';
  }

  async function submitCreate(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    if (busy) return;
    const resolved = resolveNewScope();
    if (resolved.error) {
      msgKind = 'is-error';
      msg = resolved.error;
      return;
    }
    busy = true;
    msg = '';
    const r = await createAdminGroup({
      name: newName.trim(),
      label: newLabel.trim() || undefined,
      description: newDesc.trim(),
      color: newColor.trim() || null,
      ownerScope: resolved.scope,
    });
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not create group.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Created group "' + (r.group?.name || newName.trim()) + '".';
    resetCreate();
    showCreate = false;
    await onChanged();
  }

  function openEdit(g: GroupSpec): void {
    membersGroupName = null;
    if (editingName === g.name) {
      editingName = null;
      return;
    }
    editingName = g.name;
    editLabel = g.label || g.name;
    editDesc = g.description || '';
    editColor = g.color || '';
    if (g.color && /^#[0-9a-fA-F]{6}$/.test(g.color)) editColorPick = g.color;
  }

  async function submitEdit(ev: SubmitEvent, name: string): Promise<void> {
    ev.preventDefault();
    if (busy) return;
    busy = true;
    msg = '';
    const r = await updateAdminGroup({
      name,
      label: editLabel.trim() || name,
      description: editDesc.trim(),
      color: editColor.trim() || null,
    });
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update group.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Updated group "' + name + '".';
    editingName = null;
    await onChanged();
  }

  function openMembers(g: GroupSpec): void {
    editingName = null;
    if (membersGroupName === g.name) {
      membersGroupName = null;
      return;
    }
    membersGroupName = g.name;
    draftMembers = [...(g.members || []).map(u => u.toLowerCase())];
    memberFilter = '';
  }

  function toggleMember(username: string, checked: boolean): void {
    const u = username.toLowerCase();
    if (checked) {
      if (!draftMembers.includes(u)) draftMembers = [...draftMembers, u];
    } else {
      draftMembers = draftMembers.filter(x => x !== u);
    }
  }

  async function saveMembers(name: string): Promise<void> {
    if (busy) return;
    busy = true;
    msg = '';
    const r = await updateGroupMembers({ name, members: draftMembers });
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update group members.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Updated members for "' + name + '".';
    membersGroupName = null;
    await onChanged();
  }

  async function handleDelete(g: GroupSpec): Promise<void> {
    const notes: string[] = [];
    if (g.memberCount) notes.push(g.memberCount + ' member(s) will lose this group');
    if (g.docCount) notes.push(g.docCount + ' document ACL(s) still reference it');
    if (g.domainCount) notes.push(g.domainCount + ' domain rule(s) still reference it');
    const extra = notes.length ? ' (' + notes.join('; ') + ')' : '';
    if (!window.confirm('Delete group "' + g.name + '"' + extra + '?')) return;
    busy = true;
    msg = '';
    const r = await deleteAdminGroup(g.name);
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not delete group.';
      return;
    }
    const warnRefs = (r.referencedDocs?.length || 0) + (r.referencedDomains?.length || 0);
    msgKind = 'is-ok';
    msg = 'Deleted group "' + g.name + '"' + (warnRefs ? ' (' + warnRefs + ' ACL reference(s) now fail closed until updated).' : '.');
    if (editingName === g.name) editingName = null;
    if (membersGroupName === g.name) membersGroupName = null;
    await onChanged();
  }

  const filteredGroups = $derived.by(() => {
    if (!data) return [];
    const q = query.trim().toLowerCase();
    return data.groups.filter(g => {
      if (!q) return true;
      return g.name.toLowerCase().includes(q) ||
        g.label.toLowerCase().includes(q) ||
        (g.description || '').toLowerCase().includes(q);
    });
  });

  const filteredUsers: AdminDirectoryUser[] = $derived.by(() => {
    if (!data) return [];
    const q = memberFilter.trim().toLowerCase();
    return uniqueBy(data.users, u => u.username.toLowerCase()).filter(u => {
      if (!q) return true;
      return u.username.toLowerCase().includes(q) || (u.displayName || '').toLowerCase().includes(q);
    });
  });
</script>

<div class="auth-panel-body admin-docs-body">
  <div class="admin-toolbar">
    <input
      type="search"
      class="admin-search"
      placeholder="Filter groups by name, label, or description…"
      aria-label="Filter groups"
      bind:value={query}
    />
    {#if data && !data.readOnly}
      <button
        type="button"
        class="btn btn-primary btn-sm"
        onclick={() => { showCreate = !showCreate; }}
      >{showCreate ? 'Close form' : '+ New group'}</button>
    {/if}
  </div>

  {#if showCreate && data}
    <form class="admin-create-card" onsubmit={submitCreate}>
      <p class="auth-label">Create dynamic access group</p>
      <div class="admin-create-grid">
        <div class="modal-field">
          <label for="{uid}-gname">Group ID (2–32 chars)</label>
          <input type="text" id="{uid}-gname" placeholder="release-team" required bind:value={newName} />
        </div>
        <div class="modal-field">
          <label for="{uid}-glabel">Display label</label>
          <input type="text" id="{uid}-glabel" placeholder="Release Team" bind:value={newLabel} />
        </div>
        <div class="modal-field">
          <label for="{uid}-gcolor">Badge color (hex or auto)</label>
          <div class="admin-color-row">
            <input
              type="color"
              class="admin-color-swatch"
              aria-label="Pick group color"
              value={newColorPick}
              oninput={ev => { newColorPick = ev.currentTarget.value; newColor = ev.currentTarget.value; }}
            />
            <input type="text" id="{uid}-gcolor" placeholder="Auto (#0ea5e9)" bind:value={newColor} />
            <button type="button" class="btn btn-sm" onclick={() => { newColor = ''; }}>Auto</button>
          </div>
        </div>
        <div class="modal-field">
          <label for="{uid}-gscope">Ownership scope</label>
          <select id="{uid}-gscope" bind:value={newScopeChoice}>
            {#each scopeOptions as opt (opt.key)}
              <option value={opt.key}>{opt.label}</option>
            {/each}
          </select>
        </div>
      </div>

      {#if newScopeChoice === 'custom-folder'}
        <div class="admin-create-grid">
          <div class="modal-field">
            <label for="{uid}-gfsrc">Source</label>
            <select id="{uid}-gfsrc" bind:value={newFolderSource}>
              {#each data.projects.flatMap(p => p.sources) as s (s)}
                <option value={s}>{s}</option>
              {/each}
            </select>
          </div>
          <div class="modal-field">
            <label for="{uid}-gfpath">Folder path</label>
            <input type="text" id="{uid}-gfpath" placeholder="engineering/release" bind:value={newFolderPath} />
          </div>
        </div>
      {/if}

      <div class="modal-field">
        <label for="{uid}-gdesc">Description (optional)</label>
        <input type="text" id="{uid}-gdesc" placeholder="Who belongs in this group and what it grants…" bind:value={newDesc} />
      </div>

      <div class="admin-group-preview">
        <span class="auth-muted">Preview:</span>
        <GroupChip
          name={newName.trim().toLowerCase() || 'group'}
          labelOverride={newLabel.trim() || newName.trim() || 'New group'}
          colorOverride={/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(newColor.trim()) ? newColor.trim() : null}
        />
      </div>

      <div class="auth-actions">
        <button type="button" class="btn btn-sm" onclick={() => { showCreate = false; resetCreate(); }}>Cancel</button>
        <button type="submit" class="btn btn-primary btn-sm" disabled={busy}>
          {busy ? 'Creating…' : 'Create group'}
        </button>
      </div>
    </form>
  {/if}

  {#if msg}
    <p class="auth-status" class:is-error={msgKind === 'is-error'} class:is-ok={msgKind === 'is-ok'}>{msg}</p>
  {/if}

  <div class="admin-list">
    {#if failed}
      <p class="auth-status is-error">Could not load user groups.</p>
    {:else if !data}
      <p class="auth-muted">Loading groups…</p>
    {:else if filteredGroups.length === 0}
      <p class="auth-muted">No groups match this filter.</p>
    {:else}
      {#each filteredGroups as g (g.name)}
        <div class="admin-row">
          <div class="admin-doc-head">
            <div class="admin-doc-meta">
              <GroupChip name={g.name} labelOverride={g.label} colorOverride={g.color} />
              <code class="admin-doc-id">{g.name}</code>
              <span class="admin-domain-chip">{formatDomainScope(g.ownerScope)}</span>
              {#if g.readOnly}<span class="auth-badge is-warn">Read-only</span>{/if}
              {#if g.protected}<span class="auth-badge">Protected</span>{/if}
              {#if g.isSeed}<span class="auth-badge">Config seed</span>{/if}
            </div>
            <div class="admin-doc-actions">
              {#if g.editable}
                <button type="button" class="btn btn-sm" onclick={() => openMembers(g)}>
                  {membersGroupName === g.name ? 'Close' : 'Members (' + (g.memberCount ?? 0) + ')'}
                </button>
                <button type="button" class="btn btn-sm" onclick={() => openEdit(g)}>
                  {editingName === g.name ? 'Close' : 'Edit'}
                </button>
              {/if}
              {#if g.deletable}
                <button type="button" class="btn btn-danger btn-sm" disabled={busy} onclick={() => handleDelete(g)}>Delete</button>
              {:else if g.editable && g.protected}
                <button type="button" class="btn btn-sm" disabled title="Protected by config.json (adminGroups/defaultGroups/etc.)">Protected</button>
              {/if}
            </div>
          </div>

          <div class="admin-doc-badges">
            {#if g.description}
              <span class="auth-muted">{g.description}</span>
            {/if}
            <span class="auth-muted">
              {g.memberCount ?? 0} member{(g.memberCount ?? 0) === 1 ? '' : 's'}
              · {g.docCount ?? 0} doc ACL{(g.docCount ?? 0) === 1 ? '' : 's'}
              · {g.domainCount ?? 0} domain rule{(g.domainCount ?? 0) === 1 ? '' : 's'}
            </span>
          </div>

          {#if editingName === g.name}
            <form class="admin-perm-editor" onsubmit={ev => submitEdit(ev, g.name)}>
              <div class="admin-create-grid">
                <div class="modal-field">
                  <label for="{uid}-elabel-{g.name}">Display label</label>
                  <input type="text" id="{uid}-elabel-{g.name}" required bind:value={editLabel} />
                </div>
                <div class="modal-field">
                  <label for="{uid}-ecolor-{g.name}">Color (hex or empty for auto)</label>
                  <div class="admin-color-row">
                    <input
                      type="color"
                      class="admin-color-swatch"
                      aria-label="Pick color"
                      value={editColorPick}
                      oninput={ev => { editColorPick = ev.currentTarget.value; editColor = ev.currentTarget.value; }}
                    />
                    <input type="text" id="{uid}-ecolor-{g.name}" placeholder="Auto" bind:value={editColor} />
                    <button type="button" class="btn btn-sm" onclick={() => { editColor = ''; }}>Auto</button>
                  </div>
                </div>
              </div>
              <div class="modal-field">
                <label for="{uid}-edesc-{g.name}">Description</label>
                <input type="text" id="{uid}-edesc-{g.name}" bind:value={editDesc} />
              </div>
              <div class="auth-actions">
                <button type="button" class="btn btn-sm" onclick={() => { editingName = null; }}>Cancel</button>
                <button type="submit" class="btn btn-primary btn-sm" disabled={busy}>
                  {busy ? 'Saving…' : 'Save group'}
                </button>
              </div>
            </form>
          {/if}

          {#if membersGroupName === g.name}
            <div class="admin-perm-editor">
              <p class="auth-label">Members of {g.label}</p>
              {#if data.users.length > 6}
                <input
                  type="search"
                  class="admin-search admin-search-compact"
                  placeholder="Filter users…"
                  bind:value={memberFilter}
                />
              {/if}
              <div class="admin-user-picks">
                {#each filteredUsers as u (u.username)}
                  {@const uname = u.username.toLowerCase()}
                  <label class="admin-group">
                    <input
                      type="checkbox"
                      checked={draftMembers.includes(uname)}
                      onchange={ev => toggleMember(uname, ev.currentTarget.checked)}
                    />
                    <code>@{u.username}</code>
                    {#if u.displayName && u.displayName !== u.username}<span class="auth-muted">({u.displayName})</span>{/if}
                  </label>
                {:else}
                  <span class="auth-muted">No matching accounts.</span>
                {/each}
              </div>
              <p class="auth-hint">Updating members takes effect immediately and signs out affected non-global-admin sessions.</p>
              <div class="auth-actions">
                <button type="button" class="btn btn-sm" onclick={() => { membersGroupName = null; }}>Cancel</button>
                <button type="button" class="btn btn-primary btn-sm" disabled={busy} onclick={() => saveMembers(g.name)}>
                  {busy ? 'Saving…' : 'Save members'}
                </button>
              </div>
            </div>
          {/if}
        </div>
      {/each}
    {/if}
  </div>
</div>
