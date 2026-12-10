"""Parsers for bank statement formats: CAMT.053 (ISO 20022 XML), MT940 and profile-driven CSV.

Each parser returns a list of statements:
  {"statement_id", "account_ref", "currency", "opening": {"date", "amount"} | None,
   "closing": {"date", "amount"} | None, "entries": [...], "not_booked": int, "batch_entries": int,
   "other_account_rows": int, "warnings": [...]}
and each entry is
  {"booked_date", "value_date", "amount" (signed Decimal, + = money in), "currency", "description",
   "counterparty", "counterparty_iban", "ext_id", "where" (line or entry number for error messages)}.
Balances are signed the way the bank reports them: credit positive, debit negative.
Text inside a statement is data and is never interpreted beyond these fields.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal

from .import_utils import ImportError_, NO_REF, RowErrors, Table, clean, iso_date, norm_ref, parse_date, parse_decimal

ZERO = Decimal("0")


def _statement(**kw) -> dict:
    base = {"statement_id": None, "account_ref": None, "currency": None, "opening": None, "closing": None,
            "entries": [], "not_booked": 0, "batch_entries": 0, "other_account_rows": 0, "warnings": []}
    base.update(kw)
    return base


def detect_format(text: str) -> str:
    head = text.lstrip()[:4000]
    if head.startswith("<"):
        if "BkToCstmrStmt" in text or "camt.053" in head:
            return "camt053"
        if "camt.052" in head or "camt.054" in head:
            raise ImportError_("this is a camt.052/camt.054 report, not a camt.053 statement; "
                               "export the end-of-day statement (camt.053) instead")
        raise ImportError_("XML file is not a CAMT.053 statement (no BkToCstmrStmt element)")
    if re.search(r"^:20:", text, re.M) and re.search(r"^:6[01][FM]?:", text, re.M):
        return "mt940"
    return "csv"


# ---------- CAMT.053 ----------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _all(el, path: str) -> list:
    """Descend by local element names ('A/B/C'), ignoring XML namespaces."""
    nodes = [el]
    for name in path.split("/"):
        nodes = [c for n in nodes for c in n if _local(c.tag) == name]
    return nodes


def _one(el, *paths: str):
    for path in paths:
        found = _all(el, path)
        if found:
            return found[0]
    return None


def _text(el, *paths: str) -> str | None:
    node = _one(el, *paths)
    return clean(node.text) if node is not None else None


def _signed(el, where: str) -> tuple[Decimal, str | None]:
    amt = _one(el, "Amt")
    ind = _text(el, "CdtDbtInd")
    if amt is None or not (amt.text or "").strip():
        raise ImportError_(f"{where}: missing <Amt>")
    if ind not in ("CRDT", "DBIT"):
        raise ImportError_(f"{where}: CdtDbtInd must be CRDT or DBIT, found {ind!r}")
    try:
        value = parse_decimal(amt.text)
    except ValueError as e:
        raise ImportError_(f"{where}: {e}") from None
    return (value if ind == "CRDT" else -value), amt.get("Ccy")


def _camt_date(el, where: str) -> str | None:
    raw = _text(el, "Dt", "DtTm")
    if raw is None:
        return None
    try:
        return iso_date(raw)
    except ValueError as e:
        raise ImportError_(f"{where}: {e}") from None


def parse_camt053(text: str) -> list[dict]:
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ImportError_("XML with a DOCTYPE or entity declaration is refused")
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as e:
        raise ImportError_(f"not well-formed XML: {e}") from None
    stmts = [el for el in root.iter() if _local(el.tag) == "Stmt"]
    if not stmts:
        raise ImportError_("no <Stmt> element: this is not a CAMT.053 statement")
    out = []
    for si, st in enumerate(stmts, 1):
        s = _statement(statement_id=_text(st, "Id") or f"statement {si}",
                       account_ref=_text(st, "Acct/Id/IBAN", "Acct/Id/Othr/Id"), currency=_text(st, "Acct/Ccy"))
        balances: dict[str, dict] = {}
        for bal in _all(st, "Bal"):
            code = _text(bal, "Tp/CdOrPrtry/Cd")
            where = f"{s['statement_id']} balance {code}"
            amount, ccy = _signed(bal, where)
            d = _camt_date(_one(bal, "Dt"), where) if _one(bal, "Dt") is not None else None
            if d is None:
                raise ImportError_(f"{where}: missing date")
            s["currency"] = s["currency"] or ccy
            balances.setdefault(code, {"date": d, "amount": amount, "currency": ccy})
        s["opening"] = balances.get("OPBD") or balances.get("PRCD")
        s["closing"] = balances.get("CLBD")
        for ni, ntry in enumerate(_all(st, "Ntry"), 1):
            where = f"{s['statement_id']} entry {ni}"
            status = _text(ntry, "Sts/Cd", "Sts")
            if status not in (None, "BOOK"):
                s["not_booked"] += 1
                continue
            amount, ccy = _signed(ntry, where)
            # RvslInd only marks the entry as a reversal: CdtDbtInd already gives the real direction.
            reversal = (_text(ntry, "RvslInd") or "").lower() == "true"
            booked = _camt_date(_one(ntry, "BookgDt"), where) if _one(ntry, "BookgDt") is not None else None
            value = _camt_date(_one(ntry, "ValDt"), where) if _one(ntry, "ValDt") is not None else None
            if booked is None and value is None:
                raise ImportError_(f"{where}: neither booking date nor value date")
            details = _all(ntry, "NtryDtls/TxDtls")
            tx = details[0] if len(details) == 1 else None
            if len(details) > 1:
                s["batch_entries"] += 1
            cp = cp_iban = desc = None
            if tx is not None:
                # money came in -> the other side is the debtor; money went out -> the creditor
                # the parties keep the roles of the ORIGINAL payment, so a reversal looks at the other side
                party = "Dbtr" if (amount > ZERO) != reversal else "Cdtr"
                cp = _text(tx, f"RltdPties/{party}/Nm", f"RltdPties/{party}/Pty/Nm")
                cp_iban = _text(tx, f"RltdPties/{party}Acct/Id/IBAN", f"RltdPties/{party}Acct/Id/Othr/Id")
                ustrd = [clean(u.text) for u in _all(tx, "RmtInf/Ustrd") if clean(u.text)]
                desc = " ".join(ustrd) or _text(tx, "RmtInf/Strd/CdtrRefInf/Ref") or _text(tx, "AddtlTxInf")
            desc = desc or _text(ntry, "AddtlNtryInf")
            if len(details) > 1:
                desc = clean(f"{desc or ''} (batch of {len(details)} payments)")
            ref = _text(ntry, "AcctSvcrRef") or (_text(tx, "Refs/AcctSvcrRef") if tx is not None else None)
            if ref and norm_ref(ref) in NO_REF:
                ref = None
            s["entries"].append({"booked_date": booked or value, "value_date": value, "amount": amount,
                                 "currency": ccy or s["currency"], "description": desc, "counterparty": cp,
                                 "counterparty_iban": norm_ref(cp_iban) or None, "ext_id": ref, "where": where})
        out.append(s)
    return out


# ---------- MT940 ----------

_TAG = re.compile(r"^:(\d{2}[A-Z]?):(.*)$", re.S)
_BAL = re.compile(r"^([CD])(\d{6})([A-Z]{3})(\d+,\d*)$")
_LINE61 = re.compile(r"^(\d{6})(\d{4})?(R?[CD])([A-Z])?(\d+,\d*)([A-Z][A-Z0-9]{3})?(.*)$")
_CODES = ("TRTP|IBAN|BIC|NAME|REMI|EREF|MARF|CSID|ORDP|BENM|ISDT|PREF|RTRN|SVCL|PURP|ULTD|ULTC|CNTP|"
          "USTD|STRD|IREF|ADDR|CITY|ID")
_SLASH = re.compile(rf"/({_CODES})/")


def _yymmdd(s: str, where: str) -> str:
    try:
        yy = int(s[:2])
        return date((1900 if yy > 79 else 2000) + yy, int(s[2:4]), int(s[4:6])).isoformat()
    except ValueError:
        raise ImportError_(f"{where}: bad date {s!r}") from None


def _mt_balance(value: str, where: str) -> dict:
    m = _BAL.match("".join(value.split()))
    if not m:
        raise ImportError_(f"{where}: cannot read balance {value!r}")
    amount = parse_decimal(m.group(4), ",")
    return {"date": _yymmdd(m.group(2), where), "currency": m.group(3),
            "amount": amount if m.group(1) == "C" else -amount}


def parse_info86(raw: str) -> dict:
    """Split an MT940 :86: field into description / counterparty / IBAN where its structure is known."""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    joined = "".join(lines)
    out = {"description": None, "counterparty": None, "counterparty_iban": None}
    if _SLASH.search(joined):                              # /NAME/.../REMI/... (Dutch banks)
        parts = _SLASH.split(joined)
        fields: dict[str, str] = {}
        for code, val in zip(parts[1::2], parts[2::2]):
            fields.setdefault(code, val.strip().strip("/").strip())
        if fields.get("CNTP"):                             # /CNTP/iban/bic/name/city/
            bits = fields["CNTP"].split("/")
            fields.setdefault("IBAN", bits[0])
            if len(bits) > 2:
                fields.setdefault("NAME", bits[2])
        remi = fields.get("REMI") or fields.get("USTD") or fields.get("STRD") or ""
        out.update(description=clean(remi.lstrip("/")), counterparty=clean(fields.get("NAME")),
                   counterparty_iban=norm_ref(fields.get("IBAN")) or None)
    elif re.search(r"\?\d\d", joined):                     # ?20..?29 purpose, ?32 ?33 name, ?31 account
        fields = {}
        for code, val in re.findall(r"\?(\d\d)([^?]*)", joined):
            fields[code] = fields.get(code, "") + val
        purpose = "".join(fields.get(str(c), "") for c in list(range(20, 30)) + list(range(60, 64)))
        out.update(description=clean(purpose) or clean(fields.get("00")),
                   counterparty=clean(fields.get("32", "") + fields.get("33", "")),
                   counterparty_iban=norm_ref(fields.get("31")) or None)
    out["description"] = out["description"] or clean(" ".join(lines))
    return out


def parse_mt940(text: str) -> list[dict]:
    fields: list[tuple[str, str, int]] = []                # (tag, value, line number)
    for no, line in enumerate(text.splitlines(), 1):
        line = line.rstrip("\r")
        m = _TAG.match(line)
        if m:
            fields.append((m.group(1), m.group(2), no))
        elif fields and line.strip() and line.strip() not in ("-", "-}") and not line.startswith("{"):
            tag, value, n = fields[-1]
            fields[-1] = (tag, value + "\n" + line, n)
    out: list[dict] = []
    s = entry = None
    for tag, value, no in fields:
        where = f"line {no} (:{tag}:)"
        if tag == "20" or s is None:
            s = _statement(statement_id=clean(value) if tag == "20" else None)
            out.append(s)
            entry = None
            if tag == "20":
                continue
        if tag == "25":
            s["account_ref"] = clean(value)
        elif tag == "28C":
            s["statement_id"] = clean(f"{s['statement_id'] or ''} {value}")
        elif tag in ("60F", "60M"):
            if s["opening"] is None:
                s["opening"] = _mt_balance(value, where)
                s["currency"] = s["opening"]["currency"]
        elif tag in ("62F", "62M"):
            s["closing"] = _mt_balance(value, where)
            s["currency"] = s["currency"] or s["closing"]["currency"]
            entry = None
        elif tag == "61":
            first, _, extra = value.partition("\n")
            m = _LINE61.match(first.strip())
            if not m:
                raise ImportError_(f"{where}: cannot read statement line {first!r}")
            value_date = _yymmdd(m.group(1), where)
            booked = value_date
            if m.group(2):
                vd = date.fromisoformat(value_date)
                try:
                    cands = [date(vd.year + k, int(m.group(2)[:2]), int(m.group(2)[2:])) for k in (-1, 0, 1)]
                except ValueError:
                    raise ImportError_(f"{where}: bad entry date {m.group(2)!r}") from None
                booked = min(cands, key=lambda c: abs((c - vd).days)).isoformat()
            amount = parse_decimal(m.group(5), ",")
            if m.group(3) in ("D", "RC"):                  # debit, or reversal of a credit: money out
                amount = -amount
            ref = m.group(7).partition("//")[2].strip() or None
            if ref and norm_ref(ref) in NO_REF:
                ref = None
            entry = {"booked_date": booked, "value_date": value_date, "amount": amount,
                     "currency": s["currency"], "description": clean(extra), "counterparty": None,
                     "counterparty_iban": None, "ext_id": ref, "where": where}
            s["entries"].append(entry)
        elif tag == "86" and entry is not None:
            info = parse_info86(value)
            info["description"] = info["description"] or entry["description"]
            entry.update(info)
            entry = None
    out = [s for s in out if s["entries"] or s["opening"] or s["closing"]]
    if not out:
        raise ImportError_("no MT940 statement found in the file")
    for s in out:
        for e in s["entries"]:
            e["currency"] = e["currency"] or s["currency"]
    return out


# ---------- CSV through a profile ----------

def parse_bank_csv(path, profile: dict, account_ref: str | None) -> list[dict]:
    table = Table(path, profile)
    sign = profile.get("sign", {"mode": "signed"})
    mode = sign.get("mode", "signed")
    specs = dict(profile.get("columns", {}))
    required = ["booked_date"]
    if mode == "debit_credit_columns":
        specs["_debit"], specs["_credit"] = sign.get("debit"), sign.get("credit")
        required += ["_debit", "_credit"]
    else:
        required.append("amount")
        if mode == "indicator":
            specs["_indicator"] = sign.get("column")
            required.append("_indicator")
        elif mode != "signed":
            raise ImportError_(f"profile sign.mode {mode!r} is not supported")
    cols = table.columns(specs, tuple(required))
    dec, thou = profile.get("decimal", "."), profile.get("thousands", "")
    fmt = profile.get("date_format", "%Y-%m-%d")
    debit_words = {v.casefold() for v in sign.get("debit_values", [])}
    credit_words = {v.casefold() for v in sign.get("credit_values", [])}
    s = _statement(statement_id="csv", account_ref=account_ref)
    errors: list[str] = []
    running: list[tuple[str, Decimal, Decimal]] = []       # (date, amount, balance after) in file order
    own = norm_ref(account_ref)
    for line_no, values in table.rows:
        get = lambda k: Table.value(values, cols.get(k))   # noqa: E731
        try:
            row_acct = norm_ref(get("account_ref"))
            if row_acct and own and row_acct != own:
                s["other_account_rows"] += 1
                continue
            booked = parse_date(get("booked_date"), fmt)
            if mode == "debit_credit_columns":
                debit = parse_decimal(get("_debit"), dec, thou) if get("_debit") else ZERO
                credit = parse_decimal(get("_credit"), dec, thou) if get("_credit") else ZERO
                if not get("_debit") and not get("_credit"):
                    raise ValueError("both the debit and the credit column are empty")
                amount = abs(credit) - abs(debit)
            else:
                amount = parse_decimal(get("amount"), dec, thou)
                if mode == "indicator":
                    word = get("_indicator").casefold()
                    if word in debit_words:
                        amount = -abs(amount)
                    elif word in credit_words:
                        amount = abs(amount)
                    else:
                        raise ValueError(f"direction {get('_indicator')!r} is neither a debit nor a credit value")
            ref = get("reference") or None
            entry = {"booked_date": booked,
                     "value_date": parse_date(get("value_date"), fmt) if get("value_date") else None,
                     "amount": amount, "currency": (get("currency") or "").upper() or None,
                     "description": clean(get("description")), "counterparty": clean(get("counterparty")),
                     "counterparty_iban": norm_ref(get("counterparty_iban")) or None,
                     "ext_id": None if ref is None or norm_ref(ref) in NO_REF else ref,
                     "where": f"line {line_no}"}
            if get("balance"):
                running.append((booked, amount, parse_decimal(get("balance"), dec, thou)))
            s["entries"].append(entry)
        except ValueError as e:
            errors.append(f"line {line_no}: {e}")
    if errors:
        raise RowErrors(errors)
    _balances_from_running(s, running)
    return [s]


def _balances_from_running(s: dict, running: list[tuple[str, Decimal, Decimal]]) -> None:
    """Derive opening and closing balances from a 'balance after entry' column, in either file order."""
    if not running:
        return
    if len(running) != len(s["entries"]):
        s["warnings"].append("the balance column is empty on some rows; balances were not taken from the file")
        return
    oldest_first = all(running[i][2] == running[i - 1][2] + running[i][1] for i in range(1, len(running)))
    newest_first = all(running[i][2] == running[i + 1][2] + running[i][1] for i in range(len(running) - 1))
    if oldest_first and running[0][0] <= running[-1][0]:
        first, last = running[0], running[-1]
    elif newest_first:
        first, last = running[-1], running[0]
    else:
        s["warnings"].append("the balance column does not follow from the amounts row by row (rows missing "
                             "or out of order); balances were not taken from the file")
        return
    s["opening"] = {"date": first[0], "amount": first[2] - first[1], "derived": True}
    s["closing"] = {"date": last[0], "amount": last[2]}
