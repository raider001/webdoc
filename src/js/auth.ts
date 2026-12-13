import { projectFetch } from './project.js';
// auth.ts - the browser's half of accounts and access groups.
// ---------------------------------------------------------------------------
// This module holds WHO is signed in, WHAT they may do, and the one fetch
// wrapper every state-changing request in the app goes through so the CSRF
// token is never forgotten. It renders nothing; auth-ui.js owns the screens.
//
// A standing rule for reading this file: nothing here is a security control.
// The server decides every question independently - this only decides what to
// SHOW. Hiding the edit button is courtesy; refusing the PUT is the control.
// ---------------------------------------------------------------------------

import { errorMessage } from './errors.js';

/**
 * The site's account policy, as published unauthenticated by /site.json and
 * /api/auth/me. Enough to render a sign-in screen and a group legend; never
 * anything about an individual account.
 */
export interface QrMatrix {
  version: number;
  size: number;
  quiet: number;
  dark: [number, number][];
}

export interface ApiTokenRecord {
  id: string;
  name: string;
  owner: string;
  scopes: string[];
  projects: string[];
  sources: string[];
  pathPrefixes: string[];
  createdAt: string;
  createdBy: string;
  updatedAt?: string;
  updatedBy?: string;
  expiresAt: string;
  expired: boolean;
  revoked: boolean;
  lastUsedAt: string;
}

export interface TokenProjectOption {
  name: string;
  title: string;
  sources: string[];
}

export interface TokensResponse {
  tokens: ApiTokenRecord[];
  allScopes: string[];
  maxDays: number;
  mcpEnabled: boolean;
  projects?: TokenProjectOption[];
}

export interface AuthPolicy {
  enabled: boolean;
  allowRegistration: boolean;
  requireApproval: boolean;
  /** unrestricted documents readable signed out */
  publicRead: boolean;
  /** at least one project/domain/doc grants public guest read-only access */
  guestReadable?: boolean;
  loginMode?: 'password' | 'email_otp' | 'both';
  totp?: 'off' | 'optional' | 'admins' | 'required';
  passwordMinLength: number;
  groups: GroupSpec[];
  adminGroups: string[];
  readonlyGroups?: string[];
}

export interface DomainScope {
  type: 'project' | 'source' | 'folder';
  project: string;
  source?: string;
  path?: string;
}

/**
 * One access group (seeded from config.json or managed dynamically in Admin Console).
 */
export interface GroupSpec {
  /** the canonical (lower-case) name used in ACLs */
  name: string;
  /** the human-readable name */
  label: string;
  description: string;
  /** an operator-chosen hex colour, or null to derive one */
  color: string | null;
  ownerScope?: DomainScope | null;
  isSeed?: boolean;
  protected?: boolean;
  readOnly?: boolean;
  editable?: boolean;
  deletable?: boolean;
  members?: string[];
  memberCount?: number;
  docCount?: number;
  domainCount?: number;
}

/**
 * The signed-in account, as /api/auth/me reports it.
 */
export interface CurrentUser {
  username: string;
  displayName: string;
  email?: string;
  totpEnabled?: boolean;
  groups: string[];
  admin: boolean;
  domainAdmin?: boolean;
  adminDomains?: DomainScope[];
  authenticated: boolean;
}

/**
 * One account as GET /api/auth/users lists it - the subset of a stored record
 * that is safe to send to a browser (webdoc_auth.py's public_user; never the
 * password hash). Distinct from CurrentUser, which is who YOU are: this is a
 * row in the administrator's table, so it carries `disabled` and the audit
 * timestamps and does not carry `authenticated`.
 */
export interface PublicUser {
  username: string;
  displayName: string;
  email?: string;
  hasPassword?: boolean;
  totpEnabled?: boolean;
  recoveryCodesLeft?: number;
  groups: string[];
  admin: boolean;
  adminDomains?: DomainScope[];
  disabled: boolean;
  /** ISO timestamp, or '' when the server has none */
  created: string;
  /** ISO timestamp, or '' when the account has never signed in */
  lastLogin: string;
}

/**
 * The normalised reply from any /api/auth/* endpoint. postAuth() guarantees
 * `ok`; every other field is whatever that particular endpoint chose to send,
 * which is why they are all optional here rather than split per-endpoint.
 */
