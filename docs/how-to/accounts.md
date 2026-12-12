<!--meta
{ "title": "Set up accounts", "description": "Turn on sign-in, create the first administrator, declare groups, and lock down a chapter.", "assumes": ["Docs/how-to/theming", "Docs/features/access-control"], "next": ["Docs/reference/authoring"] }
-->

# Set up accounts

Six steps take a WebDocs install from open to private. Nothing here is
reversible-by-accident: every step is a line in `config.json` or a click in the
app, and turning `enabled` back to `false` restores the open library exactly.

## 1. Declare your groups and switch accounts on

Add an `auth` block to `config.json`:

```json
{
  "siteTitle": "WebDocs",
  "sources": [{ "name": "Docs", "path": "docs", "component": "WD" }],
  "auth": {
    "enabled": true,
    "allowRegistration": false,
    "groups": {
      "staff":   { "label": "Staff",           "color": "#0ea5e9" },
      "ops":     { "label": "Operations",      "color": "#f59e0b" },
      "admins":  { "label": "Administrators" }
    }
  }
}
```

Group names are what you write in a document's `access` rule; the `label` is what
readers see, and `color` fixes the colour used on the map (leave it out and one is
derived from the name, the same colour every time).

Restart the server. It prints what it has done, so you never have to read the
code to find out how exposed you are:

```text
  auth: ENABLED - 0 account(s), mode=password, totp=optional, registration closed
        accounts: /path/to/.webdoc-auth/users.json
        groups:   admins, ops, staff
        create the first administrator with bootstrap_admin.py
```

## 2. Create the first administrator

Stop the server and run this explicit local command from the application folder:

```bash
python -B bootstrap_admin.py --config config.json --username admin
```

For passwordless email-OTP deployments (`"loginMode": "email_otp"`), pass
`--email you@example.com --passwordless` instead. Enter and confirm the password
at the prompts (when using passwords), then restart the server and sign in. The
command refuses if an administrator already exists. HTTP registration never
grants administrator status, including the first registration; approval and
non-administrator default groups apply to every registrant.

## 3. Close registration, or gate it

Leaving `allowRegistration` on lets anyone who reaches the server create an
account — reasonable behind a VPN, not on the open internet. Two alternatives:

- `"allowRegistration": false` — nobody self-registers; administrators create
  every account from the accounts panel.
- `"requireApproval": true` — people may register, but the account is created
  disabled and cannot sign in until an administrator enables it.

## 4. Manage domains, groups, documents, accounts and trash

Click the **Admin** button in the header (or click your account initials and
choose **Admin Console…**). Global administrators see five tabs, while
delegated **Domain Administrators** see the four tabs scoped to their assigned
projects, sources, or folders (without **Accounts**):

- **Projects & Domains:** Configure hierarchical access policies (`read`,
  `write`, `readUsers`, `writeUsers`, and `hidden`) at the **Project**,
  **Source**, or **Folder prefix** level (stored in `.webdoc-auth/domains.json`).
  Global administrators can also delegate or revoke scoped **Domain Admins** per
  project, source, or folder. Access rules cascade from
  `Project → Source → Folder → Document`, and Domain Administrators cannot widen
  permissions beyond enclosing domain restrictions or disable inheritance
  (`inherit: false`) inside a restricted domain.
- **Documents & Permissions:** Switch projects, filter by source or restriction
  status, click **+ New document** to create a Markdown page in any writable
  source inside your scope, or click **Permissions** on any document to inspect
  enclosing domain bounds and update `read`/`write` groups, individual users,
  **Admins only**, or **Hide completely** atomically without modifying the body.
  You can also soft-delete documents into Trash from the same list.
- **Groups:** Create, edit (`label`, validated `#rgb`/`#rrggbb` `color`,
  `description`), assign members to, and delete non-protected user groups live
  in `.webdoc-auth/groups.json` without restarting the server. Groups referenced in
  `adminGroups`, `defaultGroups`, `anonymousGroups`, `aclGroups`, or
  `writeGroups` are protected from deletion, and Domain Admins can manage only
  groups owned by their domain. Deleting a group strips it from all users,
  revokes affected sessions immediately, and leaves referencing doc/domain ACLs
  fail-closed (reporting all references).
- **Accounts:** *(Global administrators only)* Each row is one person: tick the
  groups they belong to, view delegated Domain Admin scopes, and use the switches
  on the right for **Administrator** and **Disabled**, or reset passwords and
  TOTP 2FA. **+ Add account** creates one directly when registration is closed.
- **Trash:** View soft-deleted documents per project and writable source (filtered
  to the administrator's domain scope) and restore documents back to their
  original location.

Account and group-membership changes take effect immediately, not at the next
sign-in: altering someone's groups, disabling them, or resetting their password
ends affected sessions immediately.

Two things the console will not let you do, because both are one-way doors:
demote or disable the last administrator, and delete the account you are signed
in as.

## 5. Change your own password

The same account button opens **Your account**, which shows who you are, the
groups you hold, and a change-password form. Changing your password signs out
every other session and keeps the tab you are in signed in.

## 6. Lock something down

You can manage permissions from **Admin → Documents & Permissions** (supporting
both groups and individual users across the whole library), or directly while
editing a page: open the page that starts the chapter, click **Edit**, and use
**Who can read this** in the metadata panel on the right. Tick a group and save.

That is the whole gesture — everything the page recommends *next* inherits the
rule, recursively. The panel tells you which state you are in: its own rule,
inherited from a page upstream (and names it), or unrestricted.

For part of a page, use **+ Add block → Restricted section**. It inserts a
matching pair of markers with an empty paragraph between them; put the protected
content there and tick the groups on the opening marker. Both entries only appear
for accounts that may change access rules.

To hide a page completely rather than showing it locked, tick **Hide completely**
in the same panel — see [Locked, and
hidden](Docs/features/access-control#locked-and-hidden) for the difference.

## Before you put it on a network

The defaults are tuned for a server on `127.0.0.1`. Two of them need attention
the moment it is reachable from elsewhere:

- **Serve it over HTTPS and set `"cookieSecure": true`.** Over plain HTTP the
  password and the session cookie travel in the clear. The server warns about
  this at start-up when it is bound to anything but loopback.
- **Behind a reverse proxy, set `"trustedProxies": ["<proxy address>"]` and
  allow enough asset burst capacity.** Without `trustedProxies`, every request
  appears to come from the proxy, so the per-address login rate limiter treats
  all your readers as one client. When adding Nginx rate limits in front of
  WebDocs, keep `/api/auth/` strict (e.g. `10r/m`) while giving the app shell
  generous burst headroom (`rate=60r/s`, `burst=200 nodelay`) — WebDocs loads
  its native ES modules in parallel on cold page loads. See
  `deploy/nginx.conf.example`.
- **Set `WEBDOC_AUTH_KEY` when using TOTP 2FA (`"totp": "optional"`, `"admins"`, or `"required"`).**
  Providing a 32-byte random secret in the server environment encrypts stored
  TOTP secrets at rest inside `users.json`. Enrollment QR codes are rendered
  locally in the browser with no third-party QR service.

Also keep the account file out of your repository. It defaults to
`.webdoc-auth/users.json`, and the server refuses to start if that folder sits
inside a served source. Add it to `.gitignore`; a password hash is not a secret
you want in a clone.

The full list of settings is in the
[Configuration reference](Docs/reference/config).
