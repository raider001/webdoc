<!--
  Dedicated full-page Admin Console view (#/admin/<tab>):
    - Projects & Domains (Create/manage projects, Project / Source / Folder ACLs + Domain Admin delegation)
    - Documents & Permissions (Browse docs across projects, edit ACLs, create/delete docs)
    - Groups (Dynamic group CRUD, hex color swatches, member assignment, built-in read-only guest)
    - Accounts (Global Admin only: create/disable/reset/delete users & assign groups)
    - Trash (Restore soft-deleted documents within admin scope)
-->
<script lang="ts">
  import { untrack } from 'svelte';
  import {
    listUsers, adminUser, listAdminDocs, listAdminGroups, listAdminDomains,
    listTrash, restoreTrash, formatDomainScope,
  } from '/js/auth.js';
  import type {
    UsersResponse, AdminDocsResponse, AdminGroupsResponse, AdminDomainsResponse, TrashItem,
  } from '/js/auth.js';
  import { uniqueBy } from '/js/lists.js';
  import { authView } from './stores/auth.svelte.js';
  import AdminDomainsTab from './AdminDomainsTab.svelte';
  import AdminDocsTab from './AdminDocsTab.svelte';
  import AdminGroupsTab from './AdminGroupsTab.svelte';
  import UserRow from './UserRow.svelte';

  type AdminTab = 'domains' | 'docs' | 'groups' | 'accounts' | 'trash';

  type Props = {
    onClose: () => void;
    onAddAccount: (onCreated: () => void) => void;
    initialTab?: AdminTab;
    onNavigate?: (id: string) => void;
    onDocsChanged?: () => void;
    onAuthChanged?: () => void;
    onProjectsChanged?: () => void;
    onTabChange?: (tab: AdminTab) => void;
  };

  let {
    onClose,
    onAddAccount,
    initialTab = 'domains',
    onNavigate,
    onDocsChanged,
    onAuthChanged,
    onProjectsChanged,
    onTabChange,
  }: Props = $props();

  const isGlobalAdmin = $derived(!!authView.user?.admin);
  const isDomainAdmin = $derived(!!authView.user?.domainAdmin && !isGlobalAdmin);
  const adminDomains = $derived(authView.user?.adminDomains || []);

  let tab: AdminTab = $state(
    untrack(() => (initialTab === 'accounts' && !authView.user?.admin ? 'domains' : initialTab))
  );
  let selectedProject = $state('');

  function selectTab(next: AdminTab): void {
    tab = next;
    onTabChange?.(next);
  }

  $effect(() => {
    if (!isGlobalAdmin && tab === 'accounts') {
      tab = 'domains';
    }
  });

  // Tab datasets
  let domainsData: AdminDomainsResponse | null = $state(null);
  let domainsFailed = $state(false);
  let docsData: AdminDocsResponse | null = $state(null);
  let docsFailed = $state(false);
  let groupsData: AdminGroupsResponse | null = $state(null);
  let groupsFailed = $state(false);
  let usersData: UsersResponse | null = $state(null);
  let usersFailed = $state(false);
  let userQuery = $state('');
  let accountsMsg = $state('');
  let accountsMsgKind: '' | 'is-error' | 'is-ok' = $state('');

  // Trash state
  let trashSource = $state('');
  let trashItems: TrashItem[] = $state([]);
  let trashLoading = $state(false);
  let trashError = $state('');
  let trashMsg = $state('');
  let trashMsgKind: '' | 'is-error' | 'is-ok' = $state('');

  async function loadDomains(): Promise<void> {
    domainsFailed = false;
    const d = await listAdminDomains();
    if (!d) {
      domainsFailed = true;
      return;
    }
    domainsData = d;
    if (!selectedProject && d.projects.length) {
      selectedProject = d.projects[0].name;
    }
  }

  async function loadDocs(proj = selectedProject): Promise<void> {
    docsFailed = false;
    const d = await listAdminDocs(proj || undefined);
    if (!d) {
      docsFailed = true;
      return;
    }
    if (!proj && d.projects?.length && d.project && !d.projects.some(p => p.name === d.project)) {
      selectedProject = d.projects[0].name;
      await loadDocs(selectedProject);
      return;
    }
    docsData = d;
    if (!selectedProject && d.project) {
      selectedProject = d.project;
    }
  }

  async function loadGroups(): Promise<void> {
    groupsFailed = false;
    const g = await listAdminGroups();
    if (!g) {
      groupsFailed = true;
      return;
    }
    groupsData = g;
  }

  async function loadUsers(): Promise<void> {
    if (!isGlobalAdmin) return;
    usersFailed = false;
    const u = await listUsers();
    if (!u) {
      usersFailed = true;
      return;
    }
    usersData = u;
  }

  const trashSources = $derived.by(() => {
    if (!docsData || docsData.readOnly) return [];
    return docsData.sources.filter(s => !s.readOnly);
  });

  $effect(() => {
    if (!trashSources.length) {
      trashSource = '';
      return;
    }
    if (!trashSources.some(s => s.name === trashSource)) {
      trashSource = trashSources[0].name;
    }
  });

  async function loadTrash(src = trashSource): Promise<void> {
    if (!src) {
      trashItems = [];
      return;
    }
    trashLoading = true;
    trashError = '';
    try {
      trashItems = await listTrash(src, selectedProject || undefined);
    } catch {
      trashItems = [];
      trashError = 'Could not load trash for this source.';
    } finally {
      trashLoading = false;
    }
  }

  // Initial load on open
  let initialized = false;
  $effect(() => {
    if (initialized) return;
    initialized = true;
    void loadDomains();
    void loadDocs();
    void loadGroups();
    if (isGlobalAdmin) void loadUsers();
  });

  // Refresh trash when opening Trash tab or switching project/source
  $effect(() => {
    if (tab === 'trash' && trashSource) {
      void loadTrash(trashSource);
    }
  });

  async function handleProjectChange(project: string): Promise<void> {
    selectedProject = project;
    await loadDocs(project);
    if (tab === 'trash' && trashSource) {
      await loadTrash(trashSource);
    }
  }

  async function handleDomainsChanged(): Promise<void> {
    await Promise.all([loadDomains(), loadDocs(), loadGroups()]);
    onAuthChanged?.();
    onDocsChanged?.();
  }

  async function handleProjectsChanged(): Promise<void> {
    await loadDomains();
    if (domainsData && selectedProject && !domainsData.projects.some(p => p.name === selectedProject)) {
      selectedProject = domainsData.projects[0]?.name || '';
    }
    await Promise.all([loadDocs(), loadGroups()]);
    onProjectsChanged?.();
    onAuthChanged?.();
    onDocsChanged?.();
  }

  async function handleDocsChanged(): Promise<void> {
    await Promise.all([loadDocs(), loadDomains()]);
    if (tab === 'trash' && trashSource) await loadTrash(trashSource);
    onDocsChanged?.();
  }

  async function handleGroupsChanged(): Promise<void> {
    await Promise.all([
      loadGroups(),
      loadDocs(),
      loadDomains(),
      ...(isGlobalAdmin ? [loadUsers()] : []),
    ]);
    onAuthChanged?.();
    onDocsChanged?.();
  }

  async function handleUsersChanged(): Promise<void> {
    await Promise.all([
      loadUsers(),
      loadDomains(),
      loadGroups(),
      loadDocs(),
    ]);
    onAuthChanged?.();
  }

  async function handleUserUpdate(username: string, patch: Record<string, unknown>): Promise<void> {
    accountsMsg = '';
    const r = await adminUser('update', { username, ...patch });
    if (!r.ok) {
      accountsMsgKind = 'is-error';
      accountsMsg = r.error || 'Could not update account.';
      return;
    }
    accountsMsgKind = 'is-ok';
    accountsMsg = 'Updated account settings.';
    await handleUsersChanged();
  }

  async function handleUserResetTotp(username: string): Promise<void> {
    accountsMsg = '';
    const r = await adminUser('reset-totp', { username });
    if (!r.ok) {
      accountsMsgKind = 'is-error';
      accountsMsg = r.error || 'Could not reset 2FA.';
      return;
    }
    accountsMsgKind = 'is-ok';
    accountsMsg = 'Reset 2FA for @' + username + '.';
    await handleUsersChanged();
  }

  async function handleUserDelete(username: string): Promise<void> {
    accountsMsg = '';
    const r = await adminUser('delete', { username });
    if (!r.ok) {
      accountsMsgKind = 'is-error';
      accountsMsg = r.error || 'Could not delete account.';
      return;
    }
    accountsMsgKind = 'is-ok';
    accountsMsg = 'Deleted @' + username + '.';
    await handleUsersChanged();
  }

  async function doRestore(item: TrashItem): Promise<void> {
    if (!trashSource || trashLoading) return;
    trashLoading = true;
    trashMsg = '';
    const r = await restoreTrash(trashSource, item.trashId, selectedProject || undefined);
    trashLoading = false;
    if (!r.ok) {
      trashMsgKind = 'is-error';
      trashMsg = r.error || 'Could not restore document.';
      return;
    }
    trashMsgKind = 'is-ok';
    trashMsg = 'Restored ' + (r.id || item.rel) + '.';
    await Promise.all([loadTrash(trashSource), loadDocs()]);
    onDocsChanged?.();
  }

  const filteredUsers = $derived.by(() => {
    if (!usersData) return [];
    const q = userQuery.trim().toLowerCase();
    return uniqueBy(usersData.users, u => u.username.toLowerCase()).filter(u => {
      if (!q) return true;
      return u.username.toLowerCase().includes(q)
        || (u.displayName || '').toLowerCase().includes(q)
        || u.groups.some(g => g.toLowerCase().includes(q));
    });
  });

  function formatDate(iso: string): string {
    if (!iso) return '';
    try {
      return new Date(iso).toLocaleString();
    } catch {
      return iso;
    }
  }
</script>

<section class="admin-page" aria-label="Admin Console">
  <header class="admin-page-head">
    <div class="admin-page-title-block">
      <div class="admin-page-title-row">
        <h1 class="admin-page-title">Admin Console</h1>
        {#if isGlobalAdmin}
          <span class="auth-badge is-ok">Global Admin</span>
        {:else if isDomainAdmin}
          <span class="auth-badge is-warn">Domain Admin</span>
        {/if}
      </div>
      {#if isGlobalAdmin}
        <p class="auth-muted admin-page-sub">Manage projects, public guest access, domain permissions, documents, groups, and user accounts.</p>
      {:else if isDomainAdmin}
        <div class="admin-header-scopes">
          {#each adminDomains.slice(0, 6) as sc (sc.type + ':' + sc.project + ':' + (sc.source || '') + ':' + (sc.path || ''))}
            <span class="admin-scope-pill">{formatDomainScope(sc)}</span>
          {/each}
          {#if adminDomains.length > 6}
            <span class="auth-muted">+{adminDomains.length - 6} more</span>
          {/if}
        </div>
      {/if}
    </div>
    <div class="admin-page-head-actions">
      <button type="button" class="btn btn-sm" onclick={onClose}>← Back to docs</button>
    </div>
  </header>

  <div class="admin-page-shell">
    <div class="admin-sidebar" role="tablist" aria-label="Admin Console sections">
      <button
        type="button"
        role="tab"
        aria-selected={tab === 'domains'}
        class="admin-nav-btn"
        class:is-active={tab === 'domains'}
        onclick={() => selectTab('domains')}
      >
        <span>Projects &amp; Domains</span>
        {#if domainsData}
          <span class="admin-tab-count">{domainsData.projects.length}</span>
        {/if}
      </button>

      <button
        type="button"
        role="tab"
        aria-selected={tab === 'docs'}
        class="admin-nav-btn"
        class:is-active={tab === 'docs'}
        onclick={() => selectTab('docs')}
      >
        <span>Documents &amp; Permissions</span>
        {#if docsData}
          <span class="admin-tab-count">{docsData.docs.length}</span>
        {/if}
      </button>

      <button
        type="button"
        role="tab"
        aria-selected={tab === 'groups'}
        class="admin-nav-btn"
        class:is-active={tab === 'groups'}
        onclick={() => selectTab('groups')}
      >
        <span>Groups</span>
        {#if groupsData}
          <span class="admin-tab-count">{groupsData.groups.length}</span>
        {/if}
      </button>

      {#if isGlobalAdmin}
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'accounts'}
          class="admin-nav-btn"
          class:is-active={tab === 'accounts'}
          onclick={() => selectTab('accounts')}
        >
          <span>Accounts</span>
          {#if usersData}
            <span class="admin-tab-count">{usersData.users.length}</span>
          {/if}
        </button>
      {/if}

      <button
        type="button"
        role="tab"
        aria-selected={tab === 'trash'}
        class="admin-nav-btn"
        class:is-active={tab === 'trash'}
        onclick={() => selectTab('trash')}
      >
        <span>Trash</span>
      </button>
    </div>

    <div class="admin-main" role="tabpanel">
      {#if tab === 'domains'}
        <AdminDomainsTab
          data={domainsData}
          failed={domainsFailed}
          onChanged={handleDomainsChanged}
          onProjectsChanged={handleProjectsChanged}
        />

      {:else if tab === 'docs'}
      <AdminDocsTab
        data={docsData}
        {domainsData}
        failed={docsFailed}
        {selectedProject}
        onProjectChange={handleProjectChange}
        onChanged={handleDocsChanged}
        {onNavigate}
        {onClose}
      />

    {:else if tab === 'groups'}
      <AdminGroupsTab
        data={groupsData}
        failed={groupsFailed}
        onChanged={handleGroupsChanged}
      />

    {:else if tab === 'accounts' && isGlobalAdmin}
      <div class="auth-panel-body admin-docs-body">
        <div class="admin-toolbar">
          <input
            type="search"
            class="admin-search"
            placeholder="Filter accounts by name, username, group…"
            aria-label="Filter accounts"
            bind:value={userQuery}
          />
          <button
            type="button"
            class="btn btn-primary btn-sm"
            onclick={() => onAddAccount(() => { void handleUsersChanged(); })}
          >+ Add account</button>
        </div>

        {#if accountsMsg}
          <p class="auth-status" class:is-error={accountsMsgKind === 'is-error'} class:is-ok={accountsMsgKind === 'is-ok'} role="status">{accountsMsg}</p>
        {/if}

        {#if usersFailed}
          <p class="auth-status is-error">Could not load user accounts.</p>
        {:else if !usersData}
          <p class="auth-muted">Loading accounts…</p>
        {:else}
          <p class="admin-stats">
            {usersData.users.length} account{usersData.users.length === 1 ? '' : 's'}
            · {usersData.users.filter(u => u.admin).length} global admin
            · {usersData.users.filter(u => u.adminDomains && u.adminDomains.length).length} domain admin
          </p>
          <div class="admin-list">
            {#each filteredUsers as user (user.username)}
              <UserRow
                {user}
                groups={usersData.groups}
                onUpdate={patch => handleUserUpdate(user.username, patch)}
                onResetTotp={() => handleUserResetTotp(user.username)}
                onDelete={() => handleUserDelete(user.username)}
              />
            {:else}
              <p class="auth-muted">No accounts match your filter.</p>
            {/each}
          </div>
        {/if}
      </div>

    {:else if tab === 'trash'}
      <div class="auth-panel-body admin-docs-body">
        <div class="admin-toolbar">
          {#if docsData?.projects && docsData.projects.length > 1}
            <select
              class="admin-select"
              aria-label="Trash project"
              value={selectedProject || docsData.project || ''}
              onchange={ev => handleProjectChange(ev.currentTarget.value)}
            >
              {#each docsData.projects as p (p.name)}
                <option value={p.name}>Project: {p.title || p.name}</option>
              {/each}
            </select>
          {/if}

          <select
            class="admin-select"
            aria-label="Trash source"
            bind:value={trashSource}
            onchange={() => loadTrash(trashSource)}
          >
            {#each trashSources as s (s.name)}
              <option value={s.name}>{s.name}</option>
            {:else}
              <option value="">No writable sources</option>
            {/each}
          </select>

          <button
            type="button"
            class="btn btn-sm"
            disabled={!trashSource || trashLoading}
            onclick={() => loadTrash(trashSource)}
          >{trashLoading ? 'Loading…' : 'Refresh trash'}</button>
        </div>

        {#if trashMsg}
          <p class="auth-status" class:is-error={trashMsgKind === 'is-error'} class:is-ok={trashMsgKind === 'is-ok'} role="status">{trashMsg}</p>
        {/if}

        {#if trashError}
          <p class="auth-status is-error">{trashError}</p>
        {:else if trashLoading}
          <p class="auth-muted">Loading deleted documents…</p>
        {:else if !trashSource}
          <p class="auth-muted">No writable sources available in your scope.</p>
        {:else if !trashItems.length}
          <p class="auth-muted">Trash is empty for <code>{trashSource}</code>.</p>
        {:else}
          <div class="admin-list">
            {#each trashItems as item (item.trashId)}
              <div class="admin-row">
                <div class="admin-doc-head">
                  <div class="admin-doc-meta">
                    <span class="admin-doc-title">{item.rel || item.id}</span>
                    <code class="admin-doc-id">{item.source || trashSource}/{item.rel}</code>
                  </div>
                  <div class="admin-doc-actions">
                    <button
                      type="button"
                      class="btn btn-primary btn-sm"
                      disabled={trashLoading}
                      onclick={() => doRestore(item)}
                    >Restore</button>
                  </div>
                </div>
                <div class="admin-doc-badges">
                  {#if item.deletedAt}
                    <span class="auth-muted">Deleted {formatDate(item.deletedAt)}</span>
                  {/if}
                  {#if item.deletedBy}
                    <span class="auth-muted">by @{item.deletedBy}</span>
                  {/if}
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}
    </div>
  </div>
</section>
