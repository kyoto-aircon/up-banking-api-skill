#!/usr/bin/env python3
"""Up Banking API client — wraps the most common queries."""

import json
import hashlib
import os
import sys
import tempfile
import urllib.request
import urllib.error
from datetime import datetime, timezone
from urllib.parse import urlencode

BASE = "https://api.up.com.au/api/v1"


def _token():
    """Token from the Hermes-injected environment only.

    Deliberately no credentials-file parsing: Hermes' skill scanner hard-blocks
    community skills that read its config files, and the env var is the
    supported interface for both sessions and standalone runs.
    """
    tok = os.environ.get("UP_BANKING_PAT")
    if tok:
        return tok
    print(
        "error: UP_BANKING_PAT is not set. Store it with "
        "`hermes config set UP_BANKING_PAT <token>` (applies to new sessions), "
        "or export UP_BANKING_PAT for a standalone run.",
        file=sys.stderr,
    )
    sys.exit(1)


def _req(path: str) -> dict:
    tok = _token()
    url = BASE + path
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        print(f"error: HTTP {e.code} — {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"error: request failed — {e.reason}", file=sys.stderr)
        sys.exit(1)


def _req_paginated(path: str, limit: int = 1000, use_cache: bool = True) -> list:
    """Fetch ALL results following links.next, up to `limit`."""
    import time

    cache = None
    if use_cache:
        cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "up-banking-api")
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        os.chmod(cache_dir, 0o700)
        cache_key = hashlib.sha256((path + f":{limit}").encode()).hexdigest()[:16]
        cache = os.path.join(cache_dir, cache_key)
        age = time.time() - os.path.getmtime(cache) if os.path.exists(cache) else None
        if age is not None and age < 900:  # 15 min TTL
            with open(cache) as f:
                return json.load(f)

    tok = _token()
    all_data = []
    next_url = BASE + path
    while next_url and len(all_data) < limit:
        req = urllib.request.Request(next_url, headers={"Authorization": f"Bearer {tok}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp_data = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            print(f"error: HTTP {e.code} — {body}", file=sys.stderr)
            sys.exit(1)
        except urllib.error.URLError as e:
            print(f"error: request failed — {e.reason}", file=sys.stderr)
            sys.exit(1)
        all_data.extend(resp_data.get("data", []))
        next_url = resp_data.get("links", {}).get("next") or ""

    all_data = all_data[:limit]

    if use_cache and cache:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(cache))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(all_data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, cache)
        except BaseException:
            os.unlink(tmp)
            raise
    return all_data


def _cmd_accounts(json_output=False, use_cache=True):
    data = _req_paginated("/accounts", limit=100, use_cache=use_cache)
    if json_output:
        print(json.dumps(data, indent=2))
        return
    for acct in data:
        a = acct["attributes"]
        bal = a["balance"]["value"]
        print(f"{acct['id']:36s}  {a['displayName']:20s}  ${bal:>8}  {a['accountType']}")


def _cmd_transactions(account_id=None, since=None, until=None, category=None,
                      status=None, page_size=100, limit=1000, use_cache=True, json_output=False):
    """Fetch transactions with filters, following pagination."""
    path = f"/accounts/{account_id}/transactions" if account_id else "/transactions"

    def _day_bound_utc(date_str, end_of_day):
        try:
            d = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            print(f"error: date must be YYYY-MM-DD, got '{date_str}'", file=sys.stderr)
            sys.exit(1)
        if end_of_day:
            d = d.replace(hour=23, minute=59, second=59)
        return d.astimezone().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    params = {}
    if since:
        params["filter[since]"] = _day_bound_utc(since, False)
    if until:
        params["filter[until]"] = _day_bound_utc(until, True)
    if category:
        params["filter[category]"] = category
    if status:
        params["filter[status]"] = status
    params["page[size]"] = page_size
    path = path + "?" + urlencode(params)

    data = _req_paginated(path, limit=limit, use_cache=use_cache)
    if json_output:
        print(json.dumps(data, indent=2))
        return
    for t in data:
        a = t["attributes"]
        amt = a["amount"]["value"]
        desc = a["description"]
        st = a["status"]
        dt = a.get("settledAt") or a.get("createdAt", "")
        print(f"{dt[:10] if dt else 'pending':10s}  ${amt:>8}  {st:7s}  {desc}")


def cmd_ping():
    data = _req("/util/ping")
    mid = data.get("meta", {}).get("id", "?")
    print(f"pong — {mid}")


def cmd_notes(use_cache=True, json_output=False):
    """List transactions carrying a user note (the `message` field).

    `message` is the account holder's own annotation from the Up app, not bank
    data. It usually names the real vendor, the purpose, the recipient, or a
    claim reference, so it is worth reading before asking anyone what a charge
    was. The formatted `transactions` table deliberately stays terse and does
    not include it; this command is how you see notes.
    """
    data = _req_paginated("/transactions?page%5Bsize%5D=100", limit=1000, use_cache=use_cache)
    rows = [t for t in data if (t["attributes"].get("message") or "").strip()]
    if json_output:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("(no transactions carry a note)")
        return
    for t in rows:
        a = t["attributes"]
        amt = a["amount"]["value"]
        rel = t.get("relationships", {}).get("category", {}).get("data")
        cid = rel["id"] if rel else "uncategorised"
        dt = (a.get("settledAt") or a.get("createdAt", ""))[:10]
        print(f"{dt:10s}  ${amt:>8}  {a['status']:7s}  {cid:22s}  {a['description'] or ''}")
        print(f"    note: {a['message']}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: up_client.py <ping|accounts|account|transactions|categories|notes|webhooks> [--account-id <id>] [--page-size <n>] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--category <slug>] [--status SETTLED|HELD] [--limit N] [--no-cache] [--json]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    account_id = None
    page_size = 100
    limit = 1000
    since = None
    until = None
    category = None
    status = None
    use_cache = True
    json_output = "--json" in sys.argv

    def _get_arg(flag):
        if flag in sys.argv:
            idx = sys.argv.index(flag)
            if idx + 1 < len(sys.argv):
                return sys.argv[idx + 1]
        return None

    def _get_int_arg(flag, default):
        val = _get_arg(flag)
        if val:
            try:
                return max(1, int(val))
            except ValueError:
                print(f"error: {flag} must be a number", file=sys.stderr)
                sys.exit(1)
        return default

    account_id = _get_arg("--account-id")
    since = _get_arg("--since")
    until = _get_arg("--until")
    category = _get_arg("--category")
    status = _get_arg("--status")
    page_size = _get_int_arg("--page-size", 100)
    limit = _get_int_arg("--limit", 1000)
    if "--no-cache" in sys.argv:
        use_cache = False

    if cmd == "ping":
        cmd_ping()
    elif cmd == "accounts":
        _cmd_accounts(json_output, use_cache)
    elif cmd == "account":
        if not account_id:
            print("error: --account-id is required for the account command", file=sys.stderr)
            sys.exit(1)
        data = _req(f"/accounts/{account_id}")
        acct = data.get("data", {})
        if not acct:
            print(f"error: account '{account_id}' not found", file=sys.stderr)
            sys.exit(1)
        if json_output:
            print(json.dumps(acct, indent=2))
            sys.exit(0)
        a = acct["attributes"]
        bal = a["balance"]["value"]
        print(f"ID:       {acct['id']}")
        print(f"Name:     {a['displayName']}")
        print(f"Balance:  ${bal}")
        print(f"Type:     {a['accountType']}")
        print(f"Created:  {a['createdAt'][:10]}")
    elif cmd == "transactions":
        _cmd_transactions(account_id, since, until, category, status,
                          page_size, limit, use_cache, json_output)
    elif cmd == "categories":
        data = _req_paginated("/categories", limit=200, use_cache=use_cache)
        if json_output:
            print(json.dumps(data, indent=2))
        else:
            for cat in data:
                print(f"{cat['id']:36s}  {cat['attributes'].get('name','')}")
    elif cmd == "notes":
        cmd_notes(use_cache, json_output)
    elif cmd == "webhooks":
        data = _req_paginated("/webhooks", limit=100, use_cache=use_cache)
        if json_output:
            print(json.dumps(data, indent=2))
        else:
            for wh in data:
                a = wh["attributes"]
                print(f"{wh['id']:36s}  {a.get('url','')}  active={a.get('isActive', False)}")
    else:
        print(f"error: unknown command '{cmd}'", file=sys.stderr)
        sys.exit(1)
