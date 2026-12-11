<!--
  Unified Administrator Console:
    1. Documents & Permissions — create new documents with initial ACLs, inspect
       and edit per-document group AND per-user read/write permissions, or
       soft-delete documents into recoverable trash.
    2. Accounts — create/invite accounts, assign groups, toggle administrator /
       disabled status, reset 2FA, or delete accounts.
    3. Trash — inspect and restore soft-deleted documents.

  All attacker-controlled strings (titles, ids, usernames, display names, group
  labels, error messages) are rendered strictly as text via {expr} — never {@html}.
-->
<script lang="ts">
  import {
    listUsers, adminUser,
    listAdminDocs, createAdminDoc, updateDocAccess, deleteAdminDoc,
    listTrash, restoreTrash,
  } from '/js/auth.js';
  import { uniqueBy, uniqueStrings } from '/js/lists.js';
  import type {
    AuthReply, GroupSpec, DeclaredAccess,
    AdminDocRecord, AdminSourceSpec, TrashItem,
  } from '/js/auth.js';
  import type { AdminUser } from './stores/auth.svelte.js';
  import Modal from './Modal.svelte';
  import UserRow from './UserRow.svelte';
  import GroupChip from './GroupChip.svelte';

  type AdminTab = 'docs' | 'accounts' | 'trash';
  type DocFilter = 'all' | 'restricted' | 'unrestricted';
  type NewAccessPreset = 'unrestricted' | 'admins_only' | 'custom';

  type Props = {
    onClose: () => void;
    onAddAccount: (onCreated: () => void) => void;
    initialTab?: AdminTab;
    onNavigate?: (id: string) => void;
    onDocsChanged?: () => void;
  };

  let {
    onClose,
    onAddAccount,
    initialTab = 'docs',
    onNavigate,
    onDocsChanged,
  }: Props = $props();

  const uid = $props.id();
  const UNPARSABLE = '\u0000unparsable';

  let selectedTab: AdminTab | null = $state(null);
  const activeTab: AdminTab = $derived(
    selectedTab ?? (initialTab === 'accounts' || initialTab === 'trash' ? initialTab : 'docs')
  );

  // ---- Shared Accounts & Groups state -------------------------------------
  let users: AdminUser[] | null = $state(null);
  let allGroups: GroupSpec[] = $state([]);
  let usersFailed = $state(false);
  let userMsg = $state('');
  let userMsgKind: '' | 'is-error' | 'is-ok' = $state('');

  // ---- Documents & Permissions state --------------------------------------
  let sources: AdminSourceSpec[] = $state([]);
  let docs: AdminDocRecord[] | null = $state(null);
  let docsReadOnly = $state(false);
  let docsFailed = $state(false);
  let docMsg = $state('');
  let docMsgKind: '' | 'is-error' | 'is-ok' = $state('');
  let docQuery = $state('');
  let docFilter: DocFilter = $state('all');

  // Inline Create Document form state
  let showCreateForm = $state(false);
  let newSource = $state('');
  let newPath = $state('');
  let newTitle = $state('');
  let newPreset: NewAccessPreset = $state('unrestricted');
  let newReadGroups: string[] = $state([]);
  let newReadUsers: string[] = $state([]);
  let newWriteGroups: string[] = $state([]);
  let newWriteUsers: string[] = $state([]);
  let newHidden = $state(false);
  let creatingDoc = $state(false);

  // Inline Per-Document Permission editor state
  let editingDocId: string | null = $state(null);
  let editAdminsOnly = $state(false);
  let editReadGroups: string[] = $state([]);
  let editReadUsers: string[] = $state([]);
  let editWriteGroups: string[] = $state([]);
  let editWriteUsers: string[] = $state([]);
  let editHidden = $state(false);
  let savingAcl = $state(false);

  // ---- Trash state --------------------------------------------------------
  let trashItems: TrashItem[] | null = $state(null);
  let trashMsg = $state('');
  let trashMsgKind: '' | 'is-error' | 'is-ok' = $state('');
  let restoringId = $state('');

  // ---- Helpers ------------------------------------------------------------
  function cleanList(items: string[] | null | undefined): string[] {
    if (!items) return [];
    return items.filter(x => x && x !== UNPARSABLE);
  }

  function isDocRestricted(doc: AdminDocRecord): boolean {
    const e = doc.effective;
    return !!(e.read !== null || e.write !== null || e.readUsers !== null || e.writeUsers !== null || e.hidden);
  }

  function isAdminsOnlyEff(doc: AdminDocRecord): boolean {
    const e = doc.effective;
    const hasReadRule = e.read !== null || e.readUsers !== null;
    return hasReadRule && cleanList(e.read).length === 0 && cleanList(e.readUsers).length === 0;
  }

  function toggleItem(list: string[], value: string, checked: boolean): string[] {
    return checked ? uniqueStrings([...list, value]) : list.filter(v => v !== value);
  }

  const nonAdminUsers: AdminUser[] = $derived(
    ((users ?? []) as AdminUser[]).filter(u => !u.admin)
  );

  const writableSources = $derived(
    sources.filter(s => !s.readOnly)
  );

  const filteredDocs = $derived.by(() => {
    const list = docs || [];
    const q = docQuery.trim().toLowerCase();
    return list.filter(d => {
      if (docFilter === 'restricted' && !isDocRestricted(d)) return false;
      if (docFilter === 'unrestricted' && isDocRestricted(d)) return false;
      if (!q) return true;
      return d.id.toLowerCase().includes(q) || d.title.toLowerCase().includes(q);
    });
  });

  // ---- Data loaders -------------------------------------------------------
  async function refreshUsers(): Promise<void> {
    const data = await listUsers();
    if (!data) { usersFailed = true; return; }
    usersFailed = false;
    users = data.users;
    allGroups = data.groups;
  }

  async function refreshDocs(): Promise<void> {
    const data = await listAdminDocs();
    if (!data) { docsFailed = true; return; }
    docsFailed = false;
    sources = data.sources;
    allGroups = data.groups;
    users = data.users;
    docs = data.docs;
    docsReadOnly = data.readOnly;
    if (!newSource) {
      const firstWritable = data.sources.find(s => !s.readOnly) || data.sources[0];
      if (firstWritable) newSource = firstWritable.name;
    }
  }

  async function refreshTrash(): Promise<void> {
    if (!sources.length) await refreshDocs();
    const all: TrashItem[] = [];
    for (const s of sources) {
      const items = await listTrash(s.name);
      for (const item of items) all.push(item);
    }
    all.sort((a, b) => (b.deletedAt || '').localeCompare(a.deletedAt || ''));
    trashItems = all;
  }

  function switchTab(tab: AdminTab): void {
    selectedTab = tab;
    if (tab === 'docs' && docs === null) refreshDocs();
    else if (tab === 'accounts' && users === null) refreshUsers();
    else if (tab === 'trash') refreshTrash();
  }

  // ---- Account actions ----------------------------------------------------
  async function applyUserChange(promise: Promise<AuthReply>): Promise<void> {
    const r = await promise;
    userMsgKind = r.ok ? 'is-ok' : 'is-error';
    userMsg = r.ok ? 'Saved.' : (r.error || 'That did not work.');
    refreshUsers();
  }

  // ---- Document create actions --------------------------------------------
  function resetCreateForm(): void {
    newPath = '';
    newTitle = '';
    newPreset = 'unrestricted';
    newReadGroups = [];
    newReadUsers = [];
    newWriteGroups = [];
    newWriteUsers = [];
    newHidden = false;
  }

  function buildNewAccess(): DeclaredAccess | null {
    if (newPreset === 'unrestricted') return null;
    if (newPreset === 'admins_only') return { adminsOnly: true, hidden: true };
    const acc: DeclaredAccess = {};
    if (newReadGroups.length) acc.read = newReadGroups;
    if (newReadUsers.length) acc.readUsers = newReadUsers;
    if (newWriteGroups.length) acc.write = newWriteGroups;
    if (newWriteUsers.length) acc.writeUsers = newWriteUsers;
    if (newHidden) acc.hidden = true;
    return Object.keys(acc).length ? acc : null;
  }

  async function submitNewDoc(openAfter: boolean): Promise<void> {
    if (creatingDoc) return;
    const path = newPath.trim();
    if (!newSource || !path) {
      docMsgKind = 'is-error';
      docMsg = 'Choose a source and enter a document path (e.g. guides/setup).';
      return;
    }
    creatingDoc = true;
    docMsg = '';
    const r = await createAdminDoc({
      source: newSource,
      path,
      title: newTitle.trim() || undefined,
      access: buildNewAccess(),
    });
    creatingDoc = false;
    if (!r.ok) {
      docMsgKind = 'is-error';
      docMsg = r.error || 'Could not create document.';
      return;
    }
    const createdId = r.id || '';
    docMsgKind = 'is-ok';
    docMsg = 'Created ' + createdId + '.';
    resetCreateForm();
    showCreateForm = false;
    if (onDocsChanged) onDocsChanged();
    await refreshDocs();
    if (openAfter && createdId && onNavigate) onNavigate(createdId);
  }

  // ---- Document permission editor actions ---------------------------------
  function openPermEditor(doc: AdminDocRecord): void {
    if (editingDocId === doc.id) {
      editingDocId = null;
      return;
    }
    const dec = doc.declared;
    editingDocId = doc.id;
    editReadGroups = cleanList(dec && dec.read);
    editReadUsers = cleanList(dec && dec.readUsers);
    editWriteGroups = cleanList(dec && dec.write);
    editWriteUsers = cleanList(dec && dec.writeUsers);
    editHidden = !!(dec && dec.hidden);
    const hasReadDecl = !!(dec && (dec.read !== undefined || dec.readUsers !== undefined));
    editAdminsOnly = hasReadDecl && editReadGroups.length === 0 && editReadUsers.length === 0;
  }

  function applyEditPreset(preset: 'unrestricted' | 'admins_only'): void {
    if (preset === 'unrestricted') {
      editAdminsOnly = false;
      editReadGroups = [];
      editReadUsers = [];
      editWriteGroups = [];
      editWriteUsers = [];
      editHidden = false;
    } else {
      editAdminsOnly = true;
      editReadGroups = [];
      editReadUsers = [];
      editWriteGroups = [];
      editWriteUsers = [];
      editHidden = true;
    }
  }

  async function savePermissions(docId: string): Promise<void> {
    if (savingAcl) return;
    savingAcl = true;
    docMsg = '';
    let payload: DeclaredAccess | null;
    if (editAdminsOnly) {
      payload = { adminsOnly: true, hidden: editHidden };
    } else {
      const acc: DeclaredAccess = {};
      if (editReadGroups.length) acc.read = editReadGroups;
      if (editReadUsers.length) acc.readUsers = editReadUsers;
      if (editWriteGroups.length) acc.write = editWriteGroups;
      if (editWriteUsers.length) acc.writeUsers = editWriteUsers;
      if (editHidden) acc.hidden = true;
      payload = Object.keys(acc).length ? acc : null;
    }
    const r = await updateDocAccess(docId, payload);
    savingAcl = false;
    if (!r.ok) {
      docMsgKind = 'is-error';
      docMsg = r.error || 'Could not update permissions.';
      return;
    }
    docMsgKind = 'is-ok';
    docMsg = 'Updated permissions for ' + docId + '.';
    editingDocId = null;
    if (onDocsChanged) onDocsChanged();
    await refreshDocs();
  }

  async function handleDeleteDoc(doc: AdminDocRecord): Promise<void> {
    if (!window.confirm('Move "' + doc.id + '" to trash? You can restore it from the Trash tab.')) return;
    docMsg = '';
    const r = await deleteAdminDoc(doc.id);
    if (!r.ok) {
      docMsgKind = 'is-error';
      docMsg = r.error || 'Could not delete document.';
      return;
    }
    docMsgKind = 'is-ok';
    docMsg = 'Moved ' + doc.id + ' to trash.';
    if (editingDocId === doc.id) editingDocId = null;
    if (onDocsChanged) onDocsChanged();
    await refreshDocs();
  }

  async function handleRestore(item: TrashItem): Promise<void> {
    restoringId = item.trashId;
    trashMsg = '';
    const r = await restoreTrash(item.source, item.trashId);
    restoringId = '';
    trashMsgKind = r.ok ? 'is-ok' : 'is-error';
    trashMsg = r.ok ? ('Restored ' + (r.id || item.id) + '.') : (r.error || 'Could not restore document.');
    if (r.ok && onDocsChanged) onDocsChanged();
    await refreshTrash();
    await refreshDocs();
  }

  // Initial load: refreshDocs() fetches docs, sources, groups, and users in one call.
  refreshDocs();
  $effect(() => {
    if (activeTab === 'trash' && trashItems === null) {
      refreshTrash();
    }
  });
