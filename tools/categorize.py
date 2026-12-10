#!/usr/bin/env python3
"""Assign categories to transactions with deterministic rules. Rules are the only automatic way a
category is assigned: there is no fuzzy guessing, and a manual category is never overwritten.

Usage:
  python tools/categorize.py apply [--recategorise] [--dry-run]
  python tools/categorize.py uncategorised [--limit 50] [--as-of YYYY-MM-DD]
  python tools/categorize.py add-rule --field counterparty --match-type contains --pattern "supermarkt"
                                      --category Groceries [--priority 100] [--confirm]
  python tools/categorize.py suggest [--min-evidence 1] [--limit 50]
  python tools/categorize.py rules
  python tools/categorize.py remove-rule --id N [--confirm]
  python tools/categorize.py set --id TX_ID (--category NAME | --clear)
  python tools/categorize.py categories [list]
  python tools/categorize.py categories add --name NAME --kind income|expense|transfer|investment [--parent NAME]
  (every subcommand also takes --db PATH)

apply          runs category_rules in priority order (lowest first, then oldest) over transactions without
               a category. --recategorise also re-evaluates transactions categorised by a rule earlier.
uncategorised  groups what still needs a category by normalised counterparty (or description), largest
               total first, so that rules can be proposed. Each listed group carries `rule`: a rule checked
               to match every row of the group (the normalised key itself may not, when the bank puts
               numbers or punctuation in the name), or null if none does. Unmatched transfers are listed separately.
add-rule       WITHOUT --confirm nothing is written: the output lists the transactions the rule would
               change. WITH --confirm the rule is stored and applied to uncategorised transactions.
suggest        proposes rules from the transactions you categorised by hand: when every hand-categorised
               payment of one counterparty has the same category and others of that counterparty have
               none, it shows the rule, what it would touch and the add-rule command. It NEVER writes;
               each rule still goes through add-rule (preview) and add-rule --confirm.
set            manual category for one transaction (category_source='manual').
Fields: description, counterparty, counterparty_iban. Match types: contains, equals, regex (all
case-insensitive). Not eligible for rules: opening balances, buys, sells, splits, matched transfer legs.
Run tools/match_transfers.py BEFORE applying rules, so own-account transfers are not categorised as spending.
Output: JSON. Counterparty IBANs are masked.
"""
from __future__ import annotations

import argparse
import re
import shlex
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

FIELDS = ("description", "counterparty", "counterparty_iban")
MATCH_TYPES = ("contains", "equals", "regex")
KINDS = ("income", "expense", "transfer", "investment")
SAMPLE = 25


def eligible(tx) -> bool:
    return tx["kind"] not in core.NO_RULE_KINDS and not tx["transfer_group_id"]


def tx_view(tx) -> dict:
    return {"id": tx["id"], "booked_date": tx["booked_date"], "amount": q2(D(tx["amount"])),
            "currency": tx["currency"], "account": f"{tx['institution']} / {tx['account_name']}",
            "kind": tx["kind"], "description": tx["description"], "counterparty": tx["counterparty"],
            "counterparty_iban": db.mask_ref(tx["counterparty_iban"]),
            "category": tx["category"], "category_source": tx["category_source"]}


def rule_view(r) -> dict:
    return {"id": r["id"], "priority": r["priority"], "field": r["field"], "match_type": r["match_type"],
            "pattern": r["pattern"], "category": r["category"], "created_by": r["created_by"]}


