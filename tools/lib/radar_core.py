"""Radar definitions and finding logic: front-matter parsing, dotted paths, check types, templates.

Pure functions only (no database, no subprocess), so every rule here can be unit-tested directly.
tools/radar_run.py does the I/O. The full description of the front matter is in that tool's docstring.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
OPS = [">=", "<=", "==", "!=", ">", "<"]          # two-character operators first, for parsing
CHECK_TYPES = ("threshold", "each", "changed")
FORMATS = ("money", "pct", "pct0", "pct2", "abspct", "int", "abs")
TOP_KEYS = {"name", "description", "enabled", "schedule", "check", "args", "find", "silence_days", "message"}
FIND_KEYS = {
    "threshold": {"type", "path", "op", "limit", "message"},
    "each": {"type", "path", "key", "where", "fingerprint_fields", "message"},
    "changed": {"type", "path", "over", "key", "where", "by_pct", "by_abs", "report", "message"},
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# The only tools a Radar may run: they read the ledger and write nothing (radar_run.py is here for its
# own read-only 'probe' subcommand).
READ_ONLY_CHECKS = {"net_worth.py", "allocation.py", "drift.py", "cashflow.py", "performance.py", "fees.py",
                    "data_quality.py", "reconcile.py", "stress_test.py", "fi_date.py", "debt.py", "radar_run.py",
                    "net_worth_change.py", "income.py", "budget.py", "dates.py", "goals_targets.py",
                    "health_check.py", "today.py", "txn_note.py", "spending_check.py", "holding_note.py"}
# Tools that can also write: a Radar may only call the subcommand(s) listed here, as its first argument(s).
# radar_run.py is listed for its 'probe' only: 'triage set' and 'run --send' write.
READ_ONLY_SUBCOMMANDS = {"budget.py": [["status"]], "dates.py": [["list"]],
                         "goals_targets.py": [["goal", "progress"]], "radar_run.py": [["probe"]],
                         "txn_note.py": [["candidates"]], "holding_note.py": [["check"]]}
CHECK_RE = re.compile(r"^[a-z][a-z0-9_]*\.py$")
PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][^{}:]*)(?::([a-z0-9]+))?\}")
MAX_LINES = 12                                     # finding lines printed in one alert


class RadarError(Exception):
    """A Radar definition that cannot be used, or a tool result that does not fit it."""


# ---------- front matter (a small, strict subset of YAML) ----------

def _scalar(text: str, where: str):
    """One scalar: quoted string, true/false, null, or a bare string (numbers stay strings)."""
    text = text.strip()
    if not text:
        return ""
    if text[0] in "\"'":
        quote = text[0]
        if len(text) < 2 or text[-1] != quote:
            raise RadarError(f"{where}: unterminated quoted string {text!r}")
        body = text[1:-1]
        if quote == '"':
            body = body.replace('\\"', '"').replace("\\\\", "\\")
        return body
    if " #" in text:                               # trailing comment on an unquoted value
        text = text.split(" #", 1)[0].rstrip()
    low = text.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    return text


def _split_inline(body: str, where: str) -> list[str]:
    """Split the inside of [a, "b, c", d] on commas outside quotes."""
    parts, cur, quote = [], "", None
    for ch in body:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch == ",":
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if quote:
        raise RadarError(f"{where}: unterminated quote in list")
    if cur.strip() or parts:
        parts.append(cur)
    return [p for p in (x.strip() for x in parts) if p != ""]


def _value(text: str, where: str):
    text = text.strip()
    if text.startswith("["):
        if not text.endswith("]"):
            raise RadarError(f"{where}: a list must open and close on one line: {text!r}")
        return [_scalar(p, where) for p in _split_inline(text[1:-1], where)]
    if text.startswith("{") and text.endswith("}") and ":" in text and not PLACEHOLDER_RE.search(text):
        raise RadarError(f"{where}: inline mappings are not supported")
    if text in ("|", ">", "|-", ">-"):
        raise RadarError(f"{where}: multi-line strings are not supported; put the text in quotes on one line")
    return _scalar(text, where)


def _key_value(text: str, where: str) -> tuple[str, str]:
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*):(?:\s+(.*))?$", text)
    if not m:
        raise RadarError(f"{where}: expected 'key: value', got {text!r}")
    return m.group(1), (m.group(2) or "")


def read_front_matter(path: Path) -> list[tuple[int, str]]:
    """The lines between the opening and the closing '---'. Reading stops there: the SOP body below
    the front matter is never read."""
    lines: list[tuple[int, str]] = []
    with open(path, encoding="utf-8") as f:
        first = f.readline()
        if first.strip() != "---":
            raise RadarError("the file must start with a '---' line (front matter)")
        for n, raw in enumerate(f, start=2):
            line = raw.rstrip("\n").rstrip("\r")
            if line.strip() == "---":
                return lines
            lines.append((n, line))
    raise RadarError("front matter is not closed with a '---' line")


def parse_front_matter(lines: list[tuple[int, str]]) -> dict:
    """Parse the supported subset: top-level 'key: value', inline lists, and block lists whose items
    are scalars or one-level mappings. Anything else is an error, never a guess."""
    out: dict = {}
    current_key = None          # top-level key that owns the block being read
    current_item = None         # mapping being filled inside a block list
    item_indent = None
    for n, raw in lines:
        where = f"line {n}"
        if "\t" in raw:
            raise RadarError(f"{where}: tabs are not allowed, indent with spaces")
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        text = raw.strip()
        if indent == 0:
            key, rest = _key_value(text, where)
            if key in out:
                raise RadarError(f"{where}: key '{key}' appears twice")
            current_item = None
            if rest == "":
                out[key] = []
                current_key = key
            else:
                out[key] = _value(rest, where)
                current_key = None
            continue
        if current_key is None:
            raise RadarError(f"{where}: unexpected indented line")
        if text.startswith("- ") or text == "-":
            body = text[1:].strip()
            item_indent = indent + 2
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*:(\s|$)", body):
                k, rest = _key_value(body, where)
                current_item = {k: _value(rest, where)}
                out[current_key].append(current_item)
            else:
                current_item = None
                out[current_key].append(_value(body, where))
            continue
        if current_item is None or indent < (item_indent or 0):
            raise RadarError(f"{where}: expected a '- ' list item under '{current_key}'")
        k, rest = _key_value(text, where)
        if k in current_item:
            raise RadarError(f"{where}: key '{k}' appears twice in one list item")
        current_item[k] = _value(rest, where)
    return out


# ---------- numbers, paths, conditions ----------

def to_decimal(value) -> Decimal | None:
    """Decimal for ints, floats and numeric strings; None for everything else (bools included)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            return None
        return d if d.is_finite() else None
    return None


