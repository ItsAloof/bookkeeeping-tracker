# Tracker API v1 (read-only)

Lets another app read clients, accounts and monthly statuses and balances. It can't change anything.
The database tables may change; what's described here won't, except for new fields being added. Ignore fields you don't know.

## Get a token

Each app gets its own token. In the tracker's folder on the PC that runs it:

```bash
python app.py --new-token "bookkeeping app"      # on Windows: py -3 app.py --new-token "bookkeeping app"
python app.py --list-tokens
python app.py --revoke-token "bookkeeping app"
```

- The token is printed once. Only a hash is kept, in `data/api-tokens.json`.
- Creating and revoking take effect right away, with no restart.
- If you set `TRACKER_DATA_DIR` for the server, set it for these commands too.
- A token opens only `/api/v1`. The browser password doesn't work here, and a token doesn't open the page.
- Keep the token out of your app's code and git, for example in an environment variable.

Until you create a token, the API refuses every request. Apps on the same PC should use `http://localhost:8000`.
If the tracker is reachable through Tailscale Funnel, `/api/v1` is too, protected by the token.

## Example

```python
import json, os, urllib.request

BASE = "http://localhost:8000/api/v1"

def get(path):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {os.environ['TRACKER_API_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)

for client in get("/clients")["clients"]:
    for account in get(f"/clients/{client['id']}/accounts")["accounts"]:
        for p in get(f"/accounts/{account['id']}/periods?year=2026")["periods"]:
            if p["active"] and p["ending_balance_cents"] is not None:
                print(client["name"], account["name"], p["month"], p["ending_balance_cents"] / 100)
```

## Conventions

- **Ids** are permanent. Names can change, so store the id.
- **Money** is a whole number of cents (`12550` is $125.50), or `null` when not entered.
- **Months** are `YYYY-MM`, dates are `YYYY-MM-DD`.
- **Errors** return `{"error": "message"}`: 400 bad parameter, 401 missing or wrong token, 403 no password is set and the
  request isn't from this computer, 404 unknown id or address, 405 not a GET, 503 no database yet or it needs upgrading
  (open the tracker in a browser once).

## Endpoints

### `GET /api/v1`

`{"api": "v1", "data_version": "8ab03c…"}`. `data_version` changes whenever the tracker saves, so an app can check it cheaply before fetching again.

### `GET /api/v1/clients`

`{"clients": [...]}`. Add `?include_archived=true` for archived clients.

| Field | Meaning |
|---|---|
| `id`, `name`, `notes` | |
| `archived` | true / false |
| `tracking_starts` | First month tracked, or `null` |

### `GET /api/v1/clients/{id}/accounts`

`{"client": {...}, "accounts": [...]}`, bank accounts first.

| Field | Meaning |
|---|---|
| `id`, `client_id`, `name`, `institution`, `last4`, `notes` | |
| `type` | `checking`, `savings`, `money_market`, `other_bank`, `credit_card`, `line_of_credit`, `loan`, `other_liability` |
| `group` | `bank` or `liability` |
| `opened`, `closed` | First and last month tracked, or `null` |
| `has_gl`, `has_checks` | Whether the account has a general ledger / check register |
| `closing_day` | Statement closing day, or `null` for month-end |
| `closes_following_month` | true if a month's statement closes in the next month |

### `GET /api/v1/accounts/{id}/periods?year=2026`

`{"account": {...}, "year": 2026, "gl_tracked": true, "periods": [12 months]}`. `year` is required.
`gl_tracked` is false if the account has no GL or the client is marked "No GL" that year. All 12 months are always listed.

| Field | Meaning |
|---|---|
| `month` | `2026-01` … `2026-12` |
| `closing_date` | Date that month's statement closes |
| `active` | false before the client or account starts, or after the account closes |
| `no_activity` | true if marked "No activity this month" |
| `statement_status`, `gl_status` | `not_received`, `received`, `scanned`, `entered_no_scan`, `entered`. `gl_status` is `null` when the GL isn't tracked |
| `reconciled`, `reconciled_on` | Whether and when it was marked reconciled |
| `reconciliation_state` | See below |
| `beginning_balance_cents` | As entered, or else the previous month's ending balance |
| `beginning_balance_source` | `entered`, `carried` or `null` |
| `ending_balance_cents` | Statement ending balance |
| `gl_balance_cents` | Books ending balance; `null` when the GL isn't tracked |
| `difference_cents` | Statement minus books, or `null` if either is missing |
| `note` | The month's note |

`reconciliation_state` matches the colors on the grid:

| Value | Meaning |
|---|---|
| `open` | Not reconciled |
| `done` | Reconciled, nothing outstanding |
| `needs_scan` | Reconciled, but a document still needs scanning |
| `provisional` | Reconciled from the bank statement; the GL isn't entered and it isn't confirmed all set |
| `needs_review` | Reconciled before the GL was entered, and the GL has since come in |
| `statement_missing` | Marked reconciled, but the statement isn't entered |
