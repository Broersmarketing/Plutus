#!/usr/bin/env python3
"""Find internal transfers between the user's own accounts and link both legs.

Usage:
  python tools/match_transfers.py [--days 3] [--dry-run] [--allow-weak] [--db PATH]
  python tools/match_transfers.py --unmatch GROUP_ID [--db PATH]

Two transactions are a candidate pair when they sit in different accounts, have the same currency and
exactly opposite amounts, and are booked at most --days apart (default 3). A pair is linked only when it
is the single best candidate for BOTH legs. Candidates are ranked by evidence, never by guesswork:
  iban  the counterparty IBAN of one leg is the other account's reference
  name  the counterparty of one leg is the other account's name or institution
  kind  a leg was already imported as transfer / deposit / withdrawal
Equally good candidates are reported under "ambiguous" and left alone. Pairs with no evidence at all
(two plain payments that happen to cancel out) are reported under "weak" and only linked with --allow-weak.
Linked legs share a transfer_group_id; the bank leg gets kind 'transfer', a broker-side 'deposit' or
'withdrawal' keeps its kind (so a bank transfer matched to a broker deposit counts as internal).
Transactions already categorised as income or expense are never considered. Running twice changes nothing.
Output: JSON with matched, ambiguous, weak and the transfers still unmatched. Account references are masked.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import cashflow_core as core  # noqa: E402
from tools.lib import db  # noqa: E402
from tools.lib.valuation import ZERO, D, q2  # noqa: E402

CANDIDATE_KINDS = {"cash", "other", "transfer", "deposit", "withdrawal"}
KEEP_KINDS = {"deposit", "withdrawal"}
LIST_LIMIT = 50


def leg_view(tx) -> dict:
    return {"id": tx["id"], "booked_date": tx["booked_date"], "amount": q2(D(tx["amount"])),
            "account": f"{tx['institution']} / {tx['account_name']}", "account_ref": db.mask_ref(tx["account_ref"]),
            "kind": tx["kind"], "description": tx["description"], "counterparty": tx["counterparty"]}


def points_at(tx, other) -> str | None:
    """Does the counterparty on `tx` identify the account of `other`? Returns 'iban', 'name' or None."""
    if tx["counterparty_iban"] and core.norm_ref(tx["counterparty_iban"]) == core.norm_ref(other["account_ref"]):
        return "iban"
    cp = core.normalise(tx["counterparty"])
    if not cp:
        return None
    acc, inst = core.normalise(other["account_name"]), core.normalise(other["institution"])
    if cp in {acc, inst, f"{inst} {acc}", f"{acc} {inst}"}:
        return "name"
    # institution name as whole words inside a longer counterparty ("Stichting DemoBroker")
    if len(inst) >= 4 and f" {inst} " in f" {cp} ":
        return "name"
    return None


def edge_evidence(a, b) -> tuple[int, list[str]]:
    hints = [h for h in (points_at(a, b), points_at(b, a)) if h]
    evidence = sorted(set(hints))
    score = sum(4 if h == "iban" else 2 for h in hints)
    if a["kind"] in core.TRANSFER_KINDS or b["kind"] in core.TRANSFER_KINDS:
        evidence.append("kind")
        score += 1
    return score, evidence


def group_id(a, b) -> str:
    return "tg-" + db.dedupe_key(*sorted([a["dedupe_key"], b["dedupe_key"]]))[:16]


def find(conn, days: int, allow_weak: bool) -> dict:
    txs = [t for t in core.load_transactions(conn)
           if not t["transfer_group_id"] and t["kind"] in CANDIDATE_KINDS and D(t["amount"]) != ZERO
           and t["category_kind"] not in ("income", "expense")
           # a bonus or correction booked by a broker is investment result, never one leg of a transfer
           and not (t["kind"] == "other" and t["account_kind"] in core.INVESTMENT_ACCOUNT_KINDS)]
    by_id = {t["id"]: t for t in txs}
    incoming: dict[tuple, list] = {}
    for t in txs:
        if D(t["amount"]) > ZERO:
            incoming.setdefault((t["currency"], D(t["amount"])), []).append(t)

    edges: dict[tuple[int, int], tuple[int, list[str], int]] = {}  # (out id, in id) -> score, evidence, days
    for a in txs:
        amt = D(a["amount"])
        if amt >= ZERO:
            continue
        for b in incoming.get((a["currency"], -amt), []):
            if b["account_id"] == a["account_id"]:
                continue
            apart = abs((date.fromisoformat(a["booked_date"]) - date.fromisoformat(b["booked_date"])).days)
            if apart > days:
                continue
            score, evidence = edge_evidence(a, b)
            edges[(a["id"], b["id"])] = (score, evidence, apart)

    matched, weak = [], []
    while True:
        best: dict[int, list[tuple[int, int]]] = {}  # node id -> its top-scoring edges
        for key, (score, _, _) in edges.items():
            for node in key:
                cur = best.get(node)
                if cur is None or score > edges[cur[0]][0]:
                    best[node] = [key]
                elif score == edges[cur[0]][0]:
                    cur.append(key)
        accept = [k for k in edges if best[k[0]] == [k] and best[k[1]] == [k]]
        if not accept:
            break
        used = set()
        for k in sorted(accept):
            score, evidence, apart = edges[k]
            (weak if not evidence and not allow_weak else matched).append((k, evidence, apart))
            used.update(k)
        edges = {k: v for k, v in edges.items() if k[0] not in used and k[1] not in used}

    ambiguous = []
    for node in sorted({n for k in edges for n in k}):
        cands = sorted(k for k in edges if node in k)
        ambiguous.append({
            "transaction": leg_view(by_id[node]),
            "candidates": [{**leg_view(by_id[k[1] if k[0] == node else k[0]]),
                            "evidence": edges[k][1], "days_apart": edges[k][2]} for k in cands],
        })

    def pair(item):
        (out_id, in_id), evidence, apart = item
        a, b = by_id[out_id], by_id[in_id]
        return {"transfer_group_id": group_id(a, b), "amount": q2(D(b["amount"])), "currency": a["currency"],
                "from": leg_view(a), "to": leg_view(b), "days_apart": apart, "evidence": evidence}

    return {"matched": [pair(m) for m in matched], "weak": [pair(w) for w in weak], "ambiguous": ambiguous,
            "_legs": [(by_id[k[0]], by_id[k[1]]) for k, _, _ in matched]}


def unmatch(conn, gid: str) -> None:
    rows = conn.execute("SELECT id, kind FROM transactions WHERE transfer_group_id = ?", (gid,)).fetchall()
    if not rows:
        db.fail(f"no transactions with transfer_group_id {gid!r}")
    conn.execute("UPDATE transactions SET transfer_group_id = NULL WHERE transfer_group_id = ?", (gid,))
    conn.commit()
    db.emit({"unmatched_group": gid, "transaction_ids": [r["id"] for r in rows],
             "note": "The link is removed; the legs keep their kind (transfer/deposit/withdrawal). "
                     "Give a leg a category with categorize.py set if it was really income or spending."})


def main() -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.add_argument("--days", type=int, default=3, help="maximum days between the two bookings (default 3)")
    p.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    p.add_argument("--allow-weak", action="store_true", help="also link unique pairs that have no evidence")
    p.add_argument("--unmatch", metavar="GROUP_ID", help="remove the link of one transfer group")
    args = p.parse_args()
    if args.days < 0:
        db.fail("--days must be 0 or more")
    conn = db.connect(args.db)
    if args.unmatch:
        unmatch(conn, args.unmatch)
        return

    already = conn.execute(
        "SELECT COUNT(DISTINCT transfer_group_id) AS n FROM transactions WHERE transfer_group_id IS NOT NULL"
    ).fetchone()["n"]
    result = find(conn, args.days, args.allow_weak)
    legs = result.pop("_legs")
    if legs and not args.dry_run:
        src = db.start_source(conn, "derived", "match_transfers.py", f"days={args.days}")
        for a, b in legs:
            gid = group_id(a, b)
            for leg in (a, b):
                kind = leg["kind"] if leg["kind"] in KEEP_KINDS else "transfer"
                conn.execute("UPDATE transactions SET transfer_group_id = ?, kind = ? WHERE id = ?",
                             (gid, kind, leg["id"]))
        db.finish_source(conn, src, 2 * len(legs))
        conn.commit()

    groups = core.transfer_groups(conn)
    pending = {leg["id"] for pair in legs for leg in pair} if args.dry_run else set()
    left = [t for t in core.load_transactions(conn)
            if core.classify(t, groups) == "unmatched_transfer" and t["id"] not in pending]
    db.emit({
        "dry_run": args.dry_run, "days": args.days,
        "already_matched_groups": already,
        "matched_count": len(result["matched"]), "matched": result["matched"],
        "ambiguous_count": len(result["ambiguous"]), "ambiguous": result["ambiguous"],
        "weak_count": len(result["weak"]), "weak": result["weak"],
        "unmatched_transfers": {"count": len(left), "transactions": [leg_view(t) for t in left[:LIST_LIMIT]]},
        "note": "ambiguous = several equally good partners, nothing linked. weak = unique pair without any "
                "evidence, linked only with --allow-weak. unmatched_transfers = imported as a transfer but no "
                "partner found in the ledger (other account not imported, or outside --days).",
    })


if __name__ == "__main__":
    main()