def category_by_name(conn, name: str):
    row = conn.execute("SELECT * FROM categories WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if row is None:
        existing = [r["name"] for r in conn.execute("SELECT name FROM categories ORDER BY name")]
        db.fail(f"unknown category {name!r}; add it with: categorize.py categories add --name ... --kind ...",
                categories=existing)
    return row


def run_apply(conn, rules, recategorise: bool, write: bool) -> dict:
    """Core of `apply`: returns counts; writes only when write=True."""
    by_rule: dict[int, int] = {}
    categorised = changed = cleared = unchanged = 0
    still = manual = 0
    groups = core.transfer_groups(conn)
    for tx in core.load_transactions(conn):
        if tx["category_source"] == "manual":
            manual += 1
            continue
        if not eligible(tx):
            continue
        if tx["category_id"] is not None and not recategorise:
            continue
        rule = core.winning_rule(rules, tx)
        new_cat = rule["category_id"] if rule else None
        if new_cat == tx["category_id"]:
            if new_cat is None:
                still += core.needs_category(tx, groups)  # same definition as cashflow's uncategorised line
            else:
                unchanged += 1
            continue
        if new_cat is None:
            cleared += 1  # only with --recategorise: the rule that set it no longer matches
        elif tx["category_id"] is None:
            categorised += 1
        else:
            changed += 1
        if rule:
            by_rule[rule["id"]] = by_rule.get(rule["id"], 0) + 1
        if write:
            conn.execute("UPDATE transactions SET category_id = ?, category_source = ? WHERE id = ?",
                         (new_cat, "rule" if new_cat is not None else None, tx["id"]))
    rule_rows = {r["id"]: r for r in rules}
    return {
        "categorised": categorised, "changed": changed, "cleared": cleared, "unchanged": unchanged,
        "still_uncategorised": still, "manual_left_untouched": manual,
        "by_rule": [{**rule_view(rule_rows[i]), "transactions": n}
                    for i, n in sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))],
    }


def cmd_apply(conn, args) -> None:
    rules = core.load_rules(conn)
    out = run_apply(conn, rules, args.recategorise, write=not args.dry_run)
    touched = out["categorised"] + out["changed"] + out["cleared"]
    if touched and not args.dry_run:
        src = db.start_source(conn, "derived", "categorize.py", "apply",
                              note=f"{len(rules)} rules, recategorise={args.recategorise}")
        db.finish_source(conn, src, touched)
        conn.commit()
    db.emit({"dry_run": args.dry_run, "rules": len(rules), "recategorise": args.recategorise, **out})


def _group(rows: list) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for tx in rows:
        if core.normalise(tx["counterparty"]):
            field, key = "counterparty", core.normalise(tx["counterparty"])
        else:
            field, key = "description", core.normalise(tx["description"]) or "(no text)"
        g = groups.setdefault((field, key, tx["currency"]), {
            "key": key, "field": field, "currency": tx["currency"], "count": 0, "total": ZERO,
            "first_date": tx["booked_date"], "last_date": tx["booked_date"],
            "examples": [], "transaction_ids": []})
        g["count"] += 1
        g["total"] += D(tx["amount"])
        g["first_date"] = min(g["first_date"], tx["booked_date"])
        g["last_date"] = max(g["last_date"], tx["booked_date"])
        text = tx[field] or tx["description"] or ""
        if text and text not in g["examples"] and len(g["examples"]) < 3:
            g["examples"].append(text)
        if len(g["transaction_ids"]) < 10:
            g["transaction_ids"].append(tx["id"])
    out = sorted(groups.values(), key=lambda g: (-abs(g["total"]), g["key"]))
    for g in out:
        g["total"] = q2(g["total"])
    return out