def get_path(obj, path: str):
    """Value at a dotted path. Returns (found, value).

    Segments: a dict key; an integer = list index (negative counts from the end);
    'field=value' = the first item of a list whose field equals value (compared as text).
    """
    cur = obj
    for seg in str(path).split("."):
        if isinstance(cur, list):
            if re.fullmatch(r"-?\d+", seg):
                i = int(seg)
                if not -len(cur) <= i < len(cur):
                    return False, None
                cur = cur[i]
            elif "=" in seg:
                field, want = seg.split("=", 1)
                for item in cur:
                    if isinstance(item, dict) and str(item.get(field)) == want:
                        cur = item
                        break
                else:
                    return False, None
            else:
                return False, None
        elif isinstance(cur, dict):
            if seg not in cur:
                return False, None
            cur = cur[seg]
        else:
            return False, None
    return True, cur


def parse_condition(text: str) -> dict:
    """'field op value' -> {field, op, value}. value: number, true/false/null, or text (quotes optional)."""
    for op in OPS:
        m = re.match(rf"^\s*([A-Za-z_][\w.\-]*)\s*{re.escape(op)}\s*(.+?)\s*$", str(text))
        if m:
            return {"field": m.group(1), "op": op, "value": _scalar(m.group(2), "condition")}
    raise RadarError(f"condition {text!r} is not 'field op value' with op one of {' '.join(OPS)}")