</script>

<Modal title="Admin Console" wide {onClose}>
  {#snippet body()}
    <div class="admin-console">
      <div class="admin-tabs" role="tablist" aria-label="Admin sections">
        <button
          type="button"
          role="tab"
          class="admin-tab"
          class:is-active={activeTab === 'docs'}
          aria-selected={activeTab === 'docs'}
          onclick={() => switchTab('docs')}
        >Documents &amp; Permissions {#if docs !== null}<span class="admin-tab-count">{docs.length}</span>{/if}</button>
        <button
          type="button"
          role="tab"
          class="admin-tab"
          class:is-active={activeTab === 'accounts'}
          aria-selected={activeTab === 'accounts'}
          onclick={() => switchTab('accounts')}
        >Accounts {#if users !== null}<span class="admin-tab-count">{users.length}</span>{/if}</button>
        <button
          type="button"
          role="tab"
          class="admin-tab"
          class:is-active={activeTab === 'trash'}
          aria-selected={activeTab === 'trash'}
          onclick={() => switchTab('trash')}
        >Trash</button>
      </div>

      {#if activeTab === 'docs'}
        <div class="auth-panel-body admin-docs-body">
          <div class="admin-toolbar">
            <input
              type="search"
              class="admin-search"
              placeholder="Filter documents by title or path…"
              aria-label="Filter documents"
              bind:value={docQuery}
            />
            <div class="admin-filter-group" role="group" aria-label="Filter by access">
              <button type="button" class="btn btn-sm" class:btn-primary={docFilter === 'all'} onclick={() => { docFilter = 'all'; }}>All</button>
              <button type="button" class="btn btn-sm" class:btn-primary={docFilter === 'restricted'} onclick={() => { docFilter = 'restricted'; }}>Restricted</button>
              <button type="button" class="btn btn-sm" class:btn-primary={docFilter === 'unrestricted'} onclick={() => { docFilter = 'unrestricted'; }}>Unrestricted</button>
            </div>
            {#if !docsReadOnly && writableSources.length}
              <button
                type="button"
                class="btn btn-primary btn-sm"
                onclick={() => { showCreateForm = !showCreateForm; }}
              >{showCreateForm ? 'Close form' : '+ New document'}</button>
            {/if}
          </div>

          {#if showCreateForm}
            <div class="admin-create-card">
              <p class="auth-label">Create new document</p>
              <div class="admin-create-grid">
                <div class="modal-field">
                  <label for="{uid}-new-src">Source</label>
                  <select id="{uid}-new-src" bind:value={newSource}>
                    {#each writableSources as src (src.name)}
                      <option value={src.name}>{src.name}{#if src.component} ({src.component}){/if}</option>
                    {/each}
                  </select>
                </div>
                <div class="modal-field">
                  <label for="{uid}-new-path">Path (folders/name)</label>
                  <input type="text" id="{uid}-new-path" placeholder="guides/getting-started" bind:value={newPath} />
                </div>
                <div class="modal-field">
                  <label for="{uid}-new-title">Title (optional)</label>
                  <input type="text" id="{uid}-new-title" placeholder="Getting Started" bind:value={newTitle} />
                </div>
                <div class="modal-field">
                  <label for="{uid}-new-preset">Initial access</label>
                  <select id="{uid}-new-preset" bind:value={newPreset}>
                    <option value="unrestricted">All signed-in users</option>
                    <option value="admins_only">Admins only (hidden)</option>
                    <option value="custom">Custom groups &amp; users…</option>
                  </select>
                </div>
              </div>

              {#if newPreset === 'custom'}
                <div class="admin-perm-grid">
                  <div class="admin-perm-col">
                    <p class="auth-label">Who can read — Groups</p>
                    <div class="admin-groups">
                      {#each uniqueBy(allGroups, g => g.name) as spec (spec.name)}
                        <label class="admin-group">
                          <input
                            type="checkbox"
                            checked={newReadGroups.includes(spec.name)}
                            onchange={ev => { newReadGroups = toggleItem(newReadGroups, spec.name, ev.currentTarget.checked); }}
                          /><GroupChip name={spec.name} small />
                        </label>
                      {/each}
                    </div>
                    <p class="auth-label">Who can read — Specific users</p>
                    <div class="admin-user-picks">
                      {#each uniqueBy(nonAdminUsers, u => u.username) as u (u.username)}
                        <label class="admin-group">
                          <input
                            type="checkbox"
                            checked={newReadUsers.includes(u.username.toLowerCase())}
                            onchange={ev => { newReadUsers = toggleItem(newReadUsers, u.username.toLowerCase(), ev.currentTarget.checked); }}
                          /><code>@{u.username}</code>
                        </label>
                      {:else}
                        <span class="auth-muted">No non-admin accounts yet. Add users in the Accounts tab.</span>
                      {/each}
                    </div>
                  </div>
                  <div class="admin-perm-col">
                    <p class="auth-label">Who can edit — Groups</p>
                    <div class="admin-groups">
                      {#each uniqueBy(allGroups, g => g.name) as spec (spec.name)}
                        <label class="admin-group">
                          <input
                            type="checkbox"
                            checked={newWriteGroups.includes(spec.name)}
                            onchange={ev => { newWriteGroups = toggleItem(newWriteGroups, spec.name, ev.currentTarget.checked); }}
                          /><GroupChip name={spec.name} small />
                        </label>
                      {/each}
                    </div>
                    <p class="auth-label">Who can edit — Specific users</p>
                    <div class="admin-user-picks">
                      {#each uniqueBy(nonAdminUsers, u => u.username) as u (u.username)}
                        <label class="admin-group">
                          <input
                            type="checkbox"
                            checked={newWriteUsers.includes(u.username.toLowerCase())}
                            onchange={ev => { newWriteUsers = toggleItem(newWriteUsers, u.username.toLowerCase(), ev.currentTarget.checked); }}
                          /><code>@{u.username}</code>
                        </label>
                      {:else}
                        <span class="auth-muted">No non-admin accounts yet.</span>
                      {/each}
                    </div>
                  </div>
                </div>
                <label class="admin-flag admin-hide-toggle">
                  <input type="checkbox" bind:checked={newHidden} />
                  Hide completely from tree, search, and map for users without read access
                </label>
              {/if}

              <div class="auth-actions">
                <button type="button" class="btn btn-sm" onclick={() => { showCreateForm = false; resetCreateForm(); }}>Cancel</button>
                <button type="button" class="btn btn-sm" disabled={creatingDoc} onclick={() => submitNewDoc(false)}>Create</button>
                <button type="button" class="btn btn-primary btn-sm" disabled={creatingDoc} onclick={() => submitNewDoc(true)}>Create &amp; open</button>
              </div>
            </div>
          {/if}

          {#if docMsg}
            <p class="auth-status" class:is-error={docMsgKind === 'is-error'} class:is-ok={docMsgKind === 'is-ok'}>{docMsg}</p>
          {/if}

          <div class="admin-list">
            {#if docsFailed}
              <p class="auth-status is-error">Could not load the document list.</p>
            {:else if docs === null}
              <p class="auth-muted">Loading documents…</p>
            {:else if filteredDocs.length === 0}
              <p class="auth-muted">No documents match this filter.</p>
            {:else}
              {#each filteredDocs as doc (doc.id)}
                <div class="admin-row admin-doc-row">
                  <div class="admin-doc-head">
                    <div class="admin-doc-meta">
                      <button
                        type="button"
                        class="admin-doc-link"
                        onclick={() => { if (onNavigate) onNavigate(doc.id); }}
                      >{doc.title}</button>
                      <code class="admin-doc-id">{doc.id}</code>
                    </div>
                    <div class="admin-doc-actions">
                      {#if !docsReadOnly}
                        <button type="button" class="btn btn-sm" onclick={() => openPermEditor(doc)}>
                          {editingDocId === doc.id ? 'Close' : 'Permissions'}
                        </button>
                        <button type="button" class="btn btn-danger btn-sm" onclick={() => handleDeleteDoc(doc)}>Delete</button>
                      {/if}
                    </div>
                  </div>

                  <div class="admin-doc-badges">
                    {#if !isDocRestricted(doc)}
                      <span class="auth-badge">All signed-in users</span>
                    {:else}
                      {#if doc.effective.hidden}
                        <span class="auth-badge is-warn">Hidden</span>
                      {/if}
                      {#if isAdminsOnlyEff(doc)}
                        <span class="auth-badge is-warn">Admins only</span>
                      {:else}
                        {#if cleanList(doc.effective.read).length || cleanList(doc.effective.readUsers).length}
                          <span class="admin-acl-label">Read:</span>
                          {#each cleanList(doc.effective.read) as g (g)}
                            <GroupChip name={g} small />
                          {/each}
                          {#each cleanList(doc.effective.readUsers) as u (u)}
                            <span class="admin-user-chip">@{u}</span>
                          {/each}
                        {/if}
                      {/if}
                      {#if cleanList(doc.effective.write).length || cleanList(doc.effective.writeUsers).length}
                        <span class="admin-acl-label">Write:</span>
                        {#each cleanList(doc.effective.write) as g (g)}
                          <GroupChip name={g} small />
                        {/each}
                        {#each cleanList(doc.effective.writeUsers) as u (u)}
                          <span class="admin-user-chip">@{u}</span>
                        {/each}
                      {/if}
                      {#if doc.effective.inheritedFrom.length}
                        <span class="auth-muted">Inherited from {doc.effective.inheritedFrom.join(', ')}</span>
                      {/if}
                    {/if}
                  </div>

                  {#if editingDocId === doc.id}
                    <div class="admin-perm-editor">
                      <div class="admin-preset-bar">
                        <span class="auth-muted">Quick presets:</span>
                        <button type="button" class="btn btn-sm" onclick={() => applyEditPreset('unrestricted')}>All signed-in</button>
                        <button type="button" class="btn btn-sm" onclick={() => applyEditPreset('admins_only')}>Admins only (hidden)</button>
                      </div>

                      <label class="admin-flag">
                        <input type="checkbox" bind:checked={editAdminsOnly} />
                        Restrict to administrators only
                      </label>

                      {#if !editAdminsOnly}
                        <div class="admin-perm-grid">
                          <div class="admin-perm-col">
                            <p class="auth-label">Who can read — Groups</p>
                            <div class="admin-groups">
                              {#each uniqueBy(allGroups, g => g.name) as spec (spec.name)}
                                <label class="admin-group">
                                  <input
                                    type="checkbox"
                                    checked={editReadGroups.includes(spec.name)}
                                    onchange={ev => { editReadGroups = toggleItem(editReadGroups, spec.name, ev.currentTarget.checked); }}
                                  /><GroupChip name={spec.name} small />
                                </label>
                              {/each}
                            </div>
                            <p class="auth-label">Who can read — Specific users</p>
                            <div class="admin-user-picks">
                              {#each uniqueBy(nonAdminUsers, u => u.username) as u (u.username)}
                                <label class="admin-group">
                                  <input
                                    type="checkbox"
                                    checked={editReadUsers.includes(u.username.toLowerCase())}
                                    onchange={ev => { editReadUsers = toggleItem(editReadUsers, u.username.toLowerCase(), ev.currentTarget.checked); }}
                                  /><code>@{u.username}</code>
                                </label>
                              {:else}
                                <span class="auth-muted">No non-admin accounts yet. Administrators always have full access.</span>
                              {/each}
                            </div>
                          </div>

                          <div class="admin-perm-col">
                            <p class="auth-label">Who can edit — Groups</p>
                            <div class="admin-groups">
                              {#each uniqueBy(allGroups, g => g.name) as spec (spec.name)}
                                <label class="admin-group">
                                  <input
                                    type="checkbox"
                                    checked={editWriteGroups.includes(spec.name)}
                                    onchange={ev => { editWriteGroups = toggleItem(editWriteGroups, spec.name, ev.currentTarget.checked); }}
                                  /><GroupChip name={spec.name} small />
                                </label>
                              {/each}
                            </div>
                            <p class="auth-label">Who can edit — Specific users</p>
                            <div class="admin-user-picks">
                              {#each uniqueBy(nonAdminUsers, u => u.username) as u (u.username)}
                                <label class="admin-group">
                                  <input
                                    type="checkbox"
                                    checked={editWriteUsers.includes(u.username.toLowerCase())}
                                    onchange={ev => { editWriteUsers = toggleItem(editWriteUsers, u.username.toLowerCase(), ev.currentTarget.checked); }}
                                  /><code>@{u.username}</code>
                                </label>
                              {:else}
                                <span class="auth-muted">Leave empty to use default editor groups.</span>
                              {/each}
                            </div>
                          </div>
                        </div>
                      {/if}

                      <label class="admin-flag admin-hide-toggle">
                        <input type="checkbox" bind:checked={editHidden} />
                        Hide completely (omit from tree, search, and map for users without read access)
                      </label>
                      <p class="auth-hint">Administrators always retain full read/write access. Leave Read groups &amp; users empty to allow all signed-in users.</p>

                      <div class="auth-actions">
                        <button type="button" class="btn btn-sm" onclick={() => { editingDocId = null; }}>Cancel</button>
                        <button type="button" class="btn btn-primary btn-sm" disabled={savingAcl} onclick={() => savePermissions(doc.id)}>
                          {savingAcl ? 'Saving…' : 'Save permissions'}
                        </button>
                      </div>
                    </div>
                  {/if}
                </div>
              {/each}
            {/if}
          </div>
        </div>
      {:else if activeTab === 'accounts'}
        <div class="auth-panel-body">
          <p class="auth-sub">Groups are declared in config.json; here you choose who is in them. Changing a group or disabling an account signs that person out immediately.</p>
          <div class="admin-list">
            {#if usersFailed}
              <p class="auth-status is-error">Could not load the account list.</p>
            {:else if users === null}
              <p class="auth-muted">Loading…</p>
            {:else}
              {#each uniqueBy(users, user => user.username) as user (user.username)}
                <UserRow
                  {user}
                  groups={allGroups}
                  onUpdate={patch => applyUserChange(adminUser('update', { username: user.username, ...patch }))}
                  onResetTotp={() => applyUserChange(adminUser('reset-totp', { username: user.username }))}
                  onDelete={() => applyUserChange(adminUser('delete', { username: user.username }))}
                />
              {/each}
            {/if}
          </div>
          <p class="auth-status" class:is-error={userMsgKind === 'is-error'} class:is-ok={userMsgKind === 'is-ok'}>{userMsg}</p>
          <div class="auth-actions">
            <button type="button" class="btn" onclick={() => onAddAccount(() => { refreshUsers(); refreshDocs(); })}>Add an account…</button>
          </div>
        </div>
      {:else}
        <div class="auth-panel-body">
          <p class="auth-sub">Deleted documents are moved to recoverable trash rather than permanently erased.</p>
          {#if trashMsg}
            <p class="auth-status" class:is-error={trashMsgKind === 'is-error'} class:is-ok={trashMsgKind === 'is-ok'}>{trashMsg}</p>
          {/if}
          <div class="admin-list">
            {#if trashItems === null}
              <p class="auth-muted">Loading trash…</p>
            {:else if trashItems.length === 0}
              <p class="auth-muted">Trash is empty.</p>
            {:else}
              {#each trashItems as item (item.trashId)}
                <div class="admin-row">
                  <div class="admin-doc-head">
                    <div class="admin-doc-meta">
                      <strong>{item.id}</strong>
                      <span class="auth-muted">Deleted {item.deletedAt.slice(0, 19).replace('T', ' ')} UTC by @{item.deletedBy}</span>
                    </div>
                    <button
                      type="button"
                      class="btn btn-sm"
                      disabled={restoringId === item.trashId}
                      onclick={() => handleRestore(item)}
                    >{restoringId === item.trashId ? 'Restoring…' : 'Restore'}</button>
                  </div>
                </div>
              {/each}
            {/if}
          </div>
        </div>
      {/if}
    </div>
  {/snippet}
  {#snippet bar()}
    <button type="button" class="btn btn-primary" onclick={onClose}>Done</button>
  {/snippet}
</Modal>
