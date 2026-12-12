<!--
  Shared read-only badge summary of an effective ACL (for both Documents and Domains).
  Renders strictly via Svelte {expr} text nodes (never {@html}).
-->
<script lang="ts">
  import type { AdminDocEffective } from '/js/auth.js';
  import GroupChip from './GroupChip.svelte';

  type Props = {
    effective: AdminDocEffective | null | undefined;
    emptyLabel?: string;
  };

  let { effective, emptyLabel = 'All signed-in users' }: Props = $props();
  const UNPARSABLE = '\u0000unparsable';

  function cleanList(items: string[] | null | undefined): string[] {
    if (!items) return [];
    return items.filter(x => x && x !== UNPARSABLE);
  }

  const restricted = $derived.by(() => {
    const e = effective;
    if (!e) return false;
    return !!(e.read !== null || e.write !== null || e.readUsers !== null || e.writeUsers !== null || e.hidden);
  });

  const adminsOnly = $derived.by(() => {
    const e = effective;
    if (!e) return false;
    const hasReadRule = e.read !== null || e.readUsers !== null;
    return hasReadRule && cleanList(e.read).length === 0 && cleanList(e.readUsers).length === 0;
  });

  const readGroups = $derived(cleanList(effective?.read));
  const readUsers = $derived(cleanList(effective?.readUsers));
  const writeGroups = $derived(cleanList(effective?.write));
  const writeUsers = $derived(cleanList(effective?.writeUsers));
  const inheritedFrom = $derived(effective?.inheritedFrom || []);
  const domainFrom = $derived(effective?.domainFrom || []);
</script>

<div class="admin-doc-badges">
  {#if !restricted}
    <span class="auth-badge">{emptyLabel}</span>
  {:else}
    {#if effective?.hidden}
      <span class="auth-badge is-warn">Hidden</span>
    {/if}
    {#if adminsOnly}
      <span class="auth-badge is-warn">Admins only</span>
    {:else if readGroups.length || readUsers.length}
      <span class="admin-acl-label">Read:</span>
      {#each readGroups as g (g)}
        <GroupChip name={g} small />
      {/each}
      {#each readUsers as u (u)}
        <span class="admin-user-chip">@{u}</span>
      {/each}
    {/if}
    {#if writeGroups.length || writeUsers.length}
      <span class="admin-acl-label">Write:</span>
      {#each writeGroups as g (g)}
        <GroupChip name={g} small />
      {/each}
      {#each writeUsers as u (u)}
        <span class="admin-user-chip">@{u}</span>
      {/each}
    {/if}
    {#if domainFrom.length}
      <span class="auth-muted">Domain: {domainFrom.join(' -> ')}</span>
    {/if}
    {#if inheritedFrom.length}
      <span class="auth-muted">Inherited via next: {inheritedFrom.join(', ')}</span>
    {/if}
  {/if}
</div>