def compare(left, op: str, right) -> bool:
    """Numeric comparison when both sides are numbers; otherwise only == and != (as text) can hold.
    A null on either side makes every ordering comparison false."""
    a, b = to_decimal(left), to_decimal(right)
    if a is not None and b is not None:
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b, "==": a == b, "!=": a != b}[op]
    if op in ("==", "!="):
        norm = lambda v: None if v is None else (str(v).lower() if isinstance(v, bool) else str(v))
        same = norm(left) == norm(right)
        return same if op == "==" else not same
    return False


def _matches(item: dict, conditions: list[dict]) -> bool:
    for c in conditions:
        found, value = get_path(item, c["field"])
        if not compare(value if found else None, c["op"], c["value"]):
            return False
    return True


def item_key(item: dict, key_fields: list[str], where: str) -> str:
    parts = []
    for f in key_fields:
        found, v = get_path(item, f)
        if not found or v is None or isinstance(v, (dict, list)):
            raise RadarError(f"{where}: an item has no usable key field '{f}'")
        parts.append(str(v))
    return " / ".join(parts)


# ---------- validation ----------

def parse_schedule(text) -> dict:
    s = str(text).strip().lower()
    if s == "daily":
        return {"kind": "daily"}
    m = re.fullmatch(r"weekly:([a-z]{3})", s)
    if m and m.group(1) in WEEKDAYS:
        return {"kind": "weekly", "weekday": WEEKDAYS.index(m.group(1))}
    m = re.fullmatch(r"monthly:(\d{1,2})", s)
    if m and 1 <= int(m.group(1)) <= 31:
        return {"kind": "monthly", "day": int(m.group(1))}
    raise RadarError(f"schedule {text!r} must be daily, weekly:<mon..sun> or monthly:<1..31>")


def _number(value, what: str) -> Decimal:
    d = to_decimal(value)
    if d is None:
        raise RadarError(f"{what} must be a number, got {value!r}")
    return d


def _str_list(value, what: str) -> list[str]:
    if isinstance(value, str) and value:
        return [value]
    if isinstance(value, list) and value and all(isinstance(v, str) and v for v in value):
        return value
    raise RadarError(f"{what} must be a field name or a list of field names")


def check_template(template, what: str) -> str:
    if not isinstance(template, str) or not template.strip():
        raise RadarError(f"{what} must be a non-empty text")
    for m in PLACEHOLDER_RE.finditer(template):
        if m.group(2) and m.group(2) not in FORMATS:
            raise RadarError(f"{what}: unknown format ':{m.group(2)}' (known: {', '.join(FORMATS)})")
    return template