export interface AuthReply {
  ok: boolean;
  error?: string;
  /** seconds the login throttle wants us to wait */
  retryAfter?: number;
  /** registered, but an administrator must approve */
  pendingApproval?: boolean;
  /** the "what happens next" sentence for a 202 */
  message?: string;
  /** a freshly minted token, on the calls that mint one */
  csrf?: string;
  /** Step 2 TOTP verification required */
  totpRequired?: boolean;
  /** Step 2 mandatory first-time TOTP enrollment required */
  totpEnrollRequired?: boolean;
  challengeToken?: string;
  secret?: string;
  otpauthUri?: string;
  qr?: QrMatrix;
  recoveryCodes?: string[];
  /** Newly created raw Bearer token (shown once) */
  token?: string;
  record?: ApiTokenRecord;
}

/**
 * The wire response of GET /api/auth/me: identity, policy, and the CSRF token
 * this browser must echo on every write. Every field is optional because the
 * reads below all default - a server with accounts switched off answers with a
 * subset, and that has to leave the pre-accounts defaults standing rather than
 * overwrite them with undefined.
 */
export interface AuthMeResponse {
  auth?: AuthPolicy;
  user?: CurrentUser | null;
  csrf?: string | null;
  canWrite?: boolean;
  canEditAccess?: boolean;
  canManageAdmin?: boolean;
  needsBootstrap?: boolean;
  mcpEnabled?: boolean;
}

/**
 * The access block a document DECLARES for itself, as opposed to what it
 * inherits: exactly what the author wrote in its meta header, or null when it
 * declares nothing.
 */
export interface DeclaredAccess {
  read?: string[];
  write?: string[];
  readUsers?: string[];
  writeUsers?: string[];
  hidden?: boolean;
  adminsOnly?: boolean;
  inherit?: boolean;
}

/**
 * One document's access state, from GET /api/index/access?id=... - what the
 * document DECLARES, what it EFFECTIVELY has after inheritance, and what this
 * user may do with it.
 */
export interface DocAccess {
  id: string;
  /** sections of this page withheld from this reader (>0 makes it read-only) */
  redactedSections: number;
  declared: DeclaredAccess | null;
  effective: {
    read: string[] | null;
    write: string[] | null;
    readUsers?: string[] | null;
    writeUsers?: string[] | null;
    hidden: boolean;
    explicit: boolean;
    inheritedFrom: string[];
    domainFrom?: string[];
  };
  canRead: boolean;
  canWrite: boolean;
  canEditAccess: boolean;
  knownGroups: string[];
}

/**
 * The live session state this module owns. Read it; never assign to it from
 * outside (loadAuth / signIn / signOut keep it in step with the server).
 */
export interface AuthState {
  /** accounts are switched on for this server */
  enabled: boolean;
  /** /api/auth/me has answered at least once */
  loaded: boolean;
  user: CurrentUser | null;
  csrf: string | null;
  /** may edit a document that carries no write ACL */
  canWrite: boolean;
  /** may add or change an access block */
  canEditAccess: boolean;
  /** global administrator or delegated domain administrator */
  canManageAdmin: boolean;
  /** no accounts exist yet; the first one is the admin */
  needsBootstrap: boolean;
  mcpEnabled: boolean;
  policy: AuthPolicy;
}
export const auth: AuthState = {
  enabled: false,
  loaded: false,
  user: null,
  csrf: null,
  canWrite: true,          // the pre-accounts default: anyone may edit
  canEditAccess: true,
  canManageAdmin: false,
  needsBootstrap: false,
  mcpEnabled: false,
  policy: {
    enabled: false, allowRegistration: false, requireApproval: false, publicRead: false,
    loginMode: 'password', totp: 'optional',
    passwordMinLength: 10, groups: [], adminGroups: [],
  },
};

/** Listeners notified whenever the signed-in identity changes. */
const listeners: (() => void)[] = [];
export function onAuthChange(fn: () => void): () => void {
  listeners.push(fn);
  return () => { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); };
}
function emit() { [...listeners].forEach(fn => { try { fn(); } catch (e) {} }); }

// ---- the session ----------------------------------------------------------
/**
 * Ask the server who we are. Also the only call that mints the CSRF cookie, so
 * boot must await it before any write is possible.
 */
