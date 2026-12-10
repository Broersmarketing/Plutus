#!/usr/bin/env python3
"""What this project is connected to: every account's data route, and every outside service that is switched on.

Usage: python tools/connections.py [--as-of YYYY-MM-DD] [--db PATH]

accounts   per account: how its data arrives (file import, live sync, manual entry), the date of its latest
           data and whether that is out of date.
services   every outside service a setting in .env can switch on: whether it is on, what it may do, what
           leaves this Mac when it runs, and how to revoke it. Only the NAMES of settings are read and
           shown, and whether each has a value: never the value itself.
Nothing here can trade, pay or move money: every service below is read-only towards your bank, broker and
exchange, or only sends you a message. Output: JSON. No amounts.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import mcp_server, schedule  # noqa: E402
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db, output_delivery as delivery  # noqa: E402

# name, settings that must all have a value, a setting that must say yes (or None), scope, what leaves, revoke
SERVICES = [
    ("Bitvavo balance sync", ["BITVAVO_API_KEY", "BITVAVO_API_SECRET"], None,
     "read balances and prices (GET only); the key must have the View right only",
     "signed read requests for your own balance; nothing from the ledger",
     "delete the API key at Bitvavo (Settings > API)"),
    ("Lightyear sync (MCP)", ["LIGHTYEAR_CLIENT_ID"], None,
     "read the account, holdings, cash and activity through Lightyear's MCP server; signed in with the "
     "account:read scope only (a token that can write is refused) and limited in code to four read tools",
     "the requests for your own account; nothing from the ledger",
     "revoke this program in the Lightyear app (connected apps, under the client_name of your client document); delete lightyear_token.json"),
    ("EODHD prices", ["EODHD_API_KEY"], None, "read end-of-day prices",
     "the symbols of what you hold", "delete the key in your EODHD account"),
    ("Yahoo Finance prices in the daily job", [], "DAILY_YAHOO_PRICES", "read public prices, no account",
     "the symbols of what you hold, one request each", "remove DAILY_YAHOO_PRICES from .env"),
    ("Email alerts", ["ALERT_EMAIL_TO", "SMTP_HOST"], None, "send alerts and reports to the address in .env",
     "alert and report text, attachments you ask for; never account numbers",
     "remove the SMTP lines from .env; change the mailbox password"),
    ("Telegram alerts", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"], None, "send alerts to your chat",
     "alert text; never account numbers", "delete the bot with @BotFather; remove the lines from .env"),
    ("Telegram commands", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"], "TELEGRAM_COMMANDS",
     "answer fixed read-only commands from your chat (tools/telegram_bot.py)",
     "figures in the replies, to your chat only", "remove TELEGRAM_COMMANDS from .env"),
    ("Weekly / monthly summary", [], "DIGEST", "send the summary built by tools/digest.py",
     "the summary text, through the alert channels", "remove DIGEST from .env"),
    ("Google Sheet export", ["GOOGLE_SHEET_ID"], None, "write the dashboard tabs to one sheet (totals only)",
     "totals; no names, references or transactions unless you ask for full detail",
     "delete the sheet and its version history; revoke the app in your Google account; delete token.json"),
    ("Daily backup", ["BACKUP_DIR"], None, "write a copy of the ledger to a folder outside the project",
     "nothing leaves this Mac unless that folder is synced; encrypted when BACKUP_PASSPHRASE is set",
     "remove BACKUP_DIR from .env; delete the backup files"),
    ("CBS house price index", [], None,
     "read the published existing-homes price index from CBS StatLine (GET only, public, no account); "
     "run by hand with tools/house_index.py fetch, never by the daily job",
     "a request for public statistics (a CBS table id and region code); nothing from the ledger",
     "nothing to revoke: do not run tools/house_index.py fetch"),
    ("Fund holdings from State Street and Vanguard", [], None,
     "read the published holdings of the ETFs you hold (public, no account); run by hand with "
     "tools/fetch_fund_holdings.py, never by the daily job",
     "a request for State Street's public ETF list; per held fund its holdings file (State Street) or its ISIN "
     "(Vanguard); no amounts, accounts or other holdings",
     "nothing to revoke: do not run tools/fetch_fund_holdings.py"),
    ("MCP server", [], None, "let a Claude client on this Mac run read-only tools (tools/mcp_server.py)",
     "tool results go to that client's model provider; scope totals unless MCP_SCOPE=full",
     "remove the server from the client's settings"),
]


def main() -> None:
    p = db.base_parser(__doc__)
    p.add_argument("--as-of", default=db.today())
    args = p.parse_args()
    as_of = core.parse_date(args.as_of, "--as-of")
    conn = db.connect(args.db)
    settings = delivery.load_settings()
    has = lambda k: bool(settings.get(k))  # noqa: E731
    accounts = []
    for a in conn.execute(
            "SELECT a.id, a.name, a.kind, a.sync_method, a.stale_after_days, i.name AS institution, "
            "(SELECT MAX(as_of) FROM balances b WHERE b.account_id = a.id AND b.as_of <= ?) AS bal, "
            "(SELECT MAX(as_of) FROM positions p WHERE p.account_id = a.id AND p.as_of <= ?) AS pos, "
            "(SELECT MAX(booked_date) FROM transactions t WHERE t.account_id = a.id AND t.booked_date <= ?) AS tx "
            "FROM accounts a JOIN institutions i ON i.id = a.institution_id "
            "WHERE a.closed_at IS NULL OR a.closed_at > ? ORDER BY i.name, a.name", (as_of, as_of, as_of, as_of)):
        latest = max([d for d in (a["bal"], a["pos"]) if d], default=None)
        age = (date.fromisoformat(as_of) - date.fromisoformat(latest)).days if latest else None
        accounts.append({"account": f"{a['institution']} / {a['name']}", "kind": a["kind"],
                         "arrives_by": {"file": "file import", "api": "live sync", "manual": "manual entry"}[a["sync_method"]],
                         "latest_data": latest, "latest_transaction": a["tx"], "days_old": age,
                         "stale_after_days": a["stale_after_days"],
                         "out_of_date": age is None or age > a["stale_after_days"]})
    services = []
    for name, needs, switch, scope, leaves, revoke in SERVICES:
        missing = [k for k in needs if not has(k)]
        if name == "Weekly / monthly summary":
            on = has("DIGEST")
        elif name in ("MCP server", "CBS house price index", "Fund holdings from State Street and Vanguard"):
            on = None                         # started by a client / run by hand, not by a setting here
        elif name.startswith("Yahoo"):                # exactly the rule of the daily job
            on = schedule._yes(settings.get(switch)) and not has("EODHD_API_KEY")
        else:
            on = not missing and (switch is None or schedule._yes(settings.get(switch))) and bool(needs or switch)
        services.append({"service": name, "on": on, "settings": needs + ([switch] if switch else []),
                         "settings_without_a_value": missing, "may": scope, "what_leaves_this_mac": leaves,
                         "how_to_revoke": revoke})
    by_name = {s["service"]: s for s in services}
    by_name["MCP server"]["scope"] = mcp_server.scope()    # the same reading as the server itself
    by_name["CBS house price index"]["last_run"] = conn.execute(
        "SELECT MAX(started_at) AS d FROM import_log WHERE tool = 'house_index.py' AND kind = 'api'").fetchone()["d"]
    by_name["Fund holdings from State Street and Vanguard"]["last_run"] = conn.execute(
        "SELECT MAX(started_at) AS d FROM import_log WHERE tool = 'fetch_fund_holdings.py'").fetchone()["d"]
    db.emit({"as_of": as_of, "accounts": accounts, "services": services,
             "out_of_date": [a["account"] for a in accounts if a["out_of_date"]],
             "notes": ["'on' is read from which settings in .env have a value; the values are never read out.",
                       "Every connection is read-only towards banks, brokers and exchanges. Nothing can place "
                       "an order, pay or withdraw.",
                       "A key's rights are set at the provider. This tool cannot check them: look at the key "
                       "at Bitvavo and make sure only 'View' is ticked."]})


if __name__ == "__main__":
    main()
