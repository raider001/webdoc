<!--
  Projects & Domains Tab:
    - View and edit Project-level, Source-level, and Folder-level access policies.
    - Delegate or revoke Project / Source / Folder Domain Admins (Global Admins only).
    - Create new Folder Domain policies under any manageable Source.
-->
<script lang="ts">
  import {
    updateDomainAccess, updateDomainAdmins,
    createAdminProject, updateAdminProject, deleteAdminProject,
  } from '/js/auth.js';
  import type {
    AdminDomainsResponse, AdminDomainPolicy, AdminDomainSourceNode, AdminDomainProjectNode,
    DomainScope, DeclaredAccess,
  } from '/js/auth.js';
  import { uniqueBy } from '/js/lists.js';
  import AccessBadges from './AccessBadges.svelte';
  import AccessEditor from './AccessEditor.svelte';

  type Props = {
    data: AdminDomainsResponse | null;
    failed?: boolean;
    onChanged: () => Promise<void> | void;
    onProjectsChanged?: () => Promise<void> | void;
  };

  let { data, failed = false, onChanged, onProjectsChanged }: Props = $props();
  const uid = $props.id();

  let filterQuery = $state('');
  let msg = $state('');
  let msgKind: '' | 'is-error' | 'is-ok' = $state('');
  let saving = $state(false);

  let editingPermKey: string | null = $state(null);
  let editingAdminsKey: string | null = $state(null);
  let draftAdmins: string[] = $state([]);
  let adminUserFilter = $state('');

  // Create project form state (Global Admin only)
  let showNewProject = $state(false);
  let newProjTitle = $state('');
  let newProjSlug = $state('');
  let newProjSlugTouched = $state(false);
  let newProjComponent = $state('');
  let newProjCompTouched = $state(false);
  let newProjDesc = $state('');

  // Edit / delete dynamic project state
  let editingProjName: string | null = $state(null);
  let editProjTitle = $state('');
  let editProjDesc = $state('');
  let deletingProjName: string | null = $state(null);
  let deleteConfirmText = $state('');

  // New folder domain form
  let showNewFolder = $state(false);
  let newFolderSource = $state('');
  let newFolderPath = $state('');

  function slugify(text: string): string {
    return text.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 48);
  }

  function deriveComp(slug: string): string {
    return slug.replace(/[^a-zA-Z0-9]+/g, '').toUpperCase().slice(0, 8) || 'DOC';
  }

  function onNewProjTitleInput(val: string): void {
    newProjTitle = val;
    if (!newProjSlugTouched) {
      newProjSlug = slugify(val);
      if (!newProjCompTouched) newProjComponent = deriveComp(newProjSlug);
    }
  }

  function resetNewProject(): void {
    newProjTitle = '';
    newProjSlug = '';
    newProjSlugTouched = false;
    newProjComponent = '';
    newProjCompTouched = false;
    newProjDesc = '';
  }

  async function submitCreateProject(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    if (saving) return;
    const title = newProjTitle.trim();
    const name = (newProjSlug.trim() || slugify(title));
    if (!title || !name) {
      msgKind = 'is-error';
      msg = 'Enter a project title and valid slug (letters, numbers, hyphens or underscores).';
      return;
    }
    saving = true;
    msg = '';
    const r = await createAdminProject({
      name,
      title,
      description: newProjDesc.trim(),
      component: newProjComponent.trim() || undefined,
    });
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not create project.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Created private project "' + title + '" (' + name + '). Use Permissions below to grant group or guest read access.';
    resetNewProject();
    showNewProject = false;
    if (onProjectsChanged) await onProjectsChanged();
    else await onChanged();
  }

  function openEditProject(proj: AdminDomainProjectNode): void {
    editingPermKey = null;
    editingAdminsKey = null;
    deletingProjName = null;
    if (editingProjName === proj.name) {
      editingProjName = null;
      return;
    }
    editingProjName = proj.name;
    editProjTitle = proj.title;
    editProjDesc = proj.description || '';
  }

  async function submitEditProject(ev: SubmitEvent, name: string): Promise<void> {
    ev.preventDefault();
    if (saving) return;
    saving = true;
    msg = '';
    const r = await updateAdminProject({
      name,
      title: editProjTitle.trim(),
      description: editProjDesc.trim(),
    });
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update project.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Updated project "' + name + '".';
    editingProjName = null;
    if (onProjectsChanged) await onProjectsChanged();
    else await onChanged();
  }

  function openDeleteProject(proj: AdminDomainProjectNode): void {
    editingPermKey = null;
    editingAdminsKey = null;
    editingProjName = null;
    deletingProjName = deletingProjName === proj.name ? null : proj.name;
    deleteConfirmText = '';
  }

  async function confirmDeleteProject(name: string): Promise<void> {
    if (saving) return;
    saving = true;
    msg = '';
    const r = await deleteAdminProject(name, deleteConfirmText.trim());
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not delete project.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Archived and removed project "' + name + '".';
    deletingProjName = null;
    deleteConfirmText = '';
    if (onProjectsChanged) await onProjectsChanged();
    else await onChanged();
  }

  function openProjectUrl(proj: AdminDomainProjectNode): void {
    const target = '/?project=' + encodeURIComponent(proj.name) + (proj.defaultDoc ? '#/' + proj.defaultDoc : '');
    window.location.assign(target);
  }

  const allSources = $derived.by(() => {
    if (!data) return [] as { project: string; source: AdminDomainSourceNode }[];
    const list: { project: string; source: AdminDomainSourceNode }[] = [];
    for (const p of data.projects) {
      for (const s of p.sources) {
        if (s.canCreateFolder) list.push({ project: p.name, source: s });
      }
    }
    return list;
  });

  $effect(() => {
    if (!newFolderSource && allSources.length) {
      newFolderSource = allSources[0].source.name;
    }
  });

  const selectedSourceInfo = $derived(
    allSources.find(item => item.source.name === newFolderSource) || null
  );

  function openPerm(key: string): void {
    editingAdminsKey = null;
    editingPermKey = editingPermKey === key ? null : key;
  }

  function openAdmins(pol: AdminDomainPolicy): void {
    editingPermKey = null;
    if (editingAdminsKey === pol.key) {
      editingAdminsKey = null;
      return;
    }
    editingAdminsKey = pol.key;
    draftAdmins = [...(pol.admins || [])];
    adminUserFilter = '';
  }

  function startNewFolderFor(sourceName: string): void {
    newFolderSource = sourceName;
    newFolderPath = '';
    showNewFolder = true;
    editingPermKey = null;
    editingAdminsKey = null;
  }

  function toggleAdmin(username: string, checked: boolean): void {
    const u = username.toLowerCase();
    if (checked) {
      if (!draftAdmins.includes(u)) draftAdmins = [...draftAdmins, u];
    } else {
      draftAdmins = draftAdmins.filter(x => x !== u);
    }
  }

  async function saveDomainPerm(scope: DomainScope, access: DeclaredAccess | null, label: string): Promise<void> {
    if (saving) return;
    saving = true;
    msg = '';
    const r = await updateDomainAccess(scope, access);
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update domain permissions.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Saved permissions for ' + label + '.';
    editingPermKey = null;
    await onChanged();
  }

  async function saveDomainAdmins(scope: DomainScope, label: string): Promise<void> {
    if (saving) return;
    saving = true;
    msg = '';
    const r = await updateDomainAdmins(scope, draftAdmins);
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update domain admins.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Updated Domain Admins for ' + label + '.';
    editingAdminsKey = null;
    await onChanged();
  }

  async function createFolderPolicy(access: DeclaredAccess | null): Promise<void> {
    if (saving) return;
    const info = selectedSourceInfo;
    const cleanPath = newFolderPath.trim().replace(/^\/+|\/+$/g, '');
    if (!info || !cleanPath) {
      msgKind = 'is-error';
      msg = 'Select a source and enter a folder path (e.g. engineering/security).';
      return;
    }
    const rel = cleanPath.toLowerCase().startsWith((info.source.name + '/').toLowerCase())
      ? cleanPath.slice(info.source.name.length + 1)
      : cleanPath;
    if (!rel) {
      msgKind = 'is-error';
      msg = 'Enter a subfolder path inside ' + info.source.name + '.';
      return;
    }
    const scope: DomainScope = {
      type: 'folder',
      project: info.project,
      source: info.source.name,
      path: info.source.name + '/' + rel,
    };
    saving = true;
    msg = '';
    const r = await updateDomainAccess(scope, access);
    saving = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not save folder domain.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Created folder domain rule for ' + scope.path + '.';
    newFolderPath = '';
    showNewFolder = false;
    await onChanged();
  }

  const pickableAdminUsers = $derived.by(() => {
    if (!data) return [];
    const q = adminUserFilter.trim().toLowerCase();
    return uniqueBy(data.users.filter(u => !u.admin && !u.disabled), u => u.username.toLowerCase()).filter(u => {
      if (!q) return true;
      return u.username.toLowerCase().includes(q) || (u.displayName || '').toLowerCase().includes(q);
    });
  });

  function folderPoliciesFor(project: string, source: string): AdminDomainPolicy[] {
    if (!data) return [];
    const q = filterQuery.trim().toLowerCase();
    return data.folderPolicies.filter(fp => {
      if (fp.scope.project !== project || fp.scope.source !== source) return false;
      if (!q) return true;
      return (fp.scope.path || '').toLowerCase().includes(q) || fp.admins.some(a => a.includes(q));
    });
  }

  const filteredProjects = $derived.by(() => {
    if (!data) return [];
    const q = filterQuery.trim().toLowerCase();
    if (!q) return data.projects;
    return data.projects.filter(p => {
      if (p.name.toLowerCase().includes(q) || p.title.toLowerCase().includes(q)) return true;
      if (p.admins.some(a => a.includes(q))) return true;
      return p.sources.some(s =>
        s.name.toLowerCase().includes(q) ||
        s.admins.some(a => a.includes(q)) ||
        folderPoliciesFor(p.name, s.name).length > 0
      );
    });
  });