export async function loadAuth(): Promise<AuthState> {
  try {
    const res = await fetch('/api/auth/me', { cache: 'no-store', credentials: 'same-origin' });
    if (res.ok) applyMe(await res.json());
  } catch (e) { /* server unreachable: leave the pre-accounts defaults in place */ }
  auth.loaded = true;
  emit();
  return auth;
}

function applyMe(body: AuthMeResponse) {
  auth.policy = body.auth || auth.policy;
  auth.enabled = !!(body.auth && body.auth.enabled);
  auth.user = body.user || null;
  auth.csrf = body.csrf || null;
  auth.canWrite = body.canWrite !== false;
  auth.canEditAccess = !!body.canEditAccess;
  auth.canManageAdmin = !!body.canManageAdmin || !!(body.user && (body.user.admin || body.user.domainAdmin));
  auth.needsBootstrap = !!body.needsBootstrap;
  auth.mcpEnabled = !!body.mcpEnabled;
}

export async function signIn(username: string, password: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/login', { username: username, password: password });
  if (r.ok && !r.totpRequired && !r.totpEnrollRequired) await loadAuth();
  return r;
}

export async function requestOtp(email: string): Promise<AuthReply> {
  return postAuth('/api/auth/otp/request', { email: email });
}

export async function verifyOtp(email: string, code: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/otp/verify', { email: email, code: code });
  if (r.ok && !r.totpRequired && !r.totpEnrollRequired) await loadAuth();
  return r;
}

export async function verifyTotpChallenge(challengeToken: string, code: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/totp/verify', { challengeToken: challengeToken, code: code });
  if (r.ok) await loadAuth();
  return r;
}

export async function setupTotp(): Promise<AuthReply> {
  return postAuth('/api/auth/totp/setup', {});
}

export async function confirmTotp(secret: string, code: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/totp/confirm', { secret: secret, code: code });
  if (r.ok) await loadAuth();
  return r;
}

export async function disableTotp(code: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/totp/disable', { code: code });
  if (r.ok) await loadAuth();
  return r;
}

export async function register(username: string, password: string, displayName: string, email?: string): Promise<AuthReply> {
  const body: Record<string, string> = { username: username, password: password, displayName: displayName };
  if (email) body.email = email;
  const r = await postAuth('/api/auth/register', body);
  // 202 means the account exists but an administrator must approve it - there is
  // no session yet, so do NOT reload identity and bounce them into the app.
  if (r.ok && !r.pendingApproval) await loadAuth();
  return r;
}