def cmd_uncategorised(conn, args) -> None:
    as_of = core.parse_date(args.as_of, "--as-of")
    groups = core.transfer_groups(conn)
    need, transfers = [], []
    for tx in core.load_transactions(conn, as_of):
        bucket = core.classify(tx, groups)
        if bucket == "uncategorised" and D(tx["amount"]) != ZERO:
            need.append(tx)
        elif bucket == "unmatched_transfer":
            transfers.append(tx)
    grouped = _group(need)
    by_key: dict[tuple, list] = {}
    for tx in need:
        by_key.setdefault(_group_key(tx), []).append(tx)
    for g in grouped[: args.limit]:          # the rule that catches every row of the group, checked here
        g["rule"] = _rule_for(g["field"], g["key"], by_key.get((g["field"], g["key"]), []), need)
    db.emit({
        "as_of": as_of,
        "transactions": len(need),
        "total_out": q2(sum((-D(t["amount"]) for t in need if D(t["amount"]) < ZERO), ZERO)),
        "total_in": q2(sum((D(t["amount"]) for t in need if D(t["amount"]) > ZERO), ZERO)),
        "group_count": len(grouped),
        "groups": grouped[: args.limit],
        "unmatched_transfers": {"transactions": len(transfers), "groups": _group(transfers)[: args.limit]},
        "note": "Totals are in each group's own currency (signed: negative = money out). "
                "Unmatched transfers need tools/match_transfers.py or a category of kind transfer/investment.",
    })


