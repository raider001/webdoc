<!--meta
{ "title": "Configuration", "description": "config.json sources and components, and the Python static server.", "assumes": ["Docs/reference/authoring"], "next": ["Docs/reference/performance"] }
-->

# Configuration

WebDocs has exactly one configuration file, `config.json`, and one program that
reads it, `serve.py`. Between them they decide what the site is called, which
folders of Markdown make up the library, what component each folder belongs to,
which document opens first, and the default theme. Neither needs a build step:
the server is a thin static file host that also maintains a lightweight search
index (standard-library `sqlite3`), and everything about *how* the documents
render is decided in the browser. See
[Performance & Scale](Docs/reference/performance) for that index and the library
sizes it supports.

This page is the reference for both files. It assumes you know how to write a
document; if not, start with the [Authoring Reference](Docs/reference/authoring).

## config.json

`config.json` lives next to `serve.py` at the project root. It is a small JSON
object:

```json
{
  "siteTitle": "WebDocs",
  "sources": [
    { "name": "Docs", "path": "docs", "component": "WD", "testResults": ".results.xml" }
  ],
  "defaultDoc": "Docs/overview",
  "theme": "auto",
  "plugins": ["mermaid"]
}
```

The fields:

| Field | Type | Default | Meaning |
| ----- | ---- | ------- | ------- |
| `siteTitle` | string | `"WebDocs"` | The site name, shown on the start page, browser tab, and as the default `auth.totpIssuer` / `auth.smtp.fromName`. Within a project, the header shows the project's title. |
| `brand` | object | — | Optional Web UI white-labeling: `logoFile` (PNG/JPEG/GIF/WebP served at `/brand/logo`), `faviconFile` (ICO/PNG served at `/favicon.ico`), `logoAlt`, `tagline`, and hex accent tokens (`accentColor`, `accentHover`, `accent2`, `accentDark`, `accentDarkHover`) served via CSP-safe `/brand.css`. |
| `sources` | object[] | `[]` | The library: one entry per mounted folder of documents (see below). Relative paths resolve against the directory containing `config.json`. |
| `defaultDoc` | string | — | The document id opened when no deep-link is present. |
| `theme` | string | `"auto"` | Initial theme fallback (`"light"`, `"dark"`, or `"auto"`). Used when the reader has not yet picked a preference in `localStorage["wd-theme"]`; `"auto"` follows OS `prefers-color-scheme`. |
| `plugins` | string[] | `[]` | Renderer plugins to enable for rich fenced blocks such as diagrams. Each name loads `app/thirdpartyrenderer/<name>.js`. See [Diagrams & renderer plugins](Docs/features/diagrams). Optional. |
| `auth` | object | — | Accounts and access groups. Absent, or `"enabled": false`, leaves the server open exactly as it was before accounts existed. See [Accounts and access groups](#accounts-and-access-groups). |
| `assets` | object | — | Rich-media path-preserving asset upload and skill/snippet bundle policy for MCP `upload_asset`/`read_asset` and `/api/assets/*`, `/api/snippets/file`, `/api/bundles/download`: `allowedExtensions` (safe media/data extensions `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.svg`, `.glb`, `.mp3`, `.ogg`, `.wav`, `.flac`, `.m4a`, `.pdf`, `.csv`, `.json`, `.txt`), opt-in `codeExtensions` (non-executable view/download-only UTF-8 scripts, shaders, and configs such as `.py`, `.sh`, `.ps1`, `.js`, `.ts`, `.rs`, `.gd`, `.wgsl`, `.yaml`, `.toml`, `.sql`, `.css`, `.html`, or `"default"` for the curated safe list — **never** served on `/docs/`, only as JSON snippets or `text/plain` `attachment` downloads), `maxAssetBytes` (default 200 MiB), `maxInlineAssetBytes` (default 16 MiB), `maxChunkBytes` (default 16 MiB), `maxSvgBytes` (default 4 MiB), `maxCodeBytes` (default 1 MiB), `maxBundleBytes` (default 50 MiB), `maxBundleFiles` (default 500). SVGs are XML-sanitized on upload; binary media supports `Accept-Ranges: bytes` / `206 Partial Content`. |
| `mcp` | object | — | Optional integrated Streamable HTTP MCP server at `POST /mcp` (`enabled`, `maxCallsPerMinute`, `maxWritesPerHour`, `maxAssetUploadsPerHour`, `maxDeletesPerHour`). Authenticated exclusively with scoped Bearer API tokens (`docs:read`, `docs:write`, `images:write`, `assets:write`, `assets:delete`, `docs:delete`, `docs:restore`, `acl:write`, `runs:execute`). Exposes capability discovery (`get_capabilities`) and path-preserving asset/skill tools (`upload_asset`, `read_asset`, `stat_asset`, `list_assets`, `delete_asset`). |

Automated test results are configured **per source** with a `testResults` field
on each `sources` entry (see [Sources and components](#sources-and-components)); a
top-level `testResults` key is honored only as a fallback for sources that omit
their own.

When `theme` is `"light"` or `"dark"`, new visitors without a saved
`localStorage["wd-theme"]` preference start in that theme; `"auto"` defers to
the OS `prefers-color-scheme`. See [Theming](Docs/design/theming) for how the
full palette is resolved.

## Projects

A server can host independent projects. Each project has a unique `name`, a
human-readable `title`, its own `sources`, `defaultDoc` and `indexDir`:

```json
{
  "siteTitle": "Documentation",
  "projects": [
    {
      "name": "Platform",
      "title": "Platform programme",
      "description": "Programme requirements and test documentation.",
      "defaultDoc": "Platform/overview",
      "indexDir": ".webdoc-index/Platform",
      "sources": [{"name":"Platform", "path":"../platform/docs", "component":"PL"}]
    },
    {
      "name": "Mobile-App",
      "title": "Mobile app",
      "defaultDoc": "Mobile-App/overview",
      "indexDir": ".webdoc-index/Mobile-App",
      "sources": [{"name":"Mobile-App", "path":"../mobile/docs", "component":"MA"}]
    }
  ]
}
```

Project and source names allow ASCII letters, digits, hyphens and underscores.
Source names must be unique across the entire server; project names must also
be unique. Component ids allow letters and digits only. A project may contain
several sources, and those sources can reference one another. References to
another project's documents or requirements remain unresolved.

`description` is an optional string on each project, shown as plain text on its
start-page card. Omit it to show just the title, name and page count. No new
keys are required.

The project title in the header is a button: click it or press Enter or Space
to open the Projects menu. Arrow keys move through the projects; Home and End
move to the first and last entries. Escape closes it and returns focus to the
button. The current project is marked. Choose a project to open its default
page, or **All projects** to open the start page. Unsaved edits trigger the
discard dialog before either navigation.

With two or more projects, a bare URL (no `?project=` and no page hash) opens
the start page, headed by `siteTitle`, with a card and indexed page count per
project. Selecting a card navigates to `/?project=Platform#/Platform/overview`. A single
project still opens directly from a bare URL. **All projects** can explicitly
open its start page using `?view=projects`. Legacy top-level `sources` keep
their direct document entry behavior.

Each project has a separate navigation tree, search index, requirement and test
catalog, coverage and map. Index APIs take `?project=Platform` (append with `&` when
there are other parameters). `/site.json?project=Platform` returns that project's
sources and default document, plus all projects' names, titles, optional
descriptions, default documents and source names. The server API still defaults
to the first project when its project parameter is omitted; the browser leaves
the URL unselected when showing the start page.

Document ids and source mounts remain unchanged: `Platform/overview` and
`/docs/Platform/overview.md` still resolve. Direct source URLs infer their project;
an explicit, conflicting project parameter returns 404. Old hash links without
a project parameter select the project owning their source when the app boots.
Legacy configs with top-level `sources` retain their hash-only page URLs; the
app does not add a `project` query to those URLs. Their API calls still use the
server's single default project.
The write and per-source result APIs retain their existing paths and ACL checks.

Each project uses a separate SQLite directory. If `indexDir` is omitted, it
defaults to `.webdoc-index/<project-name>`. Relative paths remain relative to
the server directory. `WEBDOC_INDEX_DIR`, when set, overrides the index root
and places multi-project indexes in a separate child directory per project.
The old configuration with top-level `sources` and no `projects` still works
as a single project and retains its original index location.

Sources can additionally set `readOnly: true` to refuse document PUT/DELETE,
result writes and test runs for that source, even when accounts are disabled.
`excludeDirectories` is an optional list of case-insensitive directory-name glob
patterns excluded from indexing and HTTP access. Any matching path component
returns 404 for reads and writes; matching entries are omitted from listings.
Dotfiles and dot directories are also inaccessible on the raw document mount.
Configured result feeds remain available through `/api/results/<source>` so a
private `.results.xml` feed keeps working without exposing arbitrary dotfiles.

## Sources and components

Each entry in `sources` maps a **name** and a **component** onto a folder on
disk:

```json
{ "name": "Docs", "path": "docs", "component": "WD" }
```

- **`name`** is the source's namespace. It becomes the first segment of every
  document id in that folder and the mount point on the server. With `name`
  `Docs` and `path` `docs`, the file `docs/reference/config.md` is served at
  `/docs/Docs/reference/config.md` and has the id `Docs/reference/config`.
- **`path`** is the folder on disk, relative to the project root. It is resolved
  to an absolute path and guarded against escaping the root.
- **`component`** is the requirement-id prefix for every document in the source.
- **`testResults`** *(optional)* names this source's automated xUnit/JUnit
  report. A relative path is served from the source's own mount — the demo's
  `".results.xml"` on `Docs` is fetched from `/docs/Docs/.results.xml` — while an
  absolute path or full URL is used as-is. It feeds the coverage view; see
  [Test results](#test-results). Omit it for a source with no automated report.

You may list several sources to aggregate multiple folders into one site — for
example a `Docs` guide folder and a separate `API` reference folder, each with
its own component. Names must be unique because they namespace the ids.

### The component feeds requirement ids

`component` is **required** for every source. It is a segment of every composed
requirement id, `R_{COMPONENT}_{GROUP}_{NO}` (upper-cased as a whole). With
component `WD`, a requirement numbered `1` in a group named `nav` becomes
`R_WD_NAV_1`; its test cases compose to `T_WD_{key}`. Authors never write the
component into a document — discovery stamps it onto every document from the
source's configuration, so ids stay consistent across a whole folder. See
[Requirements Traceability](Docs/features/requirements) for how the composed ids
and their traces are built.

If a source is missing a non-empty `component`, the server refuses to start and
prints which source is at fault. This is deliberate: a source with no component
could not compose valid requirement ids, so the failure is loud rather than
silent.

## Test results

WebDocs shows two kinds of test results, and both are stored **inside the source
folder they belong to** — never at the project root — so they travel with the
documents and are scoped to a single source.

**Automated results** come from each source's per-source `testResults` file — an
xUnit/JUnit XML report that your test runner produces. A source names its own
report in `config.json` (see [Sources and components](#sources-and-components));
a relative path is served from that source's mount, so the demo's
`".results.xml"` on `Docs` is fetched from `/docs/Docs/.results.xml`. The browser
fetches it and drives the coverage view; see
[Test Coverage](Docs/features/test-coverage) for how each `<testcase>` is matched
to a requirement or test id. Leave `testResults` unset on a source with no
automated report.

**Manual and run results** are entered in the app and stored server-side in a
hidden sidecar named `.webdoc-tests.json` **inside each source folder**, keyed by
requirement or test id. Because it is a dotfile it is omitted from directory
listings, so a hand-recorded result is never mistaken for a document. The server
reads and writes each source's sidecar through a small JSON API:

| Method | Path | Body | Result |
| ------ | ---- | ---- | ------ |
| `GET` | `/api/tests/<source>` | — | `200` with that source's stored JSON (`{}` if the sidecar is missing or unreadable); an unknown source returns `404`. |
| `PUT` | `/api/tests/<source>` | JSON | Validates the body is JSON, writes `.webdoc-tests.json` into that source's folder, and returns `200` `{ "ok": true }`; a non-JSON body returns `400`, an unknown source `404`. |

Both `.results.xml` and `.webdoc-tests.json` are dotfiles, so neither shows up in
the directory listings the browser builds from a source folder.

## Accounts and access groups

The optional `auth` block turns the library from open to private. **It is off
unless you switch it on**: with no `auth` key, or `"enabled": false`, there is no
sign-in, no CSRF token and no filtering, and anonymous callers read *and* write
everything — the behaviour every earlier version had. For the model these
settings drive, see [Accounts & Access
Control](Docs/features/access-control); for the steps, [Set up
accounts](Docs/how-to/accounts).

```json
"auth": {
  "enabled": true,
  "allowRegistration": false,
  "requireApproval": false,
  "publicRead": false,
  "adminGroups": ["admins"],
  "aclGroups": null,
  "writeGroups": null,
  "defaultGroups": [],
  "propagateVia": ["next"],
  "groups": {
    "staff": { "label": "Staff", "color": "#0ea5e9", "description": "Everyone on the team" },
    "ops":   { "label": "Operations" },
    "admins":{ "label": "Administrators" }
  },
  "usersFile": ".webdoc-auth/users.json",
  "cookieSecure": false,
  "trustedProxies": []
}
```

### Who may do what

| Field | Type | Default | Meaning |
| ----- | ---- | ------- | ------- |
| `enabled` | bool | `false` | Master switch. Everything else is inert while this is false. |
| `allowRegistration` | bool | `false` | Whether visitors may create their own account. |
| `requireApproval` | bool | `false` | Registered accounts start disabled until an administrator enables them. |
| `firstUserIsAdmin` | bool | `false` | Ignored legacy setting. Create the first administrator offline with `bootstrap_admin.py`; registration never grants administrator rights. |
| `publicRead` | bool | `false` | Unrestricted documents are readable **without** signing in. Restricted ones still are not. |
| `adminGroups` | string[] | `["admins"]` | Membership of any of these makes an account an administrator. |
| `aclGroups` | string[] \| null | `null` | Who may create or change an access rule. `null` means the admin groups. This is what stops an author widening their own page's permissions. |
| `writeGroups` | string[] \| null | `null` | Who may modify a document that carries no explicit `write` rule. `null` means any signed-in account. |
| `defaultGroups` | string[] | `[]` | Groups a newly registered account joins. |
| `anonymousGroups` | string[] | `[]` | Groups a *signed-out* visitor is treated as holding. Only meaningful with `publicRead`. |
| `propagateVia` | string[] | `["next"]` | Which metadata relations an access rule is inherited along. Add `"assumes"` to follow prerequisite edges too — a rule then travels from a prerequisite to the pages that assume it, i.e. in reading order, the same direction `next` runs. |

### Declaring groups

`groups` maps a group name to its seed presentation. The name — the map key —
is matched case-insensitively. Seed groups declared here are merged with
dynamic groups stored in `.webdoc-auth/groups.json`, where administrators can
also create, edit (label, colour, description), assign members to, and delete
non-protected groups directly in the Admin Console without restarting.

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `label` | string | The human-readable name shown in the app. Defaults to the group name. |
| `description` | string | Optional note, shown to administrators. |
| `color` | string | A `#rgb` or `#rrggbb` colour for this group's band on the map. Anything that is not a literal hex colour is ignored — the value reaches the browser and is used in CSS. Omit it and a stable colour is derived from the name. |

A group declared here (or created dynamically in `.webdoc-auth/groups.json`)
must exist before it can be assigned to an account, so a typo in an editor or
API payload cannot silently grant unintended membership. Configuration groups
referenced by `adminGroups`, `defaultGroups`, `anonymousGroups`, `aclGroups`, or
`writeGroups` are marked protected and cannot be deleted dynamically.

### Sessions, passwords and cookies

| Field | Type | Default | Meaning |
| ----- | ---- | ------- | ------- |
| `usersFile` | string | `.webdoc-auth/users.json` | The account file, relative to the `config.json` directory. The server refuses to start if it sits inside a served source or app folder. Keep it out of version control. |
| `groupsFile` | string | `.webdoc-auth/groups.json` | Dynamic group store merged with seed `groups` at runtime (created/updated via Admin Console without server restart). Keep outside served sources. |
| `domainsFile` | string | `.webdoc-auth/domains.json` | Project, source, and folder domain ACLs plus delegated Domain Admin assignments. Kept outside served sources. |
| `tokensFile` | string | `.webdoc-auth/tokens.json` | Scoped Bearer API/MCP tokens store (hashes only). Kept outside served sources. |
| `sessionsFile` | string / false | `.webdoc-auth/sessions.json` | Persisted login sessions store (SHA-256 token digests only, `0600`) so sign-ins survive restarts. Set to `false` or `""` to keep sessions strictly in memory. |
| `auditFile` | string | `.webdoc-auth/audit.jsonl` | Append-only JSONL security audit log (auth events, admin doc/ACL changes, deletes, restores, token events). |
| `auditLog` | bool | `true` | Enable JSONL security audit logging. |
| `maxTokenDays` | int | `90` | Maximum lifetime (1–365 days) for newly minted API/MCP Bearer tokens. |
| `authKeyEnv` | string | `"WEBDOC_AUTH_KEY"` | Environment variable holding the 32+ byte secret used to encrypt TOTP secrets at rest in `users.json`. |
| `loginMode` | string | `"password"` | Sign-in method: `"password"`, `"email_otp"` (passwordless one-time email codes), or `"both"`. |
| `totp` | string | `"optional"` | TOTP 2FA policy: `"off"`, `"optional"` (users may opt in), `"admins"` (mandatory for global and domain administrators), or `"required"` (mandatory for every account). Set `WEBDOC_AUTH_KEY` in the environment to encrypt TOTP secrets at rest. |
| `totpIssuer` | string | `siteTitle` | Issuer label shown in authenticator apps during TOTP QR enrollment (defaults to `siteTitle`, or `"WebDocs"`). |
| `otpTtlSeconds` | int | `600` | Email OTP code validity window (60–1800 seconds). |
| `otpCooldownSeconds` | int | `60` | Minimum wait between Email OTP sends per address (5–600 seconds). |
| `otpDigits` | int | `8` | Length of generated Email OTP codes (6–10 digits). |
| `smtp` | object | — | Outbound mail settings for `email_otp` (`sink`: `"smtp"`/`"console"`/`"file"`/`"memory"`, `sinkFile`, `host`, `port`, `starttls`, `useSsl`, `allowInsecureRelay`, `username`, `passwordEnv`, `from`, `fromName`, `timeoutSec`). Accepts an optional `brand` object (`logoFile` inline PNG/JPEG/GIF CID attachment, `logoUrl`, `logoAlt`, `logoWidth`, `siteUrl`, `tagline`, `footerNote`, `bgColor`, `cardColor`, `borderColor`, `textColor`, `mutedColor`, `accentColor`, `accentSecondary`) to style the multipart HTML sign-in email. |
| `sessionIdleMinutes` | int | `0` | Optional idle session timeout (`0` disables idle expiry so logins last the full `sessionMaxHours`; otherwise 5 to 525600 minutes). |
| `sessionMaxHours` | int | `168` | Configurable login lifetime in hours (1 to 8760 hours; default 168 hours / 7 days). |
| `passwordMinLength` | int | `10` | Minimum password length (never below 8). |
| `pbkdf2Iterations` | int | `600000` | Fallback PBKDF2-HMAC-SHA256 cost (`scrypt` is preferred automatically when OpenSSL exposes it). |
| `maxLoginFailures` | int | `8` | Failed sign-ins per account before a lockout. The per-address limit is six times this, so one person's typing cannot lock out a whole office. |
| `lockoutSeconds` | int | `300` | How long a lockout lasts. |
| `cookieSecure` | bool | `false` | Marks the session cookie `Secure`. **Set this true whenever the site is served over HTTPS.** |
| `trustedProxies` | string[] | `[]` | Peers whose `X-Forwarded-For` may be believed, for rate limiting. Empty means never — trusting it from anyone would let a caller mint a new identity per guess. |
| `securityHeaders` | bool | `true` | Send `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options` and `Referrer-Policy`. |
| `contentSecurityPolicy` | string | — | Add directives to the required baseline. A conflicting required directive or a script/style element override that weakens it prevents startup. The baseline permits only same-origin scripts/styles and the hashed theme script, with no `unsafe-inline`. |

Active sessions are stored by SHA-256 digest in `sessionsFile` (`0600`) so sign-ins
survive restarts for their configured `sessionMaxHours` lifetime. Set `"sessionsFile": false`
to keep sessions strictly in memory so restarts sign everyone out.

## Global deployment policy

| Top-level field | Default | Meaning |
| --- | --- | --- |
| `readOnly` | `false` | Refuse every method except GET/HEAD with 405 before routing; omit mutation/registration and runner modules. Published in `site.json`; the browser omits all mutation controls. `--read-only` also enables it. With accounts enabled, public reading of unrestricted documents is enabled. |
| `allowedHosts` | loopback names with the listening port | Exact authorities, e.g. `["docs.example:443"]`; IPv6 uses brackets. Configure the Host your reverse proxy forwards. Unknown or duplicated Hosts are refused before routing. |
| `maxDocBodyBytes` | `2097152` | Document upload ceiling (2 MiB), configurable from 1 byte to 16 MiB. |
| `maxImageBodyBytes` | `16777216` | Image upload ceiling (16 MiB), configurable from 1 KiB to 32 MiB. |
| `maxSourceDiskBytes` | `536870912` | Per-source disk quota for browser/MCP writes (512 MiB; `0` disables). |
| `maxRevisionsPerDoc` | `30` | Maximum `.webdoc-history/` revision snapshots retained per document (0–500). |
| `maxWorkers` | `32` | Bounded HTTP worker thread pool size (4–256). |
| `maxConnectionsPerIp` | `64` | Concurrent socket ceiling per client IP (4–512). |
| `servedOverHttps` | `false` | Explicit operator assurance that users access HTTPS; enables HSTS and forces `auth.cookieSecure`. Never inferred from an untrusted forwarded header. |

COOP, CORP and Permissions-Policy accompany the existing security headers. XML
results shown to people without run rights omit runner text, paths and arbitrary
properties. `runTests.env` is the complete explicit runner environment; nothing
is inherited from the server. Add literal PATH/SystemRoot/tool variables there
only when the configured runner requires them. Prefer absolute command paths.
On Windows a runner and everything it starts end with the server, even a runner
that is still starting when the server is stopped: before its first run the
server joins a kill-on-close job of its own, which every child is born into.

The index parser runs in a separate process with a 350 ms parse/IPC deadline and
a bounded three-second cold worker startup. Timeout, malformed input or marker
limits produce an administrator-only empty index entry. The watcher uses the
same parser. Repair and edit the file to reindex it after a limit refusal.

## The server

`serve.py` is a static file server written against the Python standard library
only — `http.server`, `json`, `os`, `urllib`, `argparse`, `mimetypes`. There are
no third-party packages to install; any Python 3 interpreter can run it.

Run it from the project root:

```bash
# defaults: reads ./config.json, serves on 127.0.0.1:8000
python serve.py

# choose a port
python serve.py --port 8000

# point at a different config, bind all interfaces
python serve.py --config other.json --host 0.0.0.0
```

The command-line flags:

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--config` | `$WEBDOC_CONFIG` or `./config.json` | Path to the configuration file (falls back to the `WEBDOC_CONFIG` environment variable). |
| `--host` | `127.0.0.1` | Interface to bind. |
| `--port` | `8000` | TCP port to listen on. |
| `--read-only` | `false` | Force global read-only mode regardless of `config.json`. |

On start it prints the site title and every mount, e.g.
`mount /docs/Docs/  ->  <folder>`, then serves until interrupted with `Ctrl+C`.

### What the server does and does not do

The server does three things and nothing more:

- Serves the browser app (`app/`) at the web root, forcing correct content types
  so ES modules load even where the OS mis-maps `.js`.
- Answers `GET /site.json` with the resolved configuration — the site title,
  default document, theme, enabled `plugins`, and each source as
  `{ name, url, component, testResults }`, where `testResults` is the resolved
  URL of that source's automated report (or `null`) — which is how the browser
  learns the component for requirement ids, where to fetch automated results, and
  which renderer plugins to load.
- Mounts each source under `/docs/<name>/`. A request for a **file** returns the
  raw bytes; a request for a **directory** returns a JSON listing of its
  entries, which is how the browser discovers documents and builds the tree.

It also accepts two writes, so the app can save without a separate backend:

- `PUT /api/tests/<source>` with a JSON body records that source's manual and run
  results into its hidden `.webdoc-tests.json` sidecar inside the source folder
  (see [Test results](#test-results)), returning `200` on success, `400` if the
  body is not JSON, and `404` for an unknown source.
- `PUT /docs/<source>/<path>.md` with a raw Markdown body writes a document —
  this is how the in-app WYSIWYG editor saves. Only `.md` paths are accepted
  (anything else returns `400`); it returns `201` when it creates a new file and
  `200` when it overwrites an existing one. Overwrites save a previous-revision
  snapshot under `.webdoc-history/`, and `DELETE` soft-deletes into
  `.webdoc-trash/`.
- **Admin Console & Trash APIs** (when `auth.enabled` is true, for global
  administrators and scoped Domain Administrators, CSRF-protected):
  `GET /api/admin/docs` lists accessible indexed documents with declared and
  effective group/user ACLs; `POST /api/admin/docs/create`,
  `POST /api/admin/docs/access`, and `POST /api/admin/docs/delete` create
  documents, update per-document group/user permissions atomically without
  altering the body, and soft-delete documents; `GET /api/trash/<source>` and
  `POST /api/trash/<source>/restore` list and restore soft-deleted documents
  within the administrator's scope; `GET /api/admin/groups` and
  `POST /api/admin/groups/{create,update,delete,members}` manage dynamic access
  groups stored in `.webdoc-auth/groups.json` (merged with `config.json` seed
  groups, while protecting configured `adminGroups`, `defaultGroups`,
  `anonymousGroups`, `aclGroups`, and `writeGroups`); and
  `GET /api/admin/domains`, `POST /api/admin/domains/access`, and
  `POST /api/admin/domains/admins` manage project-, source-, and folder-level
  permissions plus delegated Domain Administrators stored in
  `.webdoc-auth/domains.json`. Changes take effect immediately without
  restarting the server (configurable paths: `auth.groupsFile` and
  `auth.domainsFile`, defaulting next to `usersFile` in `.webdoc-auth/`).

To let the library scale to tens of thousands of documents, the server also builds
a lightweight **SQLite index** of each document's metadata, headings, in-body
links, and requirement/test blocks — using standard-library `sqlite3` on a
background thread, cached in a disposable `.webdoc-index/` folder. It exposes
read-only `GET /api/index/…` endpoints (search, the tree, the map graph, coverage,
and link resolution) that the browser uses instead of loading every document at
start-up, and it updates the index incrementally on each save. Crucially the server
still performs **no Markdown rendering**: it extracts only lightweight index data
and never turns a document body into HTML. Parsing, sanitizing, numbering,
highlighting and drawing the map all still happen client-side. See
[Performance & Scale](Docs/reference/performance) for the index and the sizes it
supports.

Requests are path-traversal guarded — a URL cannot escape its source folder — and
dotfiles are omitted from listings.

## Editing configuration

Because the browser reads the configuration from `/site.json` at load time,
changing `config.json` takes effect on the next reload; restart the server if you
changed a source path or component so the new mounts and `/site.json` are picked
up. Adding a document requires no configuration change at all — save the `.md`
file inside a configured source folder and reload. For the shape of that file,
return to the [Authoring Reference](Docs/reference/authoring).