export async function signOut(): Promise<void> {
  await postAuth('/api/auth/logout', {});
  await loadAuth();
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<AuthReply> {
  const r = await postAuth('/api/auth/password',
    { currentPassword: currentPassword, newPassword: newPassword });
  if (r.ok) await loadAuth();
  return r;
}

/**
 * POST a JSON body to an auth endpoint and normalise the reply into
 * {ok, ...payload}. Never throws - a dead server reads as a failed sign-in with
 * a message, not an unhandled rejection in the middle of the login screen.
 */
async function postAuth(url: string, payload: Record<string, unknown>): Promise<AuthReply> {
  let res;
  try {
    res = await apiFetch(url, { method: 'POST', body: JSON.stringify(payload) });
  } catch (e) {
    return { ok: false, error: 'Could not reach the server. ' + (errorMessage(e) || '') };
  }
  // Partial, not AuthReply: `ok` is what THIS function decides from the status
  // code, and the server never sends it.
  let body: Partial<AuthReply> = {};
  try { body = await res.json(); } catch (e) {}
  if (res.ok) {
    if (body.csrf) auth.csrf = body.csrf;
    return Object.assign({ ok: true }, body);
  }
  return Object.assign({ ok: false, error: body.error || ('Request failed (' + res.status + ')') }, body);
}

// ---- the fetch wrapper ----------------------------------------------------
/**
 * The ONE way this app makes a state-changing request.
 *
 * It attaches the CSRF token and same-origin credentials. Centralising it is
 * the point: a PUT that forgets the header is refused by the server, so a
 * second, hand-rolled fetch somewhere in the app would be a bug that only
 * shows up as an unexplained 403 in the field.
 * @param opts - headers is narrowed to a plain record on purpose: the copy below
 *   is an Object.assign, which would quietly drop a Headers instance or a pair array.
 */
export function apiFetch(url: string, opts?: Omit<RequestInit, 'headers'> & { headers?: Record<string, string> }): Promise<Response> {
  const options = Object.assign({ credentials: 'same-origin' }, opts || {});
  const method = (options.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') {
    const headers = Object.assign({}, options.headers);
    options.headers = headers;
    const token = auth.csrf || readCookie('__Host-wd_csrf') || readCookie('wd_csrf');
    if (token) headers['X-WebDoc-CSRF'] = token;
  }
  return url.startsWith('/api/') ? projectFetch(url, options) : fetch(url, options);
}

function readCookie(name: string): string | null {
  const parts = String(document.cookie || '').split(';');
  for (const part of parts) {
    const eq = part.indexOf('=');
    if (eq < 0) continue;
    if (part.slice(0, eq).trim() === name) return decodeURIComponent(part.slice(eq + 1).trim());
  }
  return null;
}

/**
 * The JSON a refused request comes back with. Every field is optional because
 * WHICH of them the server sends is precisely what tells the three refusals
 * apart - describeFailure() below is written as a walk down these flags.
 */
export interface FailureBody {
  /** the server's own sentence, preferred when present */
  error?: string;
  /** there is no session at all */
  signInRequired?: boolean;
  /** the token, not the permission, was the problem */
  csrf?: boolean;
  /** the write touched an access block */
  aclChange?: boolean;
  /** sections of the submitted page were withheld from this reader */
  redactedSections?: number;
  /** any one of these would have allowed it */
  requiresGroups?: string[];
}

/**
 * Turn a failed write into a sentence worth showing. Distinguishes the three
 * refusals the access model can produce, because "Save failed (403)" tells the
 * author nothing about which of them they hit.
 */
export async function describeFailure(res: Response): Promise<string> {
  let body: FailureBody = {};
  try { body = await res.json(); } catch (e) {}
  if (res.status === 401 || (res.status === 403 && body.signInRequired)) return 'Sign in to do that.';
  if (res.status === 403 && body.csrf) return 'Your session expired. Reload the page and try again.';
  if (res.status === 403 && body.aclChange) {
    return body.error || 'Changing who can see this page needs access-management rights.';
  }
  if (res.status === 403 && body.redactedSections) {
    // The server pairs this flag with its own sentence; the fallback is for a
    // refusal that arrives without one, which otherwise handed the author the
    // word "undefined" as their error message.
    return body.error || 'This page contains sections you are not cleared to see, so it cannot be saved here.';
  }
  if (res.status === 403) {
    const groups = body.requiresGroups || [];
    return groups.length
      ? 'You need to be in ' + groups.map(groupLabel).join(' or ') + ' to do that.'
      : (body.error || 'You do not have permission to do that.');
  }
  if (res.status === 413) return 'That document is too large to save.';
  if (res.status === 429) return body.error || 'Too many attempts. Wait a moment and try again.';
  return body.error || ('Request failed (' + res.status + ')');
}

// ---- groups ---------------------------------------------------------------
export function groupSpec(name: string): GroupSpec | null {
  const key = String(name || '').toLowerCase();
  return (auth.policy.groups || []).find(g => g.name === key) || null;
}

/**
 * The human-readable name of a group. Falls back to the raw name so a group
 * that exists only in a document (not in config.json) still reads sensibly.
 */
export function groupLabel(name: string): string {
  const spec = groupSpec(name);
  return (spec && spec.label) || String(name || '');
}

/**
 * A stable colour for a group.
 *
 * The hue comes from a hash of the name, so the same group is the same colour
 * everywhere without anyone having to configure one; saturation and lightness
 * come from THEME TOKENS, so both themes stay coherent and nothing here
 * hardcodes a palette. An operator-set hex in config.json always wins.
 * @returns a CSS colour
 */
export function groupColor(name: string): string {
  const spec = groupSpec(name);
  if (spec && spec.color) return spec.color;
  const key = String(name || '');
  let h = 2166136261;
  for (let i = 0; i < key.length; i++) { h ^= key.charCodeAt(i); h = Math.imul(h, 16777619); }
  const hue = Math.abs(h) % 360;
  const css = getComputedStyle(document.documentElement);
  const sat = (css.getPropertyValue('--group-sat') || '').trim() || '62%';
  const light = (css.getPropertyValue('--group-light') || '').trim() || '46%';
  return 'hsl(' + hue + ' ' + sat + ' ' + light + ')';
}

/**
 * Whether the signed-in user holds any of these groups (administrators hold
 * everything). Display logic only - the server checks this itself.
 */
export function inAnyGroup(groups: string[]): boolean {
  if (!auth.enabled) return true;
  if (!auth.user) return false;
  if (auth.user.admin) return true;
  const mine = new Set(auth.user.groups || []);
  return (groups || []).some(g => mine.has(String(g).toLowerCase()));
}

/**
 * True when the app should show its sign-in wall instead of the library: the
 * server wants accounts, nobody is signed in, and reading is not public.
 */
export function signInRequired(): boolean {
  return !!(auth.enabled && !auth.user && !auth.policy.publicRead && !auth.policy.guestReadable);
}

// ---- per-document access --------------------------------------------------
/**
 * One document's access state. Used by the editor's access panel and the
 * restricted-page screen; cached per id until invalidateAccess() is called
 * (a save can change a whole chapter's inherited ACL).
 */
export async function docAccess(docId: string): Promise<DocAccess | null> {
  if (accessCache.has(docId)) return accessCache.get(docId)!;   // has() on the same line is the guarantee; a cached null is a real answer
  let info: DocAccess | null = null;
  try {
    const res = await projectFetch('/api/index/access?id=' + encodeURIComponent(docId),
      { cache: 'no-store', credentials: 'same-origin' });
    if (res.ok) info = await res.json();
  } catch (e) { info = null; }
  accessCache.set(docId, info);
  return info;
}
const accessCache = new Map<string, DocAccess | null>();
export function invalidateAccess(): void { accessCache.clear(); }

// ---- administration -------------------------------------------------------
/**
 * The wire response of GET /api/auth/users: every account, plus the groups
 * declared in config.json so the administrator's table can offer them.
 */
export interface UsersResponse {
  users: PublicUser[];
  groups: GroupSpec[];
}

export async function listUsers(): Promise<UsersResponse | null> {
  try {
    const res = await fetch('/api/auth/users', { cache: 'no-store', credentials: 'same-origin' });
    if (!res.ok) return null;
    return await res.json();
  } catch (e) { return null; }
}

/**
 * @param action - 'create' | 'update' | 'delete' | 'reset-password' | 'reset-totp'
 */
export function adminUser(action: string, payload: Record<string, unknown>): Promise<AuthReply> {
  return postAuth('/api/auth/users/' + action, payload);
}

// ---- admin document & per-document permission management ------------------
export interface AdminSourceSpec {
  name: string;
  component: string;
  readOnly: boolean;
  canCreateAtRoot?: boolean;
  scopedPrefixes?: string[];
}

export interface AdminProjectSummary {
  name: string;
  title: string;
  description?: string;
  sources: string[];
}

export interface AdminDirectoryUser {
  username: string;
  displayName?: string;
  disabled: boolean;
  admin?: boolean;
  groups?: string[];
  adminDomains?: DomainScope[];
}

export interface AdminDocEffective {
  read: string[] | null;
  write: string[] | null;
  readUsers: string[] | null;
  writeUsers: string[] | null;
  hidden: boolean;
  explicit: boolean;
  inheritedFrom: string[];
  domainFrom?: string[];
}

export interface AdminDocRecord {
  id: string;
  source: string;
  rel: string;
  title: string;
  description: string;
  size: number;
  declared: DeclaredAccess | null;
  effective: AdminDocEffective;
}

export interface AdminDocsResponse {
  project?: string;
  projects?: AdminProjectSummary[];
  sources: AdminSourceSpec[];
  groups: GroupSpec[];
  users: AdminDirectoryUser[];
  docs: AdminDocRecord[];
  domains?: {
    key: string;
    scope: DomainScope;
    declared: DeclaredAccess | null;
    effective: AdminDocEffective | null;
  }[];
  readOnly: boolean;
  isGlobalAdmin?: boolean;
  adminDomains?: DomainScope[];
}

export interface AdminDomainPolicy {
  key: string;
  scope: DomainScope;
  declared: DeclaredAccess | null;
  effective: AdminDocEffective | null;
  enclosing?: AdminDocEffective | null;
  admins: string[];
  canEditAccess: boolean;
  canEditAdmins: boolean;
}

export interface AdminDomainSourceNode extends AdminDomainPolicy {
  name: string;
  component: string;
  readOnly: boolean;
  canCreateFolder: boolean;
  scopedPrefixes: string[];
}

export interface AdminDomainProjectNode extends AdminDomainPolicy {
  name: string;
  title: string;
  description: string;
  defaultDoc?: string;
  dynamic?: boolean;
  sources: AdminDomainSourceNode[];
}

export interface AdminDomainsResponse {
  projects: AdminDomainProjectNode[];
  folderPolicies: AdminDomainPolicy[];
  groups: GroupSpec[];
  users: AdminDirectoryUser[];
  isGlobalAdmin: boolean;
  canCreateProject?: boolean;
  adminDomains: DomainScope[];
  readOnly: boolean;
}

export interface AdminGroupsResponse {
  groups: GroupSpec[];
  protectedGroups: string[];
  users: AdminDirectoryUser[];
  projects: AdminProjectSummary[];
  isGlobalAdmin: boolean;
  adminDomains: DomainScope[];
  readOnly: boolean;
}

export interface TrashItem {
  trashId: string;
  id: string;
  source: string;
  rel: string;
  deletedAt: string;
  deletedBy: string;
}

export function formatDomainScope(scope: DomainScope | null | undefined): string {
  if (!scope) return 'Global';
  if (scope.type === 'project') return 'Project: ' + scope.project;
  if (scope.type === 'source') return 'Source: ' + (scope.source || '');
  return 'Folder: ' + (scope.path || '');
}

async function fetchAdminJson<T>(url: string, explicitProject?: string): Promise<T | null> {
  try {
    const res = explicitProject
      ? await fetch(url + (url.includes('?') ? '&' : '?') + 'project=' + encodeURIComponent(explicitProject), {
        cache: 'no-store', credentials: 'same-origin',
      })
      : await projectFetch(url, { cache: 'no-store', credentials: 'same-origin' });
    if (!res.ok) return null;
    return await res.json();
  } catch (e) { return null; }
}

async function postAdminJson<T extends Record<string, unknown>>(url: string, payload: Record<string, unknown>, explicitProject?: string): Promise<AuthReply & T> {
  try {
    const targetUrl = explicitProject
      ? url + (url.includes('?') ? '&' : '?') + 'project=' + encodeURIComponent(explicitProject)
      : url;
    const res = explicitProject
      ? await apiFetch(targetUrl, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })
      : await apiFetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    let body: Partial<AuthReply & T> = {};
    try { body = await res.json(); } catch (e) {}
    return res.ok
      ? Object.assign({ ok: true }, body) as AuthReply & T
      : Object.assign({ ok: false, error: body.error || ('Request failed (' + res.status + ')') }, body) as AuthReply & T;
  } catch (e) {
    return { ok: false, error: 'Could not reach the server. ' + (errorMessage(e) || '') } as AuthReply & T;
  }
}

