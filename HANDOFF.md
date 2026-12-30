# Handoff: Reconciliation Tracker

Status as of 2 December 2026. Read this first, then `README.md`.

## What this is

A tracker for a bookkeeper's client work. For every client it tracks:

- **Bank and liability accounts:** each month's statement, general ledger (GL) and reconciliation status, with balances.
- **Check registers:** checks by series (e.g. 1000s handwritten, 5000s payroll), entered / cleared / void, kept in line with QuickBooks Online (QBO) exports.
- **Weekly payroll:** reports entered from the payroll service, tied to the quarterly Forms 941 and NYS-45 and the year-end W-3.
- **Letters to clients:** missing-items reports, now that the owner contacts more clients directly.

It started as a Gemini-generated single HTML page. It's now a small app in the GitHub repo `ItsAloof/bookkeeeping-tracker` (public; the triple "e" is in the real name). The owner runs it on their own PC and reaches it from work and from their phone.

**Long-term goal:** the tracker becomes the data store (progress plus monthly beginning and ending balances) for the owner's separate **Python bookkeeping app**, which builds reconciliation reports and summaries. The two must stay **fully independent**. The bookkeeping app should talk to the tracker through an API, never by sharing code or opening its database file. See the section on the future API.

## Ground rules

- **Client data never leaves the owner's machines.** Don't upload or commit it, and don't ask for samples, even scrubbed ones. `.gitignore` covers `*.db`, `*.csv`, `*.xlsx`, `*.pdf` and `data/`. Build test data with **File → ✨ Add sample clients** or synthetic rows.
- **Privacy over convenience.** No third-party hosting or storage of the data. Tailscale was chosen for that reason.
- **The work computer can't take new software.** It's monitored by a third-party security provider for the remote sessions where client data lives. No Tailscale or other background network programs on it; it reaches the tracker through Tailscale Funnel in a browser.
- **Browsers:** Firefox at home and Chrome at work. Test both kinds where it matters. Firefox has no File System Access API, which only matters in file mode.
- **Commits:** the owner is fine with pushing straight to `main`. A push goes live on their PC automatically once CI passes (see Deployment), so only push work that's been tested.

## Architecture

```
index.html         The whole app (~4,900 lines, one inline <script>). Runs SQLite in the browser via sql.js.
app.py             Python standard-library WSGI server: serves the page and stores the database file. No pip packages.
api.py             Read-only /api/v1 for other apps (see docs/api.md). app.py calls it; it never imports app.py.
updater.py         Runs app.py, restarts it if it crashes, pulls new commits from GitHub once CI passes, then restarts.
start-tracker.bat  Windows launcher (runs updater.py). The owner starts the tracker with this.
fun/3dfun.html     A just-for-fun three.js page at /3dfun. Independent; delete fun/ and the marked block in app.py to remove it.
tests/test_server.py  Server tests (unittest, standard library only).
.github/workflows/ci.yml  CI: Python 3.10 and 3.13 unit tests, plus a `node --check` of the page's script.
Dockerfile, .dockerignore, requirements.txt (empty)  Optional container route; not used by the owner.
```

### How data flows

- **The browser owns the data logic.** The page loads the whole SQLite file from the server, runs every query in sql.js, and after each change uploads the **whole file** back (`PUT /api/db`). The server never interprets the data; it only checks that it's a real SQLite file containing the tracker's tables.
- **Versions:** every save sends `If-Match` with the version it was based on.
  - A mismatch returns 409, and the page loads the newer copy. The user's version is kept as an Undo step.
  - A missing `If-Match` returns 428. `'*'` forces the save.
  - `norm_tag()` strips weak `W/"..."` ETags, which the Tailscale proxy adds.
- **Live sync:** each tab checks `/api/info` every 4 seconds while visible, and right away on focus.
  - A new `etag` means another tab or device saved; the page loads that copy, keeping an Undo step.
  - A new `page` version means an update was installed; the page shows a "Reload now" banner.