def cmd_add_rule(conn, args) -> None:
    pattern = args.pattern.strip()
    if not pattern:
        db.fail("--pattern must not be empty")
    if args.match_type == "regex":
        try:
            re.compile(pattern)
        except re.error as e:
            db.fail(f"invalid regex {pattern!r}: {e}")
    cat = category_by_name(conn, args.category)
    dup = conn.execute(
        "SELECT r.id, c.name AS category FROM category_rules r JOIN categories c ON c.id = r.category_id "
        "WHERE r.field = ? AND r.match_type = ? AND r.pattern = ?", (args.field, args.match_type, pattern)
    ).fetchone()
    if dup:
        db.fail(f"rule already exists (id {dup['id']} -> {dup['category']}); remove it first to change it")

    new = {"id": None, "priority": args.priority, "field": args.field, "match_type": args.match_type,
           "pattern": pattern, "category_id": cat["id"], "category": cat["name"], "created_by": args.created_by}
    existing = core.load_rules(conn)
    # the new rule gets the highest id, so it runs after existing rules of the same priority
    merged = [r for r in existing if r["priority"] <= args.priority] + [new] + \
             [r for r in existing if r["priority"] > args.priority]

    would_categorise, would_override, shadowed, manual_kept, not_eligible = [], [], [], 0, 0
    for tx in core.load_transactions(conn):
        if not core.rule_matches(new, tx):
            continue
        if tx["category_source"] == "manual":
            manual_kept += 1
        elif not eligible(tx):
            not_eligible += 1
        elif core.winning_rule(merged, tx) is not new:
            shadowed.append(tx)
        elif tx["category_id"] is None:
            would_categorise.append(tx)
        elif tx["category_id"] != cat["id"]:
            would_override.append(tx)

    out = {
        "confirmed": args.confirm,
        "rule": {k: new[k] for k in ("priority", "field", "match_type", "pattern", "category", "created_by")},
        "would_categorise": {"count": len(would_categorise),
                             "total": q2(sum((D(t["amount"]) for t in would_categorise), ZERO)),
                             "transactions": [tx_view(t) for t in would_categorise[:SAMPLE]]},
        "would_change_on_recategorise": {"count": len(would_override),
                                         "transactions": [tx_view(t) for t in would_override[:SAMPLE]]},
        "shadowed_by_earlier_rule": len(shadowed),
        "manual_left_untouched": manual_kept,
        "matching_but_not_eligible": not_eligible,
    }
    if not args.confirm:
        out["note"] = "Nothing was written. Re-run with --confirm to store the rule and apply it."
        db.emit(out)
        return
    cur = conn.execute(
        "INSERT INTO category_rules(priority, field, match_type, pattern, category_id, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (args.priority, args.field, args.match_type, pattern, cat["id"], args.created_by, db.now_utc()))
    out["rule"]["id"] = cur.lastrowid
    applied = run_apply(conn, core.load_rules(conn), recategorise=False, write=True)
    if applied["categorised"]:
        src = db.start_source(conn, "derived", "categorize.py", f"add-rule {cur.lastrowid}")
        db.finish_source(conn, src, applied["categorised"])
    conn.commit()
    out["applied"] = {"categorised": applied["categorised"], "still_uncategorised": applied["still_uncategorised"]}
    db.emit(out)


def _group_key(tx) -> tuple[str, str]:
    """The (field, normalised text) a transaction is grouped by: counterparty, else description."""
    if core.normalise(tx["counterparty"]):
        return "counterparty", core.normalise(tx["counterparty"])
    return "description", core.normalise(tx["description"])


def _word_regex(key: str) -> str:
    """The normalised words of `key` as whole words, with any punctuation or spaces between them."""
    return r"\b" + r"\W+".join(re.escape(w) for w in key.split()) + r"\b"


def _gap_regex(key: str) -> str:
    """The normalised words of `key` in order, with punctuation, spaces and tokens holding a digit (card
    numbers, dates, refs: what normalise() drops) between them. 'AH 1234 Amsterdam' for 'ah amsterdam'."""
    return r"\b" + r"[\W_]+(?:\w*\d\w*[\W_]+)*".join(re.escape(w) for w in key.split()) + r"\b"


def _rule_forms(key: str) -> list[tuple[str, str]]:
    """Rule (match_type, pattern) forms for a normalised key, narrowest first."""
    return [("contains", key), ("regex", _word_regex(key)), ("regex", _gap_regex(key))]


def _rule_for(field: str, key: str, rows: list, waiting: list) -> dict | None:
    """A rule that catches every one of `rows` (one group of the uncategorised list): of the forms that match
    them all, the one that also takes the fewest other rows in `waiting` (the narrowest on a tie). None when
    no form matches them all (the bank's text differs too much; that rule is written with the agent)."""
    if not rows:
        return None
    best, fewest = None, None
    for match_type, pattern in _rule_forms(key):
        rule = {"field": field, "match_type": match_type, "pattern": pattern}
        if not all(core.rule_matches(rule, t) for t in rows):
            continue
        others = sum(1 for t in waiting if _group_key(t) != (field, key) and core.rule_matches(rule, t))
        if fewest is None or others < fewest:
            best, fewest = rule, others
        if not others:
            break
    return best


def cmd_suggest(conn, args) -> None:
    """Rules implied by manual categories. Read-only: the output is a proposal for the owner."""
    rules = core.load_rules(conn)
    groups = core.transfer_groups(conn)
    txs = core.load_transactions(conn)
    evidence: dict[tuple, list] = {}
    for tx in txs:
        if (tx["category_source"] == "manual" and tx["category_id"] is not None and eligible(tx)
                and _group_key(tx)[1]):
            evidence.setdefault(_group_key(tx), []).append(tx)

    suggestions, skipped = [], []
    for (field, key), rows in sorted(evidence.items()):
        cats = sorted({t["category"] for t in rows})
        base = {"field": field, "text": key, "hand_categorised": len(rows)}
        if len(cats) > 1:
            skipped.append({**base, "reason": "hand-categorised in more than one category", "categories": cats})
            continue
        if len(rows) < args.min_evidence:
            continue
        # plain 'contains' when it touches this wording only; otherwise the same words as whole words,
        # then with numbers allowed between them
        chosen = None
        for match_type, pattern in _rule_forms(key):
            rule = {"id": None, "priority": 100, "field": field, "match_type": match_type, "pattern": pattern,
                    "category_id": rows[0]["category_id"], "category": cats[0]}
            if not all(core.rule_matches(rule, t) for t in rows):
                continue
            same, other, clash = [], [], 0
            for tx in txs:
                if not core.rule_matches(rule, tx):
                    continue
                if tx["category_source"] == "manual":
                    clash += tx["category_id"] != rule["category_id"]
                elif (eligible(tx) and tx["category_id"] is None and core.winning_rule(rules, tx) is None
                      and core.needs_category(tx, groups)):
                    (same if _group_key(tx) == (field, key) else other).append(tx)
            chosen = (rule, same, other, clash)
            if not other and not clash:
                break
        if chosen is None:
            skipped.append({**base, "reason": "the bank's wording differs too much between these rows for one "
                                              "'contains' or whole-word rule to match them all; write a regex rule"})
            continue
        rule, same, other, clash = chosen
        if not same:
            continue                      # nothing else with this wording is waiting for a category
        if clash:
            skipped.append({**base, "reason": f"the rule would also match {clash} transaction(s) you put in "
                                              "another category by hand; it is too broad"})
            continue
        would = same + other
        totals: dict[str, Decimal] = {}
        for t in would:
            totals[t["currency"]] = totals.get(t["currency"], ZERO) + D(t["amount"])
        suggestions.append({
            **base, "category": cats[0],
            "rule": {"field": field, "match_type": rule["match_type"], "pattern": rule["pattern"],
                     "category": cats[0]},
            "would_categorise": {"count": len(would), "same_wording": len(same), "other_wording": len(other),
                                 "total_by_currency": {c: q2(v) for c, v in sorted(totals.items())},
                                 "first_date": min(t["booked_date"] for t in would),
                                 "last_date": max(t["booked_date"] for t in would),
                                 "examples": [tx_view(t) for t in would[:3]],
                                 "other_wording_examples": [tx_view(t) for t in other[:3]]},
            "preview_command": ".venv/bin/python tools/categorize.py add-rule --field {} --match-type {} "
                               "--pattern={} --category={} --created-by suggest".format(
                                   field, rule["match_type"], shlex.quote(rule["pattern"]), shlex.quote(cats[0])),
        })
    suggestions.sort(key=lambda g: (-g["would_categorise"]["count"], g["text"]))
    db.emit({"suggestions": suggestions[: args.limit], "suggestion_count": len(suggestions),
             "not_suggested": skipped, "hand_categorised_groups": len(evidence),
             "note": "Nothing was written. A suggestion is a pattern in your own choices, not a decision: "
                     "run the preview_command, look at what it would touch, and add --confirm only for the "
                     "rules you agree with. other_wording counts transactions the rule would also match "
                     "although their text differs from the ones you categorised: look at those first. "
                     "Totals are signed (negative = money out), per currency."})


def cmd_rules(conn, args) -> None:
    rules = core.load_rules(conn)
    db.emit({"count": len(rules), "rules": [rule_view(r) for r in rules],
             "note": "Order shown is the order rules are tried: first match wins."})


def cmd_remove_rule(conn, args) -> None:
    rule = next((r for r in core.load_rules(conn) if r["id"] == args.id), None)
    if rule is None:
        db.fail(f"no rule with id {args.id}")
    out = {"confirmed": args.confirm, "rule": rule_view(rule)}
    if not args.confirm:
        out["note"] = ("Nothing was written. Re-run with --confirm to delete the rule. Transactions it "
                       "categorised keep their category until: categorize.py apply --recategorise")
    else:
        conn.execute("DELETE FROM category_rules WHERE id = ?", (args.id,))
        conn.commit()
        out["note"] = "Rule deleted. Run: categorize.py apply --recategorise to re-evaluate earlier matches."
    db.emit(out)


def cmd_set(conn, args) -> None:
    rows = [t for t in core.load_transactions(conn) if t["id"] == args.id]
    if not rows:
        db.fail(f"no transaction with id {args.id}")
    before = tx_view(rows[0])
    if args.clear:
        conn.execute("UPDATE transactions SET category_id = NULL, category_source = NULL WHERE id = ?", (args.id,))
    else:
        cat = category_by_name(conn, args.category)
        conn.execute("UPDATE transactions SET category_id = ?, category_source = 'manual' WHERE id = ?",
                     (cat["id"], args.id))
    conn.commit()
    after = tx_view([t for t in core.load_transactions(conn) if t["id"] == args.id][0])
    db.emit({"before": {"category": before["category"], "category_source": before["category_source"]},
             "transaction": after})


def cmd_categories(conn, args) -> None:
    if args.action == "add":
        if not args.name or not args.kind:
            db.fail("categories add needs --name and --kind")
        name = args.name.strip()
        if conn.execute("SELECT 1 FROM categories WHERE name = ? COLLATE NOCASE", (name,)).fetchone():
            db.fail(f"category {name!r} already exists")
        parent_id = category_by_name(conn, args.parent)["id"] if args.parent else None
        conn.execute("INSERT INTO categories(name, parent_id, kind) VALUES (?,?,?)", (name, parent_id, args.kind))
        conn.commit()
    rows = conn.execute(
        "SELECT c.id, c.name, c.kind, p.name AS parent, "
        "(SELECT COUNT(*) FROM transactions t WHERE t.category_id = c.id) AS transactions, "
        "(SELECT COUNT(*) FROM category_rules r WHERE r.category_id = c.id) AS rules "
        "FROM categories c LEFT JOIN categories p ON p.id = c.parent_id ORDER BY c.kind, c.name").fetchall()
    out = {"count": len(rows), "categories": [dict(r) for r in rows]}
    if args.action == "add":
        out["added"] = args.name.strip()
    db.emit(out)


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("apply", help="run the rules over uncategorised transactions")
    core.add_common(s, as_of=False)
    s.add_argument("--recategorise", action="store_true", help="also re-evaluate rule-assigned categories")
    s.add_argument("--dry-run", action="store_true", help="report only, write nothing")

    s = sub.add_parser("uncategorised", help="what still needs a category, grouped")
    core.add_common(s)
    s.add_argument("--limit", type=int, default=50, help="maximum groups to list (default 50)")

    s = sub.add_parser("add-rule", help="preview a rule, or store and apply it with --confirm")
    core.add_common(s, as_of=False)
    s.add_argument("--field", required=True, choices=FIELDS)
    s.add_argument("--match-type", required=True, choices=MATCH_TYPES)
    s.add_argument("--pattern", required=True)
    s.add_argument("--category", required=True, help="name of an existing category")
    s.add_argument("--priority", type=int, default=100, help="lower runs first (default 100)")
    s.add_argument("--created-by", default="user", help="who proposed the rule (default: user)")
    s.add_argument("--confirm", action="store_true", help="store the rule and apply it")

    s = sub.add_parser("suggest", help="propose rules from hand-categorised transactions (writes nothing)")
    core.add_common(s, as_of=False)
    s.add_argument("--min-evidence", type=int, default=1,
                   help="hand-categorised transactions needed per counterparty (default 1)")
    s.add_argument("--limit", type=int, default=50, help="maximum suggestions to list (default 50)")

    s = sub.add_parser("rules", help="list rules in the order they are tried")
    core.add_common(s, as_of=False)

    s = sub.add_parser("remove-rule", help="delete a rule (needs --confirm)")
    core.add_common(s, as_of=False)
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--confirm", action="store_true")

    s = sub.add_parser("set", help="manual category for one transaction")
    core.add_common(s, as_of=False)
    s.add_argument("--id", type=int, required=True, help="transaction id")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--category", help="name of an existing category")
    g.add_argument("--clear", action="store_true", help="remove the category")

    s = sub.add_parser("categories", help="list or add categories")
    core.add_common(s, as_of=False)
    s.add_argument("action", nargs="?", default="list", choices=("list", "add"))
    s.add_argument("--name")
    s.add_argument("--kind", choices=KINDS)
    s.add_argument("--parent", help="name of the parent category")

    args = p.parse_args()
    conn = db.connect(args.db)
    {"apply": cmd_apply, "uncategorised": cmd_uncategorised, "add-rule": cmd_add_rule, "suggest": cmd_suggest,
     "rules": cmd_rules,
     "remove-rule": cmd_remove_rule, "set": cmd_set, "categories": cmd_categories}[args.cmd](conn, args)


if __name__ == "__main__":
    main()