export function listAdminDocs(project?: string): Promise<AdminDocsResponse | null> {
  return fetchAdminJson<AdminDocsResponse>('/api/admin/docs', project);
}

export function createAdminDoc(payload: {
  source: string;
  path: string;
  title?: string;
  body?: string;
  access?: DeclaredAccess | null;
  project?: string;
}): Promise<AuthReply & { id?: string }> {
  const { project, ...rest } = payload;
  return postAdminJson<{ id?: string }>('/api/admin/docs/create', rest, project);
}

export function updateDocAccess(id: string, access: DeclaredAccess | null, project?: string): Promise<AuthReply & { id?: string }> {
  return postAdminJson<{ id?: string }>('/api/admin/docs/access', { id, access }, project);
}

export function deleteAdminDoc(id: string, project?: string): Promise<AuthReply & { id?: string; trashId?: string }> {
  return postAdminJson<{ id?: string; trashId?: string }>('/api/admin/docs/delete', { id }, project);
}

export function listAdminGroups(): Promise<AdminGroupsResponse | null> {
  return fetchAdminJson<AdminGroupsResponse>('/api/admin/groups');
}

export function createAdminGroup(payload: {
  name: string;
  label?: string;
  description?: string;
  color?: string | null;
  ownerScope?: DomainScope | null;
}): Promise<AuthReply & { group?: GroupSpec }> {
  return postAdminJson<{ group?: GroupSpec }>('/api/admin/groups/create', payload);
}