def validate(raw: dict, slug: str) -> dict:
    """Turn parsed front matter into a checked Radar definition. Raises RadarError on anything unclear."""
    if not SLUG_RE.match(slug):
        raise RadarError(f"file name '{slug}' must be lower-case letters, digits and dashes")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise RadarError(f"unknown key(s): {', '.join(sorted(unknown))}")
    for key in ("name", "schedule", "check", "find"):
        if raw.get(key) in (None, "", []):
            raise RadarError(f"'{key}' is required")
    if not isinstance(raw["name"], str):
        raise RadarError("'name' must be text")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise RadarError("'enabled' must be true or false")
    check = raw["check"]
    if not isinstance(check, str) or not CHECK_RE.match(check):
        raise RadarError("'check' must be the file name of a tool in tools/, e.g. drift.py (no path)")
    args = raw.get("args", [])
    if not isinstance(args, list) or any(isinstance(a, (dict, list)) or a is None for a in args):
        raise RadarError("'args' must be a list of plain values, e.g. [concentration, --threshold, 0.10]")
    args = [str(a).lower() if isinstance(a, bool) else str(a) for a in args]
    for a in args:
        if a.startswith("--db") or a.startswith("--as") or a in ("--d", "--a"):
            raise RadarError(f"'args' may not contain {a}: radar_run.py passes the ledger and the date itself")
    if check not in READ_ONLY_CHECKS:
        raise RadarError(f"'check' must be one of the read-only tools: {', '.join(sorted(READ_ONLY_CHECKS))}")
    allowed = READ_ONLY_SUBCOMMANDS.get(check)
    if allowed is not None and not any(args[:len(a)] == a for a in allowed):
        raise RadarError(f"{check} can also change the ledger: a Radar may only run "
                         + " or ".join(f"'{check} {' '.join(a)}'" for a in allowed)
                         + ", given as the first value(s) of 'args'")
    silence = raw.get("silence_days", "30")
    if not re.fullmatch(r"\d+", str(silence)):
        raise RadarError("'silence_days' must be a whole number of days (0 = remind on every run)")
    default_msg = raw.get("message")
    if default_msg is not None:
        check_template(default_msg, "'message'")
    if not isinstance(raw["find"], list) or not all(isinstance(f, dict) for f in raw["find"]):
        raise RadarError("'find' must be a list of checks, each starting with '- type: ...'")
    finds = []
    for i, f in enumerate(raw["find"]):
        what = f"find[{i}]"
        kind = f.get("type")
        if kind not in CHECK_TYPES:
            raise RadarError(f"{what}: type must be one of {', '.join(CHECK_TYPES)}")
        extra = set(f) - FIND_KEYS[kind]
        if extra:
            raise RadarError(f"{what}: key(s) not valid for type '{kind}': {', '.join(sorted(extra))}")
        msg = f.get("message", default_msg)
        if msg is None:
            raise RadarError(f"{what}: no message template (give 'message' here or at the top level)")
        spec = {"index": i, "type": kind, "message": check_template(msg, f"{what}.message")}
        if kind == "threshold":
            if not isinstance(f.get("path"), str) or f.get("op") not in OPS:
                raise RadarError(f"{what}: threshold needs 'path' and 'op' ({' '.join(OPS)})")
            spec.update(path=f["path"], op=f["op"], limit=_number(f.get("limit"), f"{what}.limit"))
        elif kind == "each":
            if not isinstance(f.get("path"), str):
                raise RadarError(f"{what}: each needs 'path' (the list to go over)")
            spec.update(path=f["path"], key=_str_list(f.get("key"), f"{what}.key"),
                        where=_conditions(f.get("where"), what),
                        fingerprint_fields=_str_list(f["fingerprint_fields"], f"{what}.fingerprint_fields")
                        if f.get("fingerprint_fields") else [])
        else:
            over = f.get("over")
            if over is None:
                if not isinstance(f.get("path"), str):
                    raise RadarError(f"{what}: changed needs 'path', or 'over' + 'key' for a list")
                for bad in ("key", "where", "report"):
                    if bad in f:
                        raise RadarError(f"{what}: '{bad}' only applies together with 'over'")
                spec.update(over=None, path=f["path"])
            else:
                if not isinstance(over, str):
                    raise RadarError(f"{what}: 'over' must be the path of a list")
                spec.update(over=over, key=_str_list(f.get("key"), f"{what}.key"),
                            where=_conditions(f.get("where"), what), path=f.get("path"))
                if spec["path"] is not None and not isinstance(spec["path"], str):
                    raise RadarError(f"{what}: 'path' must be a field of the list items")
            membership = over is not None and spec["path"] is None
            report = f.get("report", "both" if membership else None)
            if membership:
                if report not in ("appeared", "disappeared", "both"):
                    raise RadarError(f"{what}: report must be appeared, disappeared or both")
                if "by_pct" in f or "by_abs" in f:
                    raise RadarError(f"{what}: by_pct/by_abs need a 'path' (the value to compare)")
            elif report is not None:
                raise RadarError(f"{what}: 'report' only applies when 'path' is left out")
            spec["report"] = report
            spec["by_pct"] = _number(f["by_pct"], f"{what}.by_pct") if "by_pct" in f else None
            spec["by_abs"] = _number(f["by_abs"], f"{what}.by_abs") if "by_abs" in f else None
            if not membership and spec["by_pct"] is None and spec["by_abs"] is None:
                raise RadarError(f"{what}: changed needs by_pct (percent) and/or by_abs (absolute amount)")
            for bound in ("by_pct", "by_abs"):
                if spec[bound] is not None and spec[bound] < 0:
                    raise RadarError(f"{what}: {bound} cannot be negative")
        finds.append(spec)
    return {
        "slug": slug, "name": raw["name"], "description": raw.get("description"), "enabled": enabled,
        "schedule": str(raw["schedule"]).strip().lower(), "schedule_parsed": parse_schedule(raw["schedule"]),
        "check": check, "args": args, "silence_days": int(silence), "find": finds,
    }