</script>

{#snippet adminPicker(pol: AdminDomainPolicy, titleLabel: string, hintText: string)}
  <div class="admin-perm-editor">
    <p class="auth-label">{titleLabel}</p>
    {#if hintText}<p class="auth-hint">{hintText}</p>{/if}
    {#if data && data.users.length > 6}
      <input type="search" class="admin-search admin-search-compact" placeholder="Filter accounts…" bind:value={adminUserFilter} />
    {/if}
    <div class="admin-user-picks">
      {#each pickableAdminUsers as u (u.username)}
        {@const uname = u.username.toLowerCase()}
        <label class="admin-group">
          <input type="checkbox" checked={draftAdmins.includes(uname)} onchange={ev => toggleAdmin(uname, ev.currentTarget.checked)} />
          <code>@{u.username}</code>
          {#if u.displayName && u.displayName !== u.username}<span class="auth-muted">({u.displayName})</span>{/if}
        </label>
      {:else}
        <span class="auth-muted">No eligible non-global-admin accounts available.</span>
      {/each}
    </div>
    <div class="auth-actions">
      <button type="button" class="btn btn-sm" onclick={() => { editingAdminsKey = null; }}>Cancel</button>
      <button type="button" class="btn btn-primary btn-sm" disabled={saving} onclick={() => saveDomainAdmins(pol.scope, titleLabel)}>
        {saving ? 'Saving…' : 'Save Domain Admins'}
      </button>
    </div>
  </div>
{/snippet}

<div class="auth-panel-body admin-docs-body">
  <div class="admin-toolbar">
    <input
      type="search"
      class="admin-search"
      placeholder="Filter projects, sources, folder domains, or @admin…"
      aria-label="Filter domains"
      bind:value={filterQuery}
    />
    {#if data?.canCreateProject}
      <button
        type="button"
        class="btn btn-primary btn-sm"
        onclick={() => { showNewProject = !showNewProject; if (showNewProject) showNewFolder = false; }}
      >{showNewProject ? 'Close form' : '+ New project'}</button>
    {/if}
    {#if data && !data.readOnly && allSources.length}
      <button
        type="button"
        class="btn btn-sm"
        onclick={() => { showNewFolder = !showNewFolder; if (showNewFolder) showNewProject = false; }}
      >{showNewFolder ? 'Close folder form' : '+ Add folder domain'}</button>
    {/if}
  </div>

  {#if showNewProject && data?.canCreateProject}
    <form class="admin-create-card" onsubmit={submitCreateProject}>
      <p class="auth-label">Create a new project</p>
      <p class="auth-hint">
        New projects start <strong>private (administrators only, hidden)</strong> with a starter overview page.
        Grant groups or <code>guest</code> (public read-only) access in the project&rsquo;s Permissions panel once ready.
      </p>
      <div class="admin-create-grid">
        <div class="modal-field">
          <label for="{uid}-proj-title">Project title</label>
          <input
            type="text"
            id="{uid}-proj-title"
            placeholder="Public Guides"
            required
            value={newProjTitle}
            oninput={ev => onNewProjTitleInput(ev.currentTarget.value)}
          />
        </div>
        <div class="modal-field">
          <label for="{uid}-proj-slug">Project slug (URL &amp; source id)</label>
          <input
            type="text"
            id="{uid}-proj-slug"
            placeholder="public-guides"
            required
            value={newProjSlug}
            oninput={ev => { newProjSlugTouched = true; newProjSlug = ev.currentTarget.value; if (!newProjCompTouched) newProjComponent = deriveComp(newProjSlug); }}
          />
        </div>
        <div class="modal-field">
          <label for="{uid}-proj-comp">Requirement prefix</label>
          <input
            type="text"
            id="{uid}-proj-comp"
            placeholder="PUB"
            value={newProjComponent}
            oninput={ev => { newProjCompTouched = true; newProjComponent = ev.currentTarget.value.toUpperCase(); }}
          />
        </div>
      </div>
      <div class="modal-field">
        <label for="{uid}-proj-desc">Description (optional)</label>
        <input
          type="text"
          id="{uid}-proj-desc"
          placeholder="Short summary shown on the project switcher…"
          bind:value={newProjDesc}
        />
      </div>
      <div class="auth-actions">
        <button type="button" class="btn btn-sm" onclick={() => { showNewProject = false; resetNewProject(); }}>Cancel</button>
        <button type="submit" class="btn btn-primary btn-sm" disabled={saving}>
          {saving ? 'Creating…' : 'Create project'}
        </button>
      </div>
    </form>
  {/if}

  {#if showNewFolder && data}
    <div class="admin-create-card">
      <p class="auth-label">New folder domain policy</p>
      <div class="admin-create-grid">
        <div class="modal-field">
          <label for="{uid}-dom-src">Source</label>
          <select id="{uid}-dom-src" bind:value={newFolderSource}>
            {#each allSources as item (item.source.name)}
              <option value={item.source.name}>{item.source.name} ({item.project})</option>
            {/each}
          </select>
        </div>
        <div class="modal-field">
          <label for="{uid}-dom-path">Folder path inside source</label>
          <input
            type="text"
            id="{uid}-dom-path"
            placeholder="engineering/security"
            bind:value={newFolderPath}
          />
        </div>
      </div>
      {#if selectedSourceInfo && selectedSourceInfo.source.scopedPrefixes.length}
        <p class="auth-hint">Your domain scope covers: {selectedSourceInfo.source.scopedPrefixes.join(', ')}</p>
      {/if}
      <AccessEditor
        declared={null}
        groups={data.groups}
        users={data.users}
        enclosing={selectedSourceInfo?.source.effective || null}
        clearLabel="Inherit parent"
        {saving}
        onSave={acc => createFolderPolicy(acc)}
        onCancel={() => { showNewFolder = false; }}
      />
    </div>
  {/if}

  {#if msg}
    <p class="auth-status" class:is-error={msgKind === 'is-error'} class:is-ok={msgKind === 'is-ok'}>{msg}</p>
  {/if}

  {#if failed}
    <p class="auth-status is-error">Could not load projects and domain policies.</p>
  {:else if !data}
    <p class="auth-muted">Loading projects &amp; domains…</p>
  {:else if filteredProjects.length === 0}
    <p class="auth-muted">No projects or domains match this filter.</p>
  {:else}
    <div class="admin-domain-list">
      {#each filteredProjects as proj (proj.key)}
        <div class="admin-domain-card">
          <div class="admin-doc-head">
            <div class="admin-doc-meta">
              <span class="admin-scope-pill">Project</span>
              <strong>{proj.title}</strong>
              <code class="admin-doc-id">{proj.name}</code>
              {#if proj.dynamic}
                <span class="auth-badge">Managed</span>
              {:else}
                <span class="auth-badge">Config</span>
              {/if}
              {#each proj.admins as adm (adm)}
                <span class="admin-user-chip is-admin-chip">@{adm}</span>
              {/each}
            </div>
            <div class="admin-doc-actions">
              <button type="button" class="btn btn-sm" onclick={() => openProjectUrl(proj)}>Open ↗</button>
              {#if proj.dynamic && data.isGlobalAdmin && !data.readOnly}
                <button type="button" class="btn btn-sm" onclick={() => openEditProject(proj)}>
                  {editingProjName === proj.name ? 'Close' : 'Edit'}
                </button>
              {/if}
              {#if proj.canEditAccess}
                <button type="button" class="btn btn-sm" onclick={() => openPerm(proj.key)}>
                  {editingPermKey === proj.key ? 'Close' : 'Permissions'}
                </button>
              {/if}
              {#if proj.canEditAdmins}
                <button type="button" class="btn btn-sm" onclick={() => openAdmins(proj)}>
                  {editingAdminsKey === proj.key ? 'Close' : 'Domain Admins'}
                </button>
              {/if}
              {#if proj.dynamic && data.isGlobalAdmin && !data.readOnly}
                <button type="button" class="btn btn-danger btn-sm" onclick={() => openDeleteProject(proj)}>Delete</button>
              {/if}
            </div>
          </div>

          {#if proj.description}
            <p class="auth-muted admin-proj-desc">{proj.description}</p>
          {/if}

          <AccessBadges effective={proj.effective} emptyLabel="Open to all signed-in users" />

          {#if editingProjName === proj.name}
            <form class="admin-perm-editor" onsubmit={ev => submitEditProject(ev, proj.name)}>
              <p class="auth-label">Edit project details</p>
              <div class="admin-create-grid">
                <div class="modal-field">
                  <label for="{uid}-ept-{proj.name}">Title</label>
                  <input type="text" id="{uid}-ept-{proj.name}" required bind:value={editProjTitle} />
                </div>
                <div class="modal-field">
                  <label for="{uid}-epd-{proj.name}">Description</label>
                  <input type="text" id="{uid}-epd-{proj.name}" bind:value={editProjDesc} />
                </div>
              </div>
              <div class="auth-actions">
                <button type="button" class="btn btn-sm" onclick={() => { editingProjName = null; }}>Cancel</button>
                <button type="submit" class="btn btn-primary btn-sm" disabled={saving}>
                  {saving ? 'Saving…' : 'Save project'}
                </button>
              </div>
            </form>
          {/if}

          {#if deletingProjName === proj.name}
            <div class="admin-perm-editor">
              <p class="auth-label">Archive &amp; remove project <code>{proj.name}</code></p>
              <p class="auth-hint">Files are moved into <code>.webdoc-deleted-projects</code> on disk and its domain policies are cleared. Type <code>{proj.name}</code> to confirm.</p>
              <div class="admin-toolbar">
                <input
                  type="text"
                  class="admin-search admin-search-compact"
                  placeholder={proj.name}
                  aria-label="Confirm project slug"
                  bind:value={deleteConfirmText}
                />
                <button type="button" class="btn btn-sm" onclick={() => { deletingProjName = null; }}>Cancel</button>
                <button
                  type="button"
                  class="btn btn-danger btn-sm"
                  disabled={saving || deleteConfirmText.trim() !== proj.name}
                  onclick={() => confirmDeleteProject(proj.name)}
                >{saving ? 'Removing…' : 'Confirm delete'}</button>
              </div>
            </div>
          {/if}

          {#if editingPermKey === proj.key}
            <AccessEditor
              declared={proj.declared}
              groups={data.groups}
              users={data.users}
              enclosing={proj.enclosing}
              clearLabel="No project restriction"
              {saving}
              onSave={acc => saveDomainPerm(proj.scope, acc, 'Project ' + proj.name)}
              onCancel={() => { editingPermKey = null; }}
            />
          {/if}

          {#if editingAdminsKey === proj.key}
            {@render adminPicker(proj, 'Delegate Project Admins for ' + proj.name, 'Project Admins can create/edit/delete documents, edit permissions, manage domain-owned groups, and restore trash across all sources in ' + proj.name + '.')}
          {/if}

          <div class="admin-domain-children">
            {#each proj.sources as src (src.key)}
              <div class="admin-domain-child">
                <div class="admin-doc-head">
                  <div class="admin-doc-meta">
                    <span class="admin-scope-pill is-source">Source</span>
                    <strong>{src.name}</strong>
                    {#if src.component}<code class="admin-doc-id">{src.component}</code>{/if}
                    {#if src.readOnly}<span class="auth-badge is-warn">Read-only</span>{/if}
                    {#each src.admins as adm (adm)}
                      <span class="admin-user-chip is-admin-chip">@{adm}</span>
                    {/each}
                  </div>
                  <div class="admin-doc-actions">
                    {#if src.canCreateFolder}
                      <button type="button" class="btn btn-sm" onclick={() => startNewFolderFor(src.name)}>+ Folder rule</button>
                    {/if}
                    {#if src.canEditAccess}
                      <button type="button" class="btn btn-sm" onclick={() => openPerm(src.key)}>
                        {editingPermKey === src.key ? 'Close' : 'Permissions'}
                      </button>
                    {/if}
                    {#if src.canEditAdmins}
                      <button type="button" class="btn btn-sm" onclick={() => openAdmins(src)}>
                        {editingAdminsKey === src.key ? 'Close' : 'Domain Admins'}
                      </button>
                    {/if}
                  </div>
                </div>

                <AccessBadges effective={src.effective} emptyLabel="Inherits project" />

                {#if editingPermKey === src.key}
                  <AccessEditor
                    declared={src.declared}
                    groups={data.groups}
                    users={data.users}
                    enclosing={src.enclosing}
                    clearLabel="Inherit project"
                    {saving}
                    onSave={acc => saveDomainPerm(src.scope, acc, 'Source ' + src.name)}
                    onCancel={() => { editingPermKey = null; }}
                  />
                {/if}

                {#if editingAdminsKey === src.key}
                  {@render adminPicker(src, 'Delegate Source Admins for ' + src.name, '')}
                {/if}

                {#each folderPoliciesFor(proj.name, src.name) as fp (fp.key)}
                  <div class="admin-domain-folder">
                    <div class="admin-doc-head">
                      <div class="admin-doc-meta">
                        <span class="admin-scope-pill is-folder">Folder</span>
                        <code>{fp.scope.path}</code>
                        {#each fp.admins as adm (adm)}
                          <span class="admin-user-chip is-admin-chip">@{adm}</span>
                        {/each}
                      </div>
                      <div class="admin-doc-actions">
                        {#if fp.canEditAccess}
                          <button type="button" class="btn btn-sm" onclick={() => openPerm(fp.key)}>
                            {editingPermKey === fp.key ? 'Close' : 'Permissions'}
                          </button>
                        {/if}
                        {#if fp.canEditAdmins}
                          <button type="button" class="btn btn-sm" onclick={() => openAdmins(fp)}>
                            {editingAdminsKey === fp.key ? 'Close' : 'Domain Admins'}
                          </button>
                        {/if}
                        {#if fp.canEditAccess && fp.declared}
                          <button
                            type="button"
                            class="btn btn-danger btn-sm"
                            disabled={saving}
                            onclick={() => saveDomainPerm(fp.scope, null, fp.scope.path || 'folder')}
                          >Clear rule</button>
                        {/if}
                      </div>
                    </div>

                    <AccessBadges effective={fp.effective} emptyLabel="Inherits parent (Admins delegated)" />

                    {#if editingPermKey === fp.key}
                      <AccessEditor
                        declared={fp.declared}
                        groups={data.groups}
                        users={data.users}
                        enclosing={fp.enclosing}
                        clearLabel="Inherit parent"
                        {saving}
                        onSave={acc => saveDomainPerm(fp.scope, acc, fp.scope.path || 'folder')}
                        onCancel={() => { editingPermKey = null; }}
                      />
                    {/if}

                    {#if editingAdminsKey === fp.key}
                      {@render adminPicker(fp, 'Delegate Folder Admins for ' + (fp.scope.path || ''), '')}
                    {/if}
                  </div>
                {/each}
              </div>
            {/each}
          </div>
        </div>
      {/each}
    </div>
  {/if}
</div>