- **Offline:** if the server can't be reached, the page keeps working on its copy in IndexedDB.
  - `dbCache` holds the database and `dbCacheMeta` holds `{tag, dirty}`. The dirty flag survives closing the tab.
  - Saves that hit network errors or 502/503/504 switch the page to "Reconnecting…".
  - A failed `/api/info` check only counts after **3 misses over at least 6 seconds**. Funnel's first request after idle is often reset, and this stops false alarms.
  - On reconnect, unsent changes are uploaded against their original version. If the server copy changed meanwhile, the page loads it and keeps the offline version as an Undo step.
- **Database download:** retries up to 5 times. From the third try it asks for `?plain=1` (uncompressed). If all tries fail, it opens the browser's copy in reconnecting mode.
- **Compression:** `GET /api/db` is gzipped when the browser accepts it. Saves are gzipped with `CompressionStream` and sent with `Content-Encoding: gzip`. The server unpacks uploads with a 64 MB cap and refuses unknown encodings.
- **Backups:** the server writes atomically and keeps rolling backups in `data/backups/` (at most one per 30 minutes of editing, 60 kept). `GET /api/backups` lists them.
- **Sign-in:** a login page (`login.html`, `auth.py`), only when `TRACKER_PASSWORD` is set. Username `tracker`, or `TRACKER_USER`. Sessions are a cookie plus hashed tokens in `data/sessions.json`, so they survive restarts. An open tab whose sign-in ends treats it like being offline and asks to sign in again (`signInNeeded()` in `index.html`). HTTP Basic still works for `/api/`. With no password, only the PC itself can connect.
- **sql.js** comes from a CDN and is cached in `data/vendor/`, served at `/vendor/`.

### Database schema (`SCHEMA_VERSION = 5`, in `index.html`)

On load, `migrate()` and `ensureColumn` upgrade older files automatically.

| Table | What it holds |
|---|---|
| `settings` | Key/value app settings (see below). |
| `clients` | `uuid`, `name`, `notes`, `archived`, `start_ym` (nothing expected before this month). |
| `accounts` | One row per account of a client: `uuid`, `client_id`, `type`, `institution`, `last4`, `opened`, `closed`, `has_gl`, `has_checks`, `closing_day`, `close_next` (1 = month M's statement closes on the closing day of M+1, so no year-end carry-over), `arrival_days`, `sort_order`. |
| `periods` | One row per account per month (`month` is 0–11): `stmt_status`, `gl_status`, `reconciled`, `reconciled_on`, `begin_bal` (NULL = carry forward), `end_bal`, `gl_bal`, `note`, `skipped`. **Money is stored as integer cents.** |
| `check_series`, `checks` | Check series per account. Check `state` is `entered`, `cleared` or `void`, with `entered_ym` and `cleared_ym`. |
| `payroll_setup`, `payroll_runs` | Weekly payroll per client; each pay date has a status. |
| `payroll_quarters`, `payroll_years` | Quarterly 941 / NYS-45 filed and tied flags with wages; the year-end W-3. |

- **Account types:** banks are `checking`, `savings`, `money_market` and `other_bank`; liabilities are `credit_card`, `line_of_credit`, `loan` and `other_liability`. `groupOf()` gives the group.
- **Statement / GL statuses**, in rank order: `not_received` → `received` → `scanned` → `entered_no_scan` → `entered`.
- **Payroll statuses:** `not_received`, `received`, `entered`, `tied`, `none`.
- **Stable IDs:** clients, accounts, check series and payroll setups each have a `uuid`, so names can change safely. **Use the uuids in any API.**

**Settings keys:**
- `report_profile`: the owner's details. Preparer, firm, contact line, firm phone, email and address, signature, `respondDays`, and **`greeting`** (default `Dear {contactFirst},`).
- `client_report:<uuid>`: each client's contact details. `contact`, `contactFirst`, `salutation` (that client's own greeting, may use variables), `contactPhone`, `contactEmail`, `contactAddress`, and the legacy report template.
- `r2_templates`: the new report editor's templates. `{default, list:[{id, name, base, values}]}`.
- `r2_client:<uuid>`: a client's template choice and overrides. `{template, overrides:{[tplId]:{...}}}`.
- `beta`: `'1'` or `'0'`. `report_logo`: a data URL.

## Features that exist today