def _conditions(value, what: str) -> list[dict]:
    if value in (None, "", []):
        return []
    texts = value if isinstance(value, list) else [value]
    if not all(isinstance(t, str) for t in texts):
        raise RadarError(f"{what}.where must be 'field op value' or a list of those")
    return [parse_condition(t) for t in texts]


def load_radar(path: Path) -> dict:
    radar = validate(parse_front_matter(read_front_matter(path)), path.stem)
    radar["file"] = str(path)
    return radar


# ---------- schedule ----------

def period_start(schedule: dict, as_of: str) -> str:
    """First day of the schedule period that contains `as_of`: the day itself (daily), the latest
    scheduled weekday on or before it (weekly), or the latest scheduled day of the month on or before it
    (monthly; day 31 means the last day in shorter months)."""
    d = date.fromisoformat(as_of)
    if schedule["kind"] == "daily":
        return as_of
    if schedule["kind"] == "weekly":
        return (d - timedelta(days=(d.weekday() - schedule["weekday"]) % 7)).isoformat()

    def scheduled_day(year: int, month: int) -> date:
        nxt = date(year + (month == 12), month % 12 + 1, 1)
        return date(year, month, min(schedule["day"], (nxt - timedelta(days=1)).day))

    this = scheduled_day(d.year, d.month)
    if this <= d:
        return this.isoformat()
    prev = date(d.year, d.month, 1) - timedelta(days=1)
    return scheduled_day(prev.year, prev.month).isoformat()


# ---------- findings ----------

def _scalars(item: dict) -> dict:
    """The fields of an item that can go into a message or the stored result (no nested lists/dicts)."""
    return {k: v for k, v in item.items() if not isinstance(v, (dict, list))}


def _list_at(result: dict, path: str, what: str) -> list[dict]:
    found, value = get_path(result, path)
    if not found:
        raise RadarError(f"{what}: the tool result has no '{path}'")
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise RadarError(f"{what}: '{path}' is not a list of objects")
    return value


def _signature(spec: dict) -> str:
    """What a 'changed' check looks at. Stored with the observed values: after the definition is edited,
    old values are not compared with new ones (the next run starts a fresh baseline)."""
    where = [[c["field"], c["op"], str(c["value"])] for c in spec.get("where") or []]
    return json.dumps([spec.get("over"), spec.get("path"), spec.get("key"), where])


def _change(prev, cur, spec: dict) -> dict | None:
    """Compare two observed values. Returns the change fields when it exceeds the configured bound."""
    a, b = to_decimal(prev), to_decimal(cur)
    if a is None or b is None:
        if prev is None or cur is None or str(prev) == str(cur):
            return None                      # nothing to compare, or the same text
        return {"previous": prev, "current": cur, "change": None, "change_pct": None, "direction": "changed"}
    diff = b - a
    pct = (diff / abs(a)) if a != 0 else None
    over_abs = spec["by_abs"] is not None and abs(diff) > spec["by_abs"]
    over_pct = spec["by_pct"] is not None and diff != 0 and (pct is None or abs(pct) * 100 > spec["by_pct"])
    if not (over_abs or over_pct):
        return None
    return {"previous": str(prev), "current": str(cur), "change": str(diff),
            "change_pct": None if pct is None else str(pct.quantize(Decimal("0.0001"), ROUND_HALF_UP)),
            "direction": "up" if diff > 0 else "down"}