export function updateAdminGroup(payload: {
  name: string;
  label?: string;
  description?: string;
  color?: string | null;
  ownerScope?: DomainScope | null;
}): Promise<AuthReply & { group?: GroupSpec }> {
  return postAdminJson<{ group?: GroupSpec }>('/api/admin/groups/update', payload);
}

export function deleteAdminGroup(name: string): Promise<AuthReply & {
  deleted?: string;
  removedFromUsers?: string[];
  referencedDocs?: string[];
  referencedDomains?: string[];
}> {
  return postAdminJson('/api/admin/groups/delete', { name });
}

export function updateGroupMembers(payload: {
  name: string;
  members?: string[];
  add?: string[];
  remove?: string[];
}): Promise<AuthReply & { changedUsers?: string[] }> {
  return postAdminJson('/api/admin/groups/members', payload);
}

export function listAdminDomains(): Promise<AdminDomainsResponse | null> {
  return fetchAdminJson<AdminDomainsResponse>('/api/admin/domains');
}

export function updateDomainAccess(scope: DomainScope, access: DeclaredAccess | null): Promise<AuthReply & { key?: string; policy?: AdminDomainPolicy | null }> {
  return postAdminJson('/api/admin/domains/access', { scope, access });
}

export function updateDomainAdmins(scope: DomainScope, admins: string[]): Promise<AuthReply & { key?: string; admins?: string[] }> {
  return postAdminJson('/api/admin/domains/admins', { scope, admins });
}

