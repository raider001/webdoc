<!--
  Documents & Permissions Tab:
    - Browse documents across projects/sources, inspect effective & inherited ACLs.
    - Edit per-document permissions within enclosing domain bounds.
    - Create new documents and soft-delete documents to Trash.
-->
<script lang="ts">
  import {
    createAdminDoc, updateDocAccess, deleteAdminDoc,
  } from '/js/auth.js';
  import type {
    AdminDocsResponse, AdminDocRecord, AdminDocEffective, AdminDomainsResponse, DeclaredAccess,
  } from '/js/auth.js';
  import { uniqueBy } from '/js/lists.js';
  import AccessBadges from './AccessBadges.svelte';
  import AccessEditor from './AccessEditor.svelte';
  import GroupChip from './GroupChip.svelte';

  type DocFilter = 'all' | 'restricted' | 'unrestricted';
  type CreatePreset = 'default' | 'admins_only' | 'custom';

  type Props = {
    data: AdminDocsResponse | null;
    domainsData?: AdminDomainsResponse | null;
    failed?: boolean;
    selectedProject: string;
    onProjectChange: (project: string) => void;
    onChanged: () => Promise<void> | void;
    onNavigate?: (id: string) => void;
    onClose?: () => void;
  };

  let {
    data,
    domainsData = null,
    failed = false,
    selectedProject,
    onProjectChange,
    onChanged,
    onNavigate,
    onClose,
  }: Props = $props();
  const uid = $props.id();

  let query = $state('');
  let docFilter: DocFilter = $state('all');
  let sourceFilter = $state('');
  let msg = $state('');
  let msgKind: '' | 'is-error' | 'is-ok' = $state('');
  let busy = $state(false);

  // Per-doc editor & delete confirmation
  let editingId: string | null = $state(null);
  let confirmDeleteId: string | null = $state(null);

  // Create doc form
  let showCreate = $state(false);
  let newSource = $state('');
  let newPath = $state('');
  let newTitle = $state('');
  let newBody = $state('');
  let newPreset: CreatePreset = $state('default');
  let newReadGroups: string[] = $state([]);
  let newWriteGroups: string[] = $state([]);
  let newHidden = $state(false);

  const writableSources = $derived.by(() => {
    if (!data || data.readOnly) return [];
    return data.sources.filter(s => !s.readOnly);
  });

  const selectedSourceMeta = $derived(
    writableSources.find(s => s.name === newSource) || writableSources[0] || null
  );

  $effect(() => {
    if (!writableSources.length) {
      newSource = '';
      return;
    }
    if (!writableSources.some(s => s.name === newSource)) {
      newSource = writableSources[0].name;
    }
  });

  function isDocRestricted(d: AdminDocRecord): boolean {
    const e = d.effective;
    if (!e) return false;
    return !!(e.read !== null || e.write !== null || e.readUsers !== null || e.writeUsers !== null || e.hidden);
  }

  function hasAnyRestriction(e: AdminDocEffective | null | undefined): boolean {
    if (!e) return false;
    return !!(e.read !== null || e.write !== null || e.readUsers !== null || e.writeUsers !== null || e.hidden);
  }

  function normPrefix(p: string): string {
    return p.trim().replace(/\\/g, '/').replace(/^\/+|\/+$/g, '').toLowerCase();
  }

  function enclosingForDoc(source: string, docPath: string): AdminDocEffective | null {
    if (!domainsData) return null;
    const projName = data?.project || selectedProject;
    const projNode = domainsData.projects.find(p => p.name === projName) || null;
    const rel = docPath.replace(/\\/g, '/').replace(/^\/+/, '');
    const fullLower = (rel.toLowerCase().startsWith(source.toLowerCase() + '/')
      ? rel
      : source + '/' + rel).toLowerCase();

    let bestFolder: AdminDocEffective | null = null;
    let bestLen = -1;
    for (const fp of domainsData.folderPolicies) {
      if (fp.scope.project !== projName || fp.scope.source !== source) continue;
      const pref = normPrefix(fp.scope.path || '');
      if (!pref) continue;
      if (fullLower === pref || fullLower.startsWith(pref + '/')) {
        if (pref.length > bestLen) {
          bestLen = pref.length;
          bestFolder = fp.effective;
        }
      }
    }
    if (bestFolder) return hasAnyRestriction(bestFolder) ? bestFolder : null;

    if (projNode) {
      const srcNode = projNode.sources.find(s => s.name === source);
      if (srcNode && hasAnyRestriction(srcNode.effective)) return srcNode.effective;
      if (hasAnyRestriction(projNode.effective)) return projNode.effective;
    }
    return null;
  }

  const newDocEnclosing = $derived.by(() => {
    if (!selectedSourceMeta) return null;
    const raw = newPath.trim();
    const probe = raw || (selectedSourceMeta.scopedPrefixes?.[0] || '');
    return enclosingForDoc(selectedSourceMeta.name, probe);
  });

  const filteredDocs = $derived.by(() => {
    if (!data) return [];
    const q = query.trim().toLowerCase();
    return data.docs.filter(d => {
      if (sourceFilter && d.source !== sourceFilter) return false;
      const res = isDocRestricted(d);
      if (docFilter === 'restricted' && !res) return false;
      if (docFilter === 'unrestricted' && res) return false;
      if (!q) return true;
      return d.title.toLowerCase().includes(q)
        || d.id.toLowerCase().includes(q)
        || d.rel.toLowerCase().includes(q)
        || d.source.toLowerCase().includes(q);
    });
  });

  const restrictedCount = $derived(
    data ? data.docs.filter(isDocRestricted).length : 0
  );

  function canDeleteDoc(d: AdminDocRecord): boolean {
    if (!data || data.readOnly) return false;
    if (data.isGlobalAdmin) return true;
    const src = data.sources.find(s => s.name === d.source);
    return !!src && !src.readOnly;
  }

  function toggleNewGroup(list: string[], name: string, checked: boolean): string[] {
    if (checked) return list.includes(name) ? list : [...list, name];
    return list.filter(g => g !== name);
  }

  function buildNewAccess(): DeclaredAccess | undefined {
    if (newPreset === 'default') return undefined;
    if (newPreset === 'admins_only') return { adminsOnly: true, hidden: true };
    const acc: DeclaredAccess = {};
    if (newReadGroups.length) acc.read = [...newReadGroups];
    if (newWriteGroups.length) acc.write = [...newWriteGroups];
    if (newHidden) acc.hidden = true;
    return Object.keys(acc).length ? acc : undefined;
  }

  async function saveDocAcl(id: string, access: DeclaredAccess | null): Promise<void> {
    if (busy) return;
    busy = true;
    msg = '';
    const r = await updateDocAccess(id, access, selectedProject || undefined);
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not update document permissions.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Updated permissions for ' + id + '.';
    editingId = null;
    await onChanged();
  }

  async function doDeleteDoc(id: string): Promise<void> {
    if (busy) return;
    busy = true;
    msg = '';
    const r = await deleteAdminDoc(id, selectedProject || undefined);
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not move document to Trash.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Moved ' + id + ' to Trash.';
    confirmDeleteId = null;
    if (editingId === id) editingId = null;
    await onChanged();
  }

  async function submitCreate(ev: SubmitEvent): Promise<void> {
    ev.preventDefault();
    if (busy || !selectedSourceMeta) return;
    const rel = newPath.trim().replace(/^\/+/, '');
    if (!rel) {
      msgKind = 'is-error';
      msg = 'Enter a relative document path (e.g. guides/overview.md).';
      return;
    }
    busy = true;
    msg = '';
    const r = await createAdminDoc({
      source: selectedSourceMeta.name,
      path: rel,
      title: newTitle.trim() || undefined,
      body: newBody.trim() ? newBody : undefined,
      access: buildNewAccess(),
      project: selectedProject || undefined,
    });
    busy = false;
    if (!r.ok) {
      msgKind = 'is-error';
      msg = r.error || 'Could not create document.';
      return;
    }
    msgKind = 'is-ok';
    msg = 'Created ' + (r.id || rel) + '.';
    newPath = '';
    newTitle = '';
    newBody = '';
    newPreset = 'default';
    newReadGroups = [];
    newWriteGroups = [];
    newHidden = false;
    showCreate = false;
    await onChanged();
  }

  function openDoc(id: string): void {
    onNavigate?.(id);
    onClose?.();
  }