- **Clients and accounts:** a builder for new clients, bank and liability accounts grouped separately, a per-account GL switch, opened and closed months, statement closing day, and a client start month. Months before an account opens or after it closes are ignored.
- **Monthly grid:** statement, GL and reconciled status per month, balances, notes, a "no activity" skip, bulk updates, progress bars, and overdue statements based on closing day plus expected arrival days.
- **Check registers:** multiple series, bulk entered / cleared / void, and an outstanding-checks view. QBO import matches "Transaction List by Account" CSV columns (`Num`, "Voided" in the description, Cleared = uncleared / cleared / reconciled). It shows a plan and flags conflicts before applying.
- **Payroll tracker:** weekly runs from a start date, and quarter and year-end filings with tie-out amounts.
- **Undo** with labeled steps (Ctrl+Z), **CSV export and import**, backup download, and replacing the server copy with a .db file.
- **Reports:**
  - **Legacy report:** the original.
  - **New report editor:** shown when Settings → **Try beta features** is ticked, with a BETA badge in the top bar.
    - Built from three layers: built-in values, then the template, then client overrides.
    - **Header:** logo, firm block and recipient.
    - **Letter:** intro, lead text and closing.
    - **Item lines:** text per kind of missing item, built from `{variables}` with autocomplete.
    - **Sections:** each can be turned on or off. Bullets can be checkbox, dot, number or none, and layouts are by section, by account or one list.
    - **✕ exclude:** removes an item from the current letter only and is never saved.
    - **Saving:** **Save for this client** (solid green) or **Save to template** (green outline), with amber unsaved-change markers and a warning before closing.
    - **Copy for email:** fills in To, Subject and Body.
    - **Manage templates:** duplicate, rename, delete and set the default.
    - Print styles, a mobile layout, and a **Use legacy report** button.
- **Greeting:** `{salutation}` uses the client's own greeting from Edit client, else the default greeting in Settings, else `Dear {contactFirst},`.

## Deployment (the owner's setup)

- **Runs on the owner's Windows PC** with `start-tracker.bat`, which runs `updater.py`, which runs `app.py`.
- **The password is a Windows user environment variable,** `TRACKER_PASSWORD`. The tracker only reads it at start-up, so restart after changing it.
- **Reached from outside through Tailscale Funnel** at a `*.ts.net` address. Funnel can't use a custom domain. The owner decided against a forwarded domain, Cloudflare and Vercel because of third-party decryption.
- **Updates:** `updater.py` polls GitHub every 5 minutes. When `main` has new commits and CI for that commit has passed, it runs `git pull --ff-only` and restarts `app.py`. Open tabs then show "Reload now". **Pushing to `main` deploys to the owner's PC about 5 minutes after CI passes**, and a failing CI blocks the update.

### Known issues

- **Funnel's first request after idle** is slow or reset, which can show up as a connection reset or a 502. The page now absorbs this with retries, a "Reconnecting…" state and offline work.
- **The owner turned down** installing Tailscale on the work computer and a keep-warm ping.

## How to test

- **Server:** run `python -m unittest discover -s tests`. It covers sign-in, saving and loading with versions, 409/428, bad uploads, backups, weak ETags, vendor paths and gzip both ways.
- **Page syntax:** extract the inline `<script>` and run `node --check` on it; CI does the same.
- **End to end:** headless Chromium with Playwright against a local server, e.g. `TRACKER_DATA_DIR=/tmp/e2e python app.py --port 8800`. Load test data with File → ✨ Add sample clients.
  - Earlier sessions used throwaway scripts for live sync between two tabs, offline and reconnect (blocking `/api/**` with `page.route`), 502 retries, the report editor flows, saving and close warnings, and greetings. **None of those scripts are in the repo.** Adding a `tests/e2e/` folder would be a good early task.
  - sql.js must already be in `<data dir>/vendor/` when the sandbox has no CDN access. It can be cloned from the `gh-pages` branch of `sql-js/sql.js`.
- **Live in the browser:** the page exposes `mutate(label, fn)`, `run(sql, params)`, `one(sql)`, `exportBytes()`, `undo()`, `setSetting()`, `clientReportPrefs(c)` and `reportProfile()` on `window`. They're handy for test setup.

## Roadmap