def evaluate(radar: dict, result: dict, baseline: dict | None) -> dict:
    """Apply every check in radar['find'] to a tool result.

    baseline = {"as_of": date, "observed": {...}} from the last settled run on an earlier date (or None).
    Returns {"findings": [...], "observed": {...}, "notes": [...]}. Each finding has: check (index),
    type, key, fingerprint (list) and fields (what the message template can use).
    """
    findings, observed, notes = [], {}, []
    base_obs = (baseline or {}).get("observed") or {}
    base_date = (baseline or {}).get("as_of")
    for spec in radar["find"]:
        idx, what = str(spec["index"]), f"find[{spec['index']}]"
        if spec["type"] == "threshold":
            found, value = get_path(result, spec["path"])
            if not found:
                raise RadarError(f"{what}: the tool result has no '{spec['path']}'")
            number = to_decimal(value)
            if number is None:
                notes.append(f"{what}: '{spec['path']}' is {json.dumps(value)}, not a number; nothing to compare")
                continue
            if compare(number, spec["op"], spec["limit"]):
                findings.append({"check": spec["index"], "type": "threshold", "key": spec["path"],
                                 "fingerprint": [spec["index"], "threshold"],
                                 "fields": {"value": str(value), "limit": str(spec["limit"]),
                                            "op": spec["op"], "path": spec["path"]}})
        elif spec["type"] == "each":
            seen = set()
            for item in _list_at(result, spec["path"], what):
                if not _matches(item, spec["where"]):
                    continue
                key = item_key(item, spec["key"], what)
                if key in seen:
                    raise RadarError(f"{what}: key '{key}' is not unique in '{spec['path']}'")
                seen.add(key)
                extra = [str(get_path(item, f)[1]) for f in spec["fingerprint_fields"]]
                findings.append({"check": spec["index"], "type": "each", "key": key,
                                 "fingerprint": [spec["index"], key, *extra],
                                 "fields": {**_scalars(item), "key": key}})
        elif spec["over"] is None:                               # changed: one value
            found, value = get_path(result, spec["path"])
            if not found:
                raise RadarError(f"{what}: the tool result has no '{spec['path']}'")
            if isinstance(value, (dict, list)):
                raise RadarError(f"{what}: '{spec['path']}' is not a single value")
            observed[idx] = {"of": _signature(spec), "value": value}
            prev = base_obs.get(idx)
            if prev is None or "value" not in prev or prev.get("of") != _signature(spec):
                notes.append(f"{what}: no earlier run to compare with yet")
                continue
            change = _change(prev["value"], value, spec)
            if change:
                findings.append({"check": spec["index"], "type": "changed", "key": spec["path"],
                                 "fingerprint": [spec["index"], spec["path"], base_date, change["direction"]],
                                 "fields": {**change, "key": spec["path"], "path": spec["path"],
                                            "previous_as_of": base_date}})
        else:                                                    # changed: a list, per item or membership
            items: dict[str, dict] = {}
            for item in _list_at(result, spec["over"], what):
                if not _matches(item, spec["where"]):
                    continue
                key = item_key(item, spec["key"], what)
                if key in items:
                    raise RadarError(f"{what}: key '{key}' is not unique in '{spec['over']}'")
                items[key] = item
            now = {}
            for key, item in items.items():
                value = None
                if spec["path"] is not None:
                    value = get_path(item, spec["path"])[1]
                    if isinstance(value, (dict, list)):
                        raise RadarError(f"{what}: '{spec['path']}' of '{key}' is not a single value")
                now[key] = value
            observed[idx] = {"of": _signature(spec), "items": now}
            prev = base_obs.get(idx)
            if prev is None or "items" not in prev or prev.get("of") != _signature(spec):
                notes.append(f"{what}: no earlier run to compare with yet")
                continue
            before = prev["items"]
            if spec["path"] is None:
                for key in sorted(set(now) | set(before)):
                    change = "appeared" if key not in before else "disappeared" if key not in now else None
                    if change and spec["report"] in (change, "both"):
                        findings.append({"check": spec["index"], "type": "changed", "key": key,
                                         "fingerprint": [spec["index"], key, base_date, change],
                                         "fields": {**_scalars(items.get(key, {})), "key": key,
                                                    "change": change, "previous_as_of": base_date}})
            else:
                for key in sorted(set(now) & set(before)):
                    change = _change(before[key], now[key], spec)
                    if change:
                        findings.append({"check": spec["index"], "type": "changed", "key": key,
                                         "fingerprint": [spec["index"], key, base_date, change["direction"]],
                                         "fields": {**_scalars(items[key]), **change, "key": key,
                                                    "previous_as_of": base_date}})
    return {"findings": findings, "observed": observed, "notes": notes}


