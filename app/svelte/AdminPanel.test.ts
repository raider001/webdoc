import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';

const { mockAuthState, listeners, mocks } = vi.hoisted(() => {
  const listeners = new Set<() => void>();
  const mockAuthState: {
    enabled: boolean;
    loaded: boolean;
    user: {
      username: string;
      displayName: string;
      groups: string[];
      admin: boolean;
      domainAdmin?: boolean;
      adminDomains?: { type: 'project' | 'source' | 'folder'; project: string; source?: string; path?: string }[];
      authenticated: boolean;
    } | null;
    csrf: string | null;
    canWrite: boolean;
    canEditAccess: boolean;
    canManageAdmin: boolean;
    needsBootstrap: boolean;
    mcpEnabled: boolean;
    policy: {
      enabled: boolean;
      allowRegistration: boolean;
      requireApproval: boolean;
      publicRead: boolean;
      passwordMinLength: number;
      groups: { name: string; label: string; description: string; color: string | null }[];
      adminGroups: string[];
    };
  } = {
    enabled: true,
    loaded: true,
    user: null,
    csrf: 'test-csrf',
    canWrite: true,
    canEditAccess: true,
    canManageAdmin: true,
    needsBootstrap: false,
    mcpEnabled: true,
    policy: {
      enabled: true,
      allowRegistration: false,
      requireApproval: false,
      publicRead: false,
      passwordMinLength: 12,
      groups: [
        { name: 'admins', label: 'Admins', description: 'Global admins', color: '#dc2626' },
        { name: 'eng', label: 'Engineering', description: 'Engineers', color: '#059669' },
        { name: 'contractor', label: 'Contractors', description: 'Temp staff', color: '#d97706' },
      ],
      adminGroups: ['admins'],
    },
  };
  const mocks = {
    listUsers: vi.fn(),
    adminUser: vi.fn(),
    listAdminDocs: vi.fn(),
    createAdminDoc: vi.fn(),
    updateDocAccess: vi.fn(),
    deleteAdminDoc: vi.fn(),
    listAdminGroups: vi.fn(),
    createAdminGroup: vi.fn(),
    updateAdminGroup: vi.fn(),
    deleteAdminGroup: vi.fn(),
    updateGroupMembers: vi.fn(),
    listAdminDomains: vi.fn(),
    updateDomainAccess: vi.fn(),
    updateDomainAdmins: vi.fn(),
    createAdminProject: vi.fn(),
    updateAdminProject: vi.fn(),
    deleteAdminProject: vi.fn(),
    listTrash: vi.fn(),
    restoreTrash: vi.fn(),
    listTokens: vi.fn(),
    createToken: vi.fn(),
    revokeToken: vi.fn(),
    changePassword: vi.fn(),
    setupTotp: vi.fn(),
    confirmTotp: vi.fn(),
    disableTotp: vi.fn(),
  };
  return { mockAuthState, listeners, mocks };
});

function notifyAuth() {
  for (const fn of [...listeners]) fn();
}

vi.mock('/js/auth.js', () => ({
  auth: mockAuthState,
  onAuthChange(fn: () => void) {
    listeners.add(fn);
    return () => listeners.delete(fn);
  },
  groupSpec(name: string) {
    return mockAuthState.policy.groups.find(g => g.name === name) || null;
  },
  groupLabel(name: string) {
    return mockAuthState.policy.groups.find(g => g.name === name)?.label || name;
  },
  groupColor(name: string) {
    return mockAuthState.policy.groups.find(g => g.name === name)?.color || '#3b82f6';
  },
  formatDomainScope(scope: { type: string; project: string; source?: string; path?: string } | null | undefined) {
    if (!scope) return 'Global';
    if (scope.type === 'project') return `Project: ${scope.project}`;
    if (scope.type === 'source') return `Source: ${scope.source} (${scope.project})`;
    return `Folder: ${scope.path || scope.source || ''} (${scope.project})`;
  },
  ...mocks,
}));