</script>

<div class="auth-panel-body admin-docs-body">
  {#if data}
    <div class="admin-toolbar">
      {#if data.projects && data.projects.length > 1}
        <select
          class="admin-select"
          aria-label="Select project"
          value={selectedProject || data.project || ''}
          onchange={ev => {
            editingId = null;
            confirmDeleteId = null;
            sourceFilter = '';
            onProjectChange(ev.currentTarget.value);
          }}
        >
          {#each data.projects as p (p.name)}
            <option value={p.name}>Project: {p.title || p.name}</option>
          {/each}
        </select>
      {/if}

      <input
        type="search"
        class="admin-search"
        placeholder="Search docs by title, path, source…"
        aria-label="Search documents"
        bind:value={query}
      />

      {#if data.sources.length > 1}
        <select class="admin-select" aria-label="Filter by source" bind:value={sourceFilter}>
          <option value="">All sources</option>
          {#each data.sources as s (s.name)}
            <option value={s.name}>{s.name}</option>
          {/each}
        </select>
      {/if}

      <div class="admin-filter-group" role="group" aria-label="Filter by access">
        <button type="button" class="btn btn-sm" class:is-active={docFilter === 'all'} onclick={() => { docFilter = 'all'; }}>All</button>
        <button type="button" class="btn btn-sm" class:is-active={docFilter === 'restricted'} onclick={() => { docFilter = 'restricted'; }}>Restricted</button>
        <button type="button" class="btn btn-sm" class:is-active={docFilter === 'unrestricted'} onclick={() => { docFilter = 'unrestricted'; }}>Unrestricted</button>
      </div>

      {#if writableSources.length}
        <button
          type="button"
          class="btn btn-primary btn-sm"
          onclick={() => { showCreate = !showCreate; editingId = null; }}
        >{showCreate ? 'Close form' : '+ New document'}</button>
      {/if}
    </div>
  {/if}

  {#if showCreate && data && selectedSourceMeta}
    <form class="admin-create-card" onsubmit={submitCreate}>
      <p class="auth-label">Create Markdown document</p>
      <div class="admin-create-grid">
        <div class="modal-field">
          <label for="{uid}-nsrc">Source</label>
          <select id="{uid}-nsrc" bind:value={newSource}>
            {#each writableSources as s (s.name)}
              <option value={s.name}>{s.name}</option>
            {/each}
          </select>
        </div>

        <div class="modal-field">
          <label for="{uid}-npath">Path (relative to source)</label>
          <input
            type="text"
            id="{uid}-npath"
            placeholder={selectedSourceMeta.scopedPrefixes?.length
              ? `${selectedSourceMeta.scopedPrefixes[0]}/new-doc.md`
              : 'folder/new-doc.md'}
            bind:value={newPath}
            required
          />
        </div>

        <div class="modal-field">
          <label for="{uid}-ntitle">Title (optional)</label>
          <input
            type="text"
            id="{uid}-ntitle"
            placeholder="Defaults to heading or filename"
            bind:value={newTitle}
          />
        </div>
      </div>

      {#if !selectedSourceMeta.canCreateAtRoot && selectedSourceMeta.scopedPrefixes?.length}
        <p class="auth-hint">
          Your Domain Admin scope limits creation inside <strong>{selectedSourceMeta.name}</strong> to prefix:
          <code>{selectedSourceMeta.scopedPrefixes.join(', ')}</code>
        </p>
      {/if}

      <div class="modal-field">
        <label for="{uid}-nbody">Initial Markdown content (optional)</label>
        <textarea
          id="{uid}-nbody"
          class="admin-textarea"
          rows="3"
          placeholder="# Title&#10;&#10;Start writing…"
          bind:value={newBody}
        ></textarea>
      </div>

      <div class="admin-preset-bar">
        <span class="auth-muted">Initial access:</span>
        <button type="button" class="btn btn-sm" class:is-active={newPreset === 'default'} onclick={() => { newPreset = 'default'; }}>
          {newDocEnclosing ? 'Inherit domain' : 'All signed-in'}
        </button>
        <button type="button" class="btn btn-sm" class:is-active={newPreset === 'admins_only'} onclick={() => { newPreset = 'admins_only'; }}>
          Admins only (hidden)
        </button>
        <button type="button" class="btn btn-sm" class:is-active={newPreset === 'custom'} onclick={() => { newPreset = 'custom'; }}>
          Custom groups
        </button>
      </div>

      {#if newPreset === 'custom'}
        <div class="admin-perm-grid">
          <div class="admin-perm-col">
            <p class="auth-label">Who can read</p>
            <div class="admin-groups">
              {#each uniqueBy(data.groups, g => g.name) as spec (spec.name)}
                <label class="admin-group">
                  <input
                    type="checkbox"
                    checked={newReadGroups.includes(spec.name)}
                    onchange={ev => { newReadGroups = toggleNewGroup(newReadGroups, spec.name, ev.currentTarget.checked); }}
                  /><GroupChip name={spec.name} small />
                </label>
              {/each}
            </div>
          </div>
          <div class="admin-perm-col">
            <p class="auth-label">Who can edit</p>
            <div class="admin-groups">
              {#each uniqueBy(data.groups, g => g.name) as spec (spec.name)}
                <label class="admin-group">
                  <input
                    type="checkbox"
                    checked={newWriteGroups.includes(spec.name)}
                    onchange={ev => { newWriteGroups = toggleNewGroup(newWriteGroups, spec.name, ev.currentTarget.checked); }}
                  /><GroupChip name={spec.name} small />
                </label>
              {/each}
            </div>
          </div>
        </div>
        <label class="admin-flag">
          <input type="checkbox" bind:checked={newHidden} />
          Hide from tree, search, and map for users without read access
        </label>
      {/if}

      <div class="auth-actions">
        <button type="button" class="btn btn-sm" onclick={() => { showCreate = false; }}>Cancel</button>
        <button type="submit" class="btn btn-primary btn-sm" disabled={busy}>
          {busy ? 'Creating…' : 'Create document'}
        </button>
      </div>
    </form>
  {/if}

  {#if msg}
    <p class="auth-status" class:is-error={msgKind === 'is-error'} class:is-ok={msgKind === 'is-ok'} role="status">{msg}</p>
  {/if}

  {#if failed}
    <p class="auth-status is-error">Could not load documents for this admin scope.</p>
  {:else if !data}
    <p class="auth-muted">Loading documents…</p>
  {:else}
    <p class="admin-stats">
      {data.docs.length} document{data.docs.length === 1 ? '' : 's'}
      {#if data.project} in <strong>{data.project}</strong>{/if}
      · {restrictedCount} with access restrictions
    </p>

    <div class="admin-list">
      {#each uniqueBy(filteredDocs, d => d.id) as doc (doc.id)}
        {@const enc = enclosingForDoc(doc.source, doc.rel)}
        {@const isEd = editingId === doc.id}
        <div class="admin-row" class:is-editing={isEd}>
          <div class="admin-doc-head">
            <div class="admin-doc-meta">
              {#if onNavigate}
                <button type="button" class="admin-doc-link" onclick={() => openDoc(doc.id)}>
                  {doc.title || doc.id}
                </button>
              {:else}
                <span class="admin-doc-title">{doc.title || doc.id}</span>
              {/if}
              <code class="admin-doc-id">{doc.source}/{doc.rel}</code>
            </div>

            <div class="admin-doc-actions">
              <button
                type="button"
                class="btn btn-sm"
                aria-expanded={isEd}
                onclick={() => {
                  confirmDeleteId = null;
                  editingId = isEd ? null : doc.id;
                }}
              >{isEd ? 'Close' : 'Permissions'}</button>

              {#if canDeleteDoc(doc)}
                {#if confirmDeleteId === doc.id}
                  <button
                    type="button"
                    class="btn btn-danger btn-sm"
                    disabled={busy}
                    onclick={() => doDeleteDoc(doc.id)}
                  >Confirm</button>
                  <button
                    type="button"
                    class="btn btn-sm"
                    onclick={() => { confirmDeleteId = null; }}
                  >Cancel</button>
                {:else}
                  <button
                    type="button"
                    class="btn btn-danger btn-sm"
                    onclick={() => { confirmDeleteId = doc.id; }}
                  >Trash</button>
                {/if}
              {/if}
            </div>
          </div>

          <AccessBadges effective={doc.effective} emptyLabel="All signed-in users" />

          {#if isEd}
            <AccessEditor
              declared={doc.declared}
              groups={data.groups}
              users={data.users}
              enclosing={enc}
              clearLabel={enc ? 'Inherit enclosing domain' : 'All signed-in'}
              saving={busy}
              onSave={acc => saveDocAcl(doc.id, acc)}
              onCancel={() => { editingId = null; }}
            />
          {/if}
        </div>
      {:else}
        <p class="auth-muted" id={uid + '-empty'}>
          {query || sourceFilter || docFilter !== 'all'
            ? 'No documents match your filter.'
            : 'No documents available in your scope.'}
        </p>
      {/each}
    </div>
  {/if}
</div>