def fingerprint(findings: list[dict]) -> str:
    """Hash of WHICH things were found (check index + key + extra fields), not of their values, so a
    position drifting from 31.0% to 31.1% is the same finding and does not alert again."""
    rows = sorted(json.dumps(f["fingerprint"], default=str) for f in findings)
    return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()[:32]


FAILED_FINGERPRINT = hashlib.sha256(b"radar could not run").hexdigest()[:32]


# ---------- messages ----------

def _fmt(value, fmt: str | None) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if fmt is None:
        return str(value)
    number = to_decimal(value)
    if number is None:
        return str(value)
    if fmt == "money":
        return f"{number.quantize(Decimal('0.01'), ROUND_HALF_UP):,.2f}"
    if fmt == "int":
        return f"{number.quantize(Decimal('1'), ROUND_HALF_UP):,}"
    if fmt == "abs":
        return str(abs(number))
    places = {"pct": 1, "abspct": 1, "pct0": 0, "pct2": 2}[fmt]
    pct = number * 100
    if fmt == "abspct":
        pct = abs(pct)
    return f"{pct.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)}%"


def render(template: str, fields: dict, result: dict, extra: dict) -> str:
    """Fill {placeholders}. Lookup order: the finding's fields, then 'result.<path>' in the whole tool
    result, then run-level names (radar, as_of). An unknown name is an error, never an empty gap.
    Formats: {x:money} 1,234.56 | {x:pct} fraction to 12.3% | {x:pct0} | {x:pct2} | {x:abspct} without
    sign | {x:int} | {x:abs}. A null value prints as n/a."""
    def sub(m: re.Match) -> str:
        name, fmt = m.group(1).strip(), m.group(2)
        if name.startswith("result."):
            found, value = get_path(result, name[len("result."):])
        else:
            found, value = get_path(fields, name)
            if not found and name in extra:
                found, value = True, extra[name]
        if not found:
            raise RadarError(f"message template uses {{{name}}} but the finding has no such field")
        if isinstance(value, (dict, list)):
            raise RadarError(f"message template uses {{{name}}} which is not a single value")
        return _fmt(value, fmt)
    return " ".join(PLACEHOLDER_RE.sub(sub, template).split())


def alert_text(radar: dict, as_of: str, lines: list[str]) -> str:
    shown = lines[:MAX_LINES]
    more = len(lines) - len(shown)
    count = f"{len(lines)} finding" + ("" if len(lines) == 1 else "s")
    body = [f"Radar: {radar['name']} (data as of {as_of})", f"{count}:"] + [f"- {ln}" for ln in shown]
    if more > 0:
        body.append(f"... and {more} more.")
    body.append(f"To have this explained, ask the agent about the '{radar['slug']}' Radar.")
    return "\n".join(body)


def failure_text(name: str, slug: str, as_of: str, error: str) -> str:
    return (f"Radar: {name} could not run (as of {as_of}).\n"
            f"Reason: {error}\n"
            f"Nothing was checked. After fixing the cause, run: radar_run.py run {slug}")