export function createAdminProject(payload: {
  name: string;
  title: string;
  description?: string;
  sourceName?: string;
  component?: string;
}): Promise<AuthReply & { project?: AdminProjectSummary & { defaultDoc?: string; dynamic?: boolean } }> {
  return postAdminJson('/api/admin/projects/create', payload);
}

export function updateAdminProject(payload: {
  name: string;
  title?: string;
  description?: string;
  defaultDoc?: string;
}): Promise<AuthReply & { project?: AdminProjectSummary & { defaultDoc?: string; dynamic?: boolean } }> {
  return postAdminJson('/api/admin/projects/update', payload);
}

export function deleteAdminProject(name: string, confirmName: string): Promise<AuthReply & { deleted?: string }> {
  return postAdminJson('/api/admin/projects/delete', { name, confirmName });
}

export async function listTrash(source: string, project?: string): Promise<TrashItem[]> {
  const data = await fetchAdminJson<{ items?: TrashItem[] }>('/api/trash/' + encodeURIComponent(source), project);
  return data && Array.isArray(data.items) ? data.items : [];
}

export function restoreTrash(source: string, trashId: string, project?: string): Promise<AuthReply & { id?: string }> {
  return postAdminJson<{ id?: string }>('/api/trash/' + encodeURIComponent(source) + '/restore', { trashId }, project);
}

// ---- scoped API / MCP tokens ----------------------------------------------
export async function listTokens(): Promise<TokensResponse | null> {
  try {
    const res = await fetch('/api/auth/tokens', { cache: 'no-store', credentials: 'same-origin' });
    if (!res.ok) return null;
    return await res.json();
  } catch (e) { return null; }
}

export async function createToken(payload: Record<string, unknown>): Promise<AuthReply> {
  return postAuth('/api/auth/tokens', payload);
}

export async function updateToken(tokenId: string, payload: Record<string, unknown>): Promise<AuthReply> {
  try {
    const res = await apiFetch('/api/auth/tokens/' + encodeURIComponent(tokenId), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    let body: Partial<AuthReply> = {};
    try { body = await res.json(); } catch (e) {}
    return res.ok
      ? Object.assign({ ok: true }, body)
      : Object.assign({ ok: false, error: body.error || ('Request failed (' + res.status + ')') }, body);
  } catch (e) {
    return { ok: false, error: 'Could not reach the server. ' + (errorMessage(e) || '') };
  }
}

export async function revokeToken(tokenId: string): Promise<AuthReply> {
  try {
    const res = await apiFetch('/api/auth/tokens/' + encodeURIComponent(tokenId), { method: 'DELETE' });
    let body: Partial<AuthReply> = {};
    try { body = await res.json(); } catch (e) {}
    return res.ok ? Object.assign({ ok: true }, body) : Object.assign({ ok: false, error: body.error || ('Request failed (' + res.status + ')') }, body);
  } catch (e) {
    return { ok: false, error: 'Could not reach the server. ' + (errorMessage(e) || '') };
  }
}