vi.mock('./stores/auth.svelte.js', () => ({
  authView: {
    get enabled() { return mockAuthState.enabled; },
    get loaded() { return mockAuthState.loaded; },
    get user() { return mockAuthState.user; },
    get csrf() { return mockAuthState.csrf; },
    get canWrite() { return mockAuthState.canWrite; },
    get canEditAccess() { return mockAuthState.canEditAccess; },
    get canManageAdmin() { return mockAuthState.canManageAdmin; },
    get needsBootstrap() { return mockAuthState.needsBootstrap; },
    get mcpEnabled() { return mockAuthState.mcpEnabled; },
    get policy() { return mockAuthState.policy; },
    get loginMode() { return 'email_otp'; },
    get totp() { return 'admins'; },
    groupsVersion: 0,
  },
}));

import AdminPanel from './AdminPanel.svelte';
import AccountPanel from './AccountPanel.svelte';

async function flushUi() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve();
    await tick();
  }
}

function seedResponses(opts: { isGlobalAdmin?: boolean; xss?: boolean } = {}) {
  const isGlobal = opts.isGlobalAdmin ?? true;
  const malicious = '<img src=x onerror=alert(1)>';
  const groups = [
    {
      name: 'admins',
      label: 'Admins',
      description: 'Global ops',
      color: '#dc2626',
      ownerScope: null,
      isSeed: true,
      protected: true,
      editable: isGlobal,
      deletable: false,
      members: ['root'],
      memberCount: 1,
      docCount: 0,
      domainCount: 0,
    },
    {
      name: 'eng',
      label: opts.xss ? malicious : 'Engineering',
      description: opts.xss ? malicious : 'Engineering team',
      color: '#059669',
      ownerScope: null,
      isSeed: true,
      protected: false,
      editable: isGlobal,
      deletable: isGlobal,
      members: ['alice', 'dana'],
      memberCount: 2,
      docCount: 1,
      domainCount: 1,
    },
    {
      name: 'contractor',
      label: 'Contractors',
      description: 'Scoped team',
      color: '#d97706',
      ownerScope: { type: 'folder' as const, project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' },
      isSeed: false,
      protected: false,
      editable: true,
      deletable: true,
      members: ['bob'],
      memberCount: 1,
      docCount: 0,
      domainCount: 0,
    },
    {
      name: 'guest',
      label: 'Guest (Public)',
      description: 'Public read-only visitors',
      color: '#06b6d4',
      ownerScope: null,
      isSeed: true,
      protected: true,
      readOnly: true,
      editable: isGlobal,
      deletable: false,
      members: [],
      memberCount: 0,
      docCount: 0,
      domainCount: 0,
    },
  ];
  mockAuthState.policy.groups = groups.map(g => ({
    name: g.name, label: g.label, description: g.description, color: g.color,
  }));

  const users = [
    { username: 'root', displayName: 'Root Admin', disabled: false, admin: true, groups: ['admins'], adminDomains: [] },
    { username: 'dana', displayName: 'Dana Domain', disabled: false, admin: false, groups: ['eng'], adminDomains: [{ type: 'folder' as const, project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' }] },
    { username: 'alice', displayName: 'Alice Reader', disabled: false, admin: false, groups: ['eng'], adminDomains: [] },
    { username: 'bob', displayName: 'Bob Temp', disabled: false, admin: false, groups: ['contractor'], adminDomains: [] },
  ];

  mocks.listAdminDomains.mockResolvedValue({
    projects: [
      {
        key: 'project:Platform',
        scope: { type: 'project', project: 'Platform' },
        name: 'Platform',
        title: opts.xss ? malicious : 'Platform Docs',
        description: '',
        declared: null,
        effective: null,
        enclosing: null,
        admins: ['alice'],
        canEditAccess: isGlobal,
        canEditAdmins: isGlobal,
        sources: [
          {
            key: 'source:Docs',
            scope: { type: 'source', project: 'Platform', source: 'Docs' },
            name: 'Docs',
            component: 'DOC',
            readOnly: false,
            declared: { read: ['eng'], write: ['eng'], hidden: true },
            effective: { read: ['eng'], write: ['eng'], readUsers: null, writeUsers: null, hidden: true, explicit: true, inheritedFrom: [], domainFrom: ['source:Docs'] },
            enclosing: null,
            admins: [],
            canEditAccess: isGlobal,
            canEditAdmins: isGlobal,
            canCreateFolder: true,
            scopedPrefixes: isGlobal ? [] : ['Docs/eng/sec'],
          },
        ],
      },
    ],
    folderPolicies: [
      {
        key: 'folder:docs/eng/sec',
        scope: { type: 'folder', project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' },
        declared: null,
        effective: { read: ['eng'], write: ['eng'], readUsers: null, writeUsers: null, hidden: true, explicit: true, inheritedFrom: [], domainFrom: ['source:Docs'] },
        enclosing: { read: ['eng'], write: ['eng'], readUsers: null, writeUsers: null, hidden: true, explicit: true, inheritedFrom: [], domainFrom: ['source:Docs'] },
        admins: ['dana'],
        canEditAccess: true,
        canEditAdmins: isGlobal,
      },
    ],
    groups,
    users,
    isGlobalAdmin: isGlobal,
    canCreateProject: isGlobal,
    adminDomains: isGlobal ? [] : [{ type: 'folder', project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' }],
    readOnly: false,
  });

  mocks.listAdminDocs.mockResolvedValue({
    project: 'Platform',
    projects: [{ name: 'Platform', title: 'Platform Docs', sources: ['Docs'] }],
    sources: [
      {
        name: 'Docs',
        component: 'DOC',
        readOnly: false,
        canCreateAtRoot: isGlobal,
        scopedPrefixes: isGlobal ? [] : ['Docs/eng/sec'],
      },
    ],
    groups,
    users,
    docs: [
      {
        id: 'Docs/eng/sec/plan',
        source: 'Docs',
        rel: 'eng/sec/plan.md',
        title: opts.xss ? malicious : 'Security Plan',
        description: '',
        size: 120,
        declared: null,
        effective: { read: ['eng'], write: ['eng'], readUsers: null, writeUsers: null, hidden: true, explicit: false, inheritedFrom: [], domainFrom: ['source:Docs'] },
      },
    ],
    readOnly: false,
    isGlobalAdmin: isGlobal,
    adminDomains: isGlobal ? [] : [{ type: 'folder', project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' }],
  });

  mocks.listAdminGroups.mockResolvedValue({
    groups,
    protectedGroups: ['admins'],
    users,
    projects: [{ name: 'Platform', title: 'Platform Docs', sources: ['Docs'] }],
    isGlobalAdmin: isGlobal,
    adminDomains: isGlobal ? [] : [{ type: 'folder', project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' }],
    readOnly: false,
  });

  mocks.listUsers.mockResolvedValue({
    users: users.map(u => ({ ...u, created: '', lastLogin: '' })),
    groups,
  });

  mocks.listTrash.mockResolvedValue([]);
}

describe('AdminPanel enriched Console', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    mocks.updateDomainAccess.mockResolvedValue({ ok: true });
    mocks.updateDomainAdmins.mockResolvedValue({ ok: true });
    mocks.createAdminProject.mockResolvedValue({ ok: true, project: { name: 'public-guides', title: 'Public Guides', sources: ['public-guides'], dynamic: true } });
    mocks.updateAdminProject.mockResolvedValue({ ok: true });
    mocks.deleteAdminProject.mockResolvedValue({ ok: true, deleted: 'public-guides' });
    mocks.createAdminGroup.mockResolvedValue({ ok: true });
    mocks.updateAdminGroup.mockResolvedValue({ ok: true });
    mocks.deleteAdminGroup.mockResolvedValue({ ok: true, deleted: 'contractor', removedFromUsers: [], referencedDocs: [], referencedDomains: [] });
    mocks.updateGroupMembers.mockResolvedValue({ ok: true, changedUsers: ['alice'] });
    mocks.updateDocAccess.mockResolvedValue({ ok: true });
    mocks.deleteAdminDoc.mockResolvedValue({ ok: true });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('renders all 5 tabs for Global Admin and escapes untrusted domain/group/doc strings as text', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true, xss: true });

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'domains',
      },
    });
    await flushUi();

    const tabs = [...container.querySelectorAll('[role="tab"]')].map(el => el.textContent!.trim());
    expect(container.querySelector('.modal-scrim')).toBeNull();
    expect(container.querySelector('section.admin-page')).not.toBeNull();
    expect(tabs.some(t => t.includes('Projects & Domains'))).toBe(true);
    expect(tabs.some(t => t.includes('Documents & Permissions'))).toBe(true);
    expect(tabs.some(t => t.includes('Groups'))).toBe(true);
    expect(tabs.some(t => t.includes('Accounts'))).toBe(true);
    expect(tabs.some(t => t.includes('Trash'))).toBe(true);
    expect(container.textContent).toContain('Global Admin');
    // Hostile strings never inject DOM <img> elements
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('restricts Delegated Domain Admin UI: hides Accounts tab & delegation controls, displays scope pills', async () => {
    mockAuthState.user = {
      username: 'dana',
      displayName: 'Dana Domain',
      groups: ['eng'],
      admin: false,
      domainAdmin: true,
      adminDomains: [{ type: 'folder', project: 'Platform', source: 'Docs', path: 'Docs/eng/sec' }],
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: false });

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'accounts', // must clamp away from Accounts for Domain Admin
      },
    });
    await flushUi();

    const tabs = [...container.querySelectorAll('[role="tab"]')].map(el => el.textContent!.trim());
    expect(tabs.some(t => t.includes('Accounts'))).toBe(false);
    expect(container.textContent).toContain('Domain Admin');
    expect(container.textContent).toContain('Folder: Docs/eng/sec (Platform)');

    // Switch to Projects & Domains tab -> Domain Admins delegation button is absent for non-global admin
    const domTab = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
      .find(b => b.textContent!.includes('Projects & Domains'))!;
    domTab.click();
    await flushUi();
    expect(container.textContent).not.toContain('Domain Admins');
    expect(mocks.listUsers).not.toHaveBeenCalled();
  });

  it('supports editing domain permissions and delegating domain admins cleanly', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true });
    const onDocsChanged = vi.fn();
    const onAuthChanged = vi.fn();

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'domains',
        onDocsChanged,
        onAuthChanged,
      },
    });
    await flushUi();

    // Open Permissions on Project Platform
    const projCard = container.querySelector('.admin-domain-card')!;
    const permBtn = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-doc-actions button')]
      .find(b => b.textContent!.trim() === 'Permissions')!;
    permBtn.click();
    await flushUi();

    const engPick = [...projCard.querySelectorAll<HTMLLabelElement>('.admin-perm-editor label.admin-group')]
      .find(l => l.textContent!.includes('Engineering'))!
      .querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    engPick.checked = true;
    engPick.dispatchEvent(new Event('change', { bubbles: true }));
    await flushUi();

    const savePerm = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-perm-editor button')]
      .find(b => b.textContent!.trim() === 'Save permissions')!;
    savePerm.click();
    await flushUi();

    expect(mocks.updateDomainAccess).toHaveBeenCalledWith(
      { type: 'project', project: 'Platform' },
      expect.objectContaining({ read: ['eng'] }),
    );
    expect(onDocsChanged).toHaveBeenCalled();
    expect(onAuthChanged).toHaveBeenCalled();

    // Open Domain Admins on Project Platform and toggle @dana
    const domAdminsBtn = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-doc-actions button')]
      .find(b => b.textContent!.trim() === 'Domain Admins')!;
    domAdminsBtn.click();
    await flushUi();

    const danaPick = [...projCard.querySelectorAll<HTMLLabelElement>('.admin-user-picks label')]
      .find(l => l.textContent!.includes('@dana'))!
      .querySelector<HTMLInputElement>('input')!;
    danaPick.checked = true;
    danaPick.dispatchEvent(new Event('change', { bubbles: true }));
    await flushUi();

    const saveAdminsBtn = [...projCard.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === 'Save Domain Admins')!;
    saveAdminsBtn.click();
    await flushUi();

    expect(mocks.updateDomainAdmins).toHaveBeenCalledWith(
      { type: 'project', project: 'Platform' },
      expect.arrayContaining(['alice', 'dana']),
    );
  });

  it('supports dynamic group CRUD, hex color input, member editor, and deletes deletable groups', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true });

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'groups',
      },
    });
    await flushUi();

    // Create new group
    const newGroupBtn = [...container.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === '+ New group')!;
    newGroupBtn.click();
    await flushUi();

    const nameInput = container.querySelector<HTMLInputElement>('input[placeholder="release-team"]')!;
    const labelInput = container.querySelector<HTMLInputElement>('input[placeholder="Release Team"]')!;
    const colorInput = container.querySelector<HTMLInputElement>('input[placeholder="Auto (#0ea5e9)"]')!;
    nameInput.value = 'sec-team';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    labelInput.value = 'Security Team';
    labelInput.dispatchEvent(new Event('input', { bubbles: true }));
    colorInput.value = '#22c55e';
    colorInput.dispatchEvent(new Event('input', { bubbles: true }));
    await flushUi();

    const form = container.querySelector<HTMLFormElement>('form.admin-create-card')!;
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await flushUi();

    expect(mocks.createAdminGroup).toHaveBeenCalledWith(expect.objectContaining({
      name: 'sec-team',
      label: 'Security Team',
      color: '#22c55e',
    }));

    // Protected button disabled on `admins`; Delete works on `contractor`
    const rows = [...container.querySelectorAll('.admin-row')];
    const adminsRow = rows.find(r => r.textContent!.includes('Global ops'))!;
    expect(adminsRow.querySelector<HTMLButtonElement>('button[disabled]')!.textContent!.trim()).toBe('Protected');

    const contractorRow = rows.find(r => r.textContent!.includes('Scoped team'))!;
    const delBtn = [...contractorRow.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === 'Delete')!;
    delBtn.click();
    await flushUi();
    expect(mocks.deleteAdminGroup).toHaveBeenCalledWith('contractor');
  });

  it('shows enclosing domain bounds inside Document Permissions editor and supports soft-delete', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true });

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'docs',
      },
    });
    await flushUi();

    const docRow = container.querySelector('.admin-row')!;
    const permBtn = [...docRow.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === 'Permissions')!;
    permBtn.click();
    await flushUi();

    expect(docRow.textContent).toContain('Enclosing domain restriction applies');

    const trashBtn = [...docRow.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === 'Trash')!;
    trashBtn.click();
    await flushUi();

    const confirmBtn = [...docRow.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent!.trim() === 'Confirm')!;
    confirmBtn.click();
    await flushUi();

    expect(mocks.deleteAdminDoc).toHaveBeenCalledWith('Docs/eng/sec/plan', 'Platform');
  });

  it('wires Reset 2FA in Accounts tab to adminUser("reset-totp")', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true });
    mocks.adminUser.mockResolvedValue({ ok: true });
    mocks.listUsers.mockResolvedValue({
      users: [
        { username: 'root', displayName: 'Root Admin', disabled: false, admin: true, totpEnabled: false, groups: ['admins'], adminDomains: [] },
        { username: 'alice', displayName: 'Alice Reader', disabled: false, admin: false, totpEnabled: true, groups: ['eng'], adminDomains: [] },
      ],
      groups: mockAuthState.policy.groups,
    });
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'accounts',
      },
    });
    await flushUi();

    const resetBtn = [...container.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent?.trim() === 'Reset 2FA')!;
    expect(resetBtn).toBeTruthy();
    resetBtn.click();
    await flushUi();

    expect(confirmSpy).toHaveBeenCalled();
    expect(mocks.adminUser).toHaveBeenCalledWith('reset-totp', { username: 'alice' });
    confirmSpy.mockRestore();
  });

  it('allows Global Admin to create a new project and keeps guest strictly read-only in AccessEditor', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    notifyAuth();
    seedResponses({ isGlobalAdmin: true });
    const onProjectsChanged = vi.fn();

    const { container } = render(AdminPanel, {
      props: {
        onClose: vi.fn(),
        onAddAccount: vi.fn(),
        initialTab: 'domains',
        onProjectsChanged,
      },
    });
    await flushUi();

    // Create project form
    const newProjBtn = [...container.querySelectorAll<HTMLButtonElement>('button')]
      .find(b => b.textContent?.trim() === '+ New project')!;
    expect(newProjBtn).toBeTruthy();
    newProjBtn.click();
    await flushUi();

    const titleInput = container.querySelector<HTMLInputElement>('input[placeholder="Public Guides"]')!;
    titleInput.value = 'Public Guides';
    titleInput.dispatchEvent(new Event('input', { bubbles: true }));
    await flushUi();

    const form = container.querySelector<HTMLFormElement>('form.admin-create-card')!;
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await flushUi();

    expect(mocks.createAdminProject).toHaveBeenCalledWith(expect.objectContaining({
      name: 'public-guides',
      title: 'Public Guides',
    }));
    expect(onProjectsChanged).toHaveBeenCalled();

    // Open Permissions on Project Platform and check read-only guest enforcement
    const projCard = container.querySelector('.admin-domain-card')!;
    const permBtn = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-doc-actions button')]
      .find(b => b.textContent?.trim() === 'Permissions')!;
    permBtn.click();
    await flushUi();

    const cols = [...projCard.querySelectorAll('.admin-perm-col')];
    expect(cols.length).toBe(2);
    expect(cols[0].textContent).toContain('Guest (Public)');
    expect(cols[1].textContent).not.toContain('Guest (Public)');

    const pubPreset = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-preset-bar button')]
      .find(b => b.textContent?.includes('Public (guest read-only)'))!;
    expect(pubPreset).toBeTruthy();
    pubPreset.click();
    await flushUi();

    const savePerm = [...projCard.querySelectorAll<HTMLButtonElement>('.admin-perm-editor button')]
      .find(b => b.textContent?.trim() === 'Save permissions')!;
    savePerm.click();
    await flushUi();

    expect(mocks.updateDomainAccess).toHaveBeenCalledWith(
      { type: 'project', project: 'Platform' },
      expect.objectContaining({ read: ['guest'] }),
    );
  });

  it('keeps AccountPanel strictly separate from Admin Console even for admins', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    mocks.listTokens.mockResolvedValue({ tokens: [], allScopes: ['docs:read'], maxDays: 90 });
    notifyAuth();

    const { container } = render(AccountPanel, {
      props: {
        onClose: vi.fn(),
        onSignOut: vi.fn(),
      },
    });
    await flushUi();

    const buttons = [...container.querySelectorAll<HTMLButtonElement>('button')].map(b => b.textContent?.trim() || '');
    expect(buttons.some(t => /admin console/i.test(t))).toBe(false);
    expect(buttons).toContain('Sign out');
  });

  it('lets users scope new MCP tokens by project in AccountPanel', async () => {
    mockAuthState.user = {
      username: 'root',
      displayName: 'Root Admin',
      groups: ['admins'],
      admin: true,
      authenticated: true,
    };
    mocks.listTokens.mockResolvedValue({
      tokens: [
        {
          id: 'tok_1',
          name: 'Existing Agent',
          owner: 'root',
          scopes: ['docs:read'],
          projects: ['public-guides'],
          sources: [],
          pathPrefixes: [],
          createdAt: '2026-12-12T00:00:00Z',
          createdBy: 'root',
          expiresAt: '2027-01-11T00:00:00Z',
          expired: false,
          revoked: false,
          lastUsedAt: '',
        },
      ],
      allScopes: ['docs:read', 'docs:write'],
      maxDays: 90,
      mcpEnabled: true,
      projects: [
        { name: 'default', title: 'Platform Docs', sources: ['Docs'] },
        { name: 'public-guides', title: 'Public Guides', sources: ['public-guides'] },
      ],
    });
    mocks.createToken.mockResolvedValue({ ok: true, token: 'wdt_test_secret' });
    notifyAuth();

    const { container } = render(AccountPanel, {
      props: {
        onClose: vi.fn(),
        onSignOut: vi.fn(),
      },
    });
    await flushUi();

    expect(container.textContent).toContain('Projects: Public Guides');

    const labelInput = container.querySelector<HTMLInputElement>('input[placeholder="e.g. Claude Desktop"]')!;
    labelInput.value = 'Docs Agent';
    labelInput.dispatchEvent(new Event('input', { bubbles: true }));

    const projCheckbox = [...container.querySelectorAll<HTMLLabelElement>('.auth-project-item')]
      .find(l => l.textContent?.includes('Public Guides'))!
      .querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    projCheckbox.checked = true;
    projCheckbox.dispatchEvent(new Event('change', { bubbles: true }));
    await flushUi();

    const tokenForm = labelInput.closest('form')!;
    tokenForm.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await flushUi();

    expect(mocks.createToken).toHaveBeenCalledWith(expect.objectContaining({
      name: 'Docs Agent',
      projects: ['public-guides'],
    }));
  });
});