### Report editor, planned with the owner

- **Part 2: tabbed settings.**
  - Rename "Edit client" to **Client settings**, with tabs: General, Contacts, Reports & letters, Payroll.
  - Global **Settings** gets tabs too.
- **Part 3: sending and history.**
  - **Mark as sent:** a per-client history of letters, enabling `{lastSent}` and automatic second-request wording such as "{secondRequest}".
  - **Custom variables.**
  - Optionally, "also mark as Received?" when an item is ✕'d.
- Eventually, make the new editor the default and retire the legacy report.

### Multi-user and session (noted, not designed)

- A **read-only view** when someone else is already in the file.
- An **idle timeout.**
- Both should be set in the **server config**, not in the app's Settings.

### Future API for other apps (the bookkeeping app first)

The goal is that other apps use the tracker's data **without being tied to it**. Each app runs and deploys on its own and only depends on a documented, versioned HTTP API. **Step one is built:** the read-only `/api/v1` in `api.py`, described in `docs/api.md`, covers clients, accounts and periods with a hashed Bearer token per app. Tokens are managed on the page (**File → API for other apps**, which also shows `docs/api.md`) or with `python app.py --new-token NAME`. The page uses `/api/tokens` and `/api/docs` (`manage()` in `api.py`), which need the browser sign-in plus an `X-Tracker: 1` header that other sites can't send; keep that check if the sign-in changes. Its status rules are Python twins of `recKind()`, `balanceInfo()`, `yearAcc()`, `isActiveMonth()` and `closeDate()` in `index.html`; change both together. If `SCHEMA_VERSION` goes up and the API needs the new columns, raise `MIN_SCHEMA` too. Check registers, payroll and writes are still to do. The original plan:

1. **The server reads the data itself.** Today `app.py` only stores the file. An API means `app.py` opens `data/tracker.db` with Python's `sqlite3`, read-only to start.
2. **Start with read-only, versioned endpoints**, keyed by `uuid`:
   - `GET /api/v1/clients`
   - `GET /api/v1/clients/{uuid}/accounts`
   - `GET /api/v1/accounts/{uuid}/periods?year=` for statuses plus begin, end and GL balances. Return dollars or cents, and say which in the API docs.
   - Later: check registers and payroll.
   - Keep `/api/v1` **separate from the database schema**, so the tables can change without breaking callers. Write the contract down, e.g. as an OpenAPI file in the repo.
3. **Separate credentials per app.** Each calling app gets its own API token (`Authorization: Bearer …`), stored hashed in the server config with read or write scope. Not the browser's Basic-auth password. Tokens can then be revoked per app.
4. **Writes come later and need care,** because the browser currently uploads the whole file.
   - A server-side write must run as an SQL transaction on the file and change its version (ETag). Open tabs then pick it up through live sync.
   - A browser save based on the old version gets a 409 and reloads, which is the right behaviour.
   - Rules that live in JavaScript would need a Python twin or a move to the server: status order, carry-forward beginning balance, skipped months, closing-day overdue. Write-back of balances from the bookkeeping app is the likely first write.
   - Longer term, consider moving more logic server-side, so the browser and outside apps share one source of truth.
5. **Network:** the bookkeeping app runs on the owner's machines. Calls stay on `localhost` or the tailnet, and the data stays local.

## Session history, briefly

1. **Gemini page to SQLite app:** replaced the CSV-based Gemini page with an SQLite app, split bank and liability accounts, and fixed progress bars.
2. **Tracking features:** added closing days, start months, GL switches, check registers with QBO import, and the payroll tracker.
3. **Server and updates:** moved to the repo, added the Python server, Tailscale Funnel, CI and the auto-updater.
4. **Live sync:** two tabs or devices stay in step, with Undo across them.
5. **Beta report editor:** the new editor and its fixes. A dot-bullet CSS clash made lists lay out in a row, the mobile layout was fixed, and saves got clearer buttons and warnings.
6. **Reliability:** offline work with automatic sync-up, compression, 502 retries, and no false "Reconnecting".
7. **Greeting:** default greeting setting (`Hello {contactFirst},`), and CI moved to Python 3.10 / 3.13 because GitHub dropped 3.9.
