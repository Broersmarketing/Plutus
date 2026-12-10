#!/usr/bin/env python3
"""Make a new Radar from an existing one, changing only its parameters.

Usage:
  python tools/radar_template.py list
  python tools/radar_template.py preview --from SLUG --slug NEW [--set KEY=VALUE ...]
  python tools/radar_template.py create  --from SLUG --slug NEW [--set KEY=VALUE ...] --confirm
         [--expect-sha256 HEX]
  (every subcommand also takes --radars-dir DIR; --db is accepted and ignored: no ledger is read)

Every file in workflows/radars/ can serve as a template. What may change (the parameters):
  name, description, enabled, schedule, silence_days    the top-level settings
  args.FLAG                                             the value after --FLAG in 'args' (not the flag itself)
  find.N.limit, find.N.op                               of a threshold check (N counts from 0)
  find.N.where                                          of an 'each' check, or a 'changed' check over a list
  find.N.by_pct, find.N.by_abs                          of a 'changed' check that compares a value
An empty value removes an optional parameter (description, where, by_pct, by_abs).
A where condition ('field op value') may only name a field the template itself already uses for the items
of that check: a field of its where, key, fingerprint_fields or path, or one its message prints ({field}).
Those fields are known to exist in the tool's output, so a typo cannot silently match nothing. With > >= <
<= the value must be a number (an ordering of text would never hold).
What never changes: 'check' (the tool), the subcommands and flags in 'args', and the type, path, over, key,
report, fingerprint_fields and message of every check. A value given for anything else is refused.

preview prints the exact text of the new file (front matter and body) and writes nothing. create writes it
only with --confirm, only when the name is new (it never overwrites), and only when the new file parses and
validates with the same code that runs Radars (tools/lib/radar_core.py). With --expect-sha256 it also
refuses unless the text is exactly the one that was previewed. The body is the template's SOP with one line
on top saying where it came from. No model is called; nothing is run or sent.
Output: JSON.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db  # noqa: E402
from tools.lib import radar_core as core  # noqa: E402
from tools.lib.radar_core import RadarError  # noqa: E402

RADARS_DIR = db.ROOT / "workflows" / "radars"
TOP_PARAMS = ("name", "description", "enabled", "schedule", "silence_days")
OPTIONAL = ("description", "where", "by_pct", "by_abs")
FIXED_FIND = ("type", "path", "over", "key", "report", "fingerprint_fields", "message")
NUMBER_RE = re.compile(r"^-?[0-9]{1,12}(\.[0-9]{1,8})?$")
ARG_RE = re.compile(r"^[A-Za-z0-9._:][A-Za-z0-9._:-]{0,39}$")
BARE_RE = re.compile(r"^[A-Za-z0-9._:/+-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------- reading a template ----------

def split_file(path: Path) -> tuple[dict, str]:
    """(parsed front matter, body below the closing '---')."""
    raw = core.parse_front_matter(core.read_front_matter(path))
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    closing = next(i for i, ln in enumerate(lines) if i > 0 and ln.strip() == "---")
    return raw, "".join(lines[closing + 1:])


def load_template(radars_dir: Path, slug: str) -> tuple[dict, str, dict]:
    if not isinstance(slug, str) or not core.SLUG_RE.match(slug):
        db.fail(f"'{slug}' is not a Radar name (lower-case letters, digits and dashes)")
    path = radars_dir / f"{slug}.md"
    if not path.is_file():
        known = ", ".join(sorted(p.stem for p in radars_dir.glob("*.md"))) or "none"
        db.fail(f"no Radar '{slug}' to use as a template (known: {known})")
    try:
        raw, body = split_file(path)
        checked = core.load_radar(path)
    except (RadarError, StopIteration) as e:
        db.fail(f"the template '{slug}' is not a valid Radar itself: {e}")
    return raw, body, checked


def _args_params(args: list) -> dict[str, int]:
    """'args.FLAG' -> index of the value that follows --FLAG. A flag that appears twice is not a parameter."""
    out, seen = {}, set()
    for i in range(1, len(args)):
        flag, value = str(args[i - 1]), str(args[i])
        if flag.startswith("--") and not value.startswith("--"):
            key = "args." + flag[2:]
            if key in seen:
                out.pop(key, None)
            else:
                out[key] = i
            seen.add(key)
    return out


def _find_params(f: dict) -> list[str]:
    kind = f.get("type")
    if kind == "threshold":
        return ["op", "limit"]
    if kind == "each":
        return ["where"]
    if kind == "changed":
        keys = ["where"] if f.get("over") is not None else []
        if f.get("path") is not None:
            keys += ["by_pct", "by_abs"]
        return keys
    return []


def parameters(raw: dict) -> list[dict]:
    """Every value of this template that may change, with its current value (None = not set)."""
    out = []
    kinds = {"name": "text", "description": "text", "enabled": "true_false", "schedule": "schedule",
             "silence_days": "days"}
    for k in TOP_PARAMS:
        v = raw.get(k)
        out.append({"key": k, "value": _show(v), "kind": kinds[k], "optional": k in OPTIONAL,
                    "label": k.replace("_", " ")})
    args = raw.get("args") or []
    for key, i in _args_params(args).items():
        out.append({"key": key, "value": _show(args[i]), "kind": "argument", "optional": False,
                    "label": f"value after {args[i - 1]} for {raw.get('check')}"})
    for n, f in enumerate(raw.get("find") or []):
        if not isinstance(f, dict):
            continue
        about = f"check {n + 1} ({f.get('type')} on {f.get('path') or f.get('over')})"
        for k in _find_params(f):
            where = f.get(k)
            if k == "where" and isinstance(where, list):
                for j, cond in enumerate(where):
                    out.append({"key": f"find.{n}.where.{j}", "value": _show(cond), "kind": "condition",
                                "optional": False, "label": f"{about}: condition {j + 1}"})
                continue
            out.append({"key": f"find.{n}.{k}", "value": _show(where),
                        "kind": {"op": "operator", "where": "condition"}.get(k, "number"),
                        "optional": k in OPTIONAL, "label": f"{about}: {k.replace('_', ' ')}"})
    return out


def _show(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return None if v is None else str(v)


# ---------- checking one value ----------

def _plain(value: str, what: str, longest: int) -> str:
    if not 1 <= len(value) <= longest or not value.isprintable() or "\\" in value:
        db.fail(f"{what} must be 1 to {longest} plain characters (no backslash)")
    return value


COMPUTED = {"key", "value", "limit", "op", "path", "previous", "current", "change", "change_pct", "direction",
            "previous_as_of", "radar", "as_of"}       # message fields the Radar code adds, not the tool's items


def item_fields(f: dict, default_message: str | None) -> set[str]:
    """The fields of one check's items that the template already relies on."""
    out = set()
    where = f.get("where")
    for cond in (where if isinstance(where, list) else [where] if where else []):
        try:
            out.add(core.parse_condition(cond)["field"])
        except RadarError:
            pass
    for k in ("key", "fingerprint_fields"):
        v = f.get(k)
        out.update(v if isinstance(v, list) else [v] if isinstance(v, str) else [])
    if f.get("over") is not None and isinstance(f.get("path"), str):
        out.add(f["path"])
    for m in core.PLACEHOLDER_RE.finditer(str(f.get("message") or default_message or "")):
        name = m.group(1).strip()
        if not name.startswith("result.") and name not in COMPUTED:
            out.add(name)
    return out


def checked_value(param: dict, value: str, fields: set[str] | None = None):
    """The value as it will be stored, or db.fail. None removes an optional parameter."""
    key, kind = param["key"], param["kind"]
    value = value.strip()
    if value == "":
        if param["optional"]:
            return None
        db.fail(f"{key} cannot be left empty")
    if kind == "text":
        return _plain(value, key, 80 if key == "name" else 200)
    if kind == "true_false":
        if value.lower() not in ("true", "false"):
            db.fail(f"{key} must be true or false")
        return value.lower() == "true"
    if kind == "schedule":
        try:
            core.parse_schedule(value)
        except RadarError as e:
            db.fail(str(e))
        return value.lower()
    if kind == "days":
        if not re.fullmatch(r"[0-9]{1,4}", value):
            db.fail(f"{key} must be a whole number of days (0 to 9999)")
        return str(int(value))
    if kind == "argument":
        if not ARG_RE.match(value):
            db.fail(f"{key} must be one word of letters, digits, '.', ':', '_' or '-' (not starting with '-')")
        return value
    if kind == "operator":
        if value not in core.OPS:
            db.fail(f"{key} must be one of {' '.join(core.OPS)}")
        return value
    if kind == "number":
        if not NUMBER_RE.match(value):
            db.fail(f"{key} must be a plain number, e.g. 12 or 0.25")
        return value
    if kind == "condition":
        _plain(value, key, 200)
        try:
            cond = core.parse_condition(value)
        except RadarError as e:
            db.fail(str(e))
        if fields is not None and cond["field"] not in fields:
            db.fail(f"{key}: '{cond['field']}' is not a field this check already uses; use one of "
                    + ", ".join(sorted(fields)))
        if cond["op"] in (">", ">=", "<", "<=") and core.to_decimal(cond["value"]) is None:
            db.fail(f"{key}: {cond['op']} needs a number to compare with, got {cond['value']!r}")
        return value
    db.fail(f"{key} cannot be changed")


# ---------- writing the file ----------

def _scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    s = str(v)
    if BARE_RE.match(s) and s.lower() not in ("true", "false", "null", "~"):
        return s
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _value(v) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_scalar(x) for x in v) + "]"
    return _scalar(v)


def front_matter(raw: dict) -> str:
    lines = ["---"]
    for k, v in raw.items():
        if k == "find":
            lines.append("find:")
            for f in v:
                for j, (fk, fv) in enumerate(f.items()):
                    lines.append(("  - " if j == 0 else "    ") + f"{fk}: {_value(fv)}")
        else:
            lines.append(f"{k}: {_value(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _fixed(raw: dict) -> list:
    """Everything a template may not change, for the check that nothing else moved."""
    args = [str(a) for a in raw.get("args") or []]
    values = set(_args_params(raw.get("args") or []).values())
    return [raw.get("check"), [a if i not in values else None for i, a in enumerate(args)], raw.get("message"),
            [[f.get(k) for k in FIXED_FIND] for f in raw.get("find") or []]]


def make(radars_dir: Path, template: str, slug: str, sets: list[str]) -> dict:
    raw, body, _ = load_template(radars_dir, template)
    if not isinstance(slug, str) or not core.SLUG_RE.match(slug) or len(slug) > 60:
        db.fail("the new Radar's name must be lower-case letters, digits and dashes (at most 60), "
                "starting with a letter or digit, e.g. concentration-strict")
    target = radars_dir / f"{slug}.md"
    if target.exists() or any(p.stem.lower() == slug for p in radars_dir.glob("*.md")):
        db.fail(f"a Radar called '{slug}' already exists; nothing is overwritten. Choose another name")
    params = {p["key"]: p for p in parameters(raw)}
    new = {k: (list(v) if isinstance(v, list) else v) for k, v in raw.items()}
    new["find"] = [dict(f) for f in raw["find"]]
    if "args" in new:
        new["args"] = list(new["args"])
    changes, done = [], set()
    for item in sets:
        key, eq, value = str(item).partition("=")
        key = key.strip()
        if not eq:
            db.fail(f"--set needs KEY=VALUE, got {item!r}")
        if key in done:
            db.fail(f"{key} is given twice")
        done.add(key)
        if key not in params:
            if key == "check" or key.startswith("args"):
                db.fail(f"{key} cannot be changed: a Radar from a template keeps the template's tool and its "
                        "subcommands and flags; only the values after a flag are parameters")
            db.fail(f"{key} cannot be changed from a template. Parameters of '{template}': "
                    + ", ".join(params))
        fields = None
        if params[key]["kind"] == "condition":
            fields = item_fields(raw["find"][int(key.split(".")[1])], raw.get("message"))
        value = checked_value(params[key], value, fields)
        old = params[key]["value"]
        if _show(value) == old:
            continue
        changes.append({"key": key, "from": old, "to": _show(value)})
        parts = key.split(".")
        if parts[0] == "args":
            new["args"][_args_params(raw["args"])[key]] = value
        elif parts[0] == "find":
            f = new["find"][int(parts[1])]
            if len(parts) == 4:
                f["where"] = list(f["where"])
                f["where"][int(parts[3])] = value
            elif value is None:
                f.pop(parts[2], None)
            else:
                if parts[2] not in f and "message" in f:     # a new key goes before the message, for reading
                    msg = f.pop("message")
                    f[parts[2]] = value
                    f["message"] = msg
                else:
                    f[parts[2]] = value
        elif value is None:
            new.pop(key, None)
        elif key not in new and key == "description":         # keep the description next to the name
            new = {**{k: v for k, v in new.items() if k == "name"}, "description": value,
                   **{k: v for k, v in new.items() if k != "name"}}
        else:
            new[key] = value
    if not changes:
        db.fail("nothing would change: a copy with the same parameters would only report the same things twice")
    fm = front_matter(new)
    provenance = (f"> Made from the `{template}` Radar on {db.today()} with: "
                  + "; ".join(f"{c['key']} {c['from'] if c['from'] is not None else '(none)'} -> "
                              f"{c['to'] if c['to'] is not None else '(removed)'}" for c in changes)
                  + ". The text below is the template's own SOP: where it names a limit or a schedule, the "
                    "front matter above is what counts.\n\n")
    text = fm + provenance + body.lstrip("\n")
    # the file must read back exactly as intended, and validate with the code that runs Radars
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / f"{slug}.md"
        probe.write_text(text, encoding="utf-8")
        try:
            parsed = core.parse_front_matter(core.read_front_matter(probe))
            checked = core.load_radar(probe)
        except RadarError as e:
            db.fail(f"the new Radar would not be valid: {e}")
    if parsed != new or _fixed(parsed) != _fixed(raw):
        db.fail("the new file does not read back as intended; nothing is written")
    shown = target.relative_to(db.ROOT) if target.is_relative_to(db.ROOT) else target
    return {"template": template, "slug": slug, "file": str(shown), "changes": changes,
            "front_matter": fm, "text": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "radar": {k: checked[k] for k in ("name", "description", "enabled", "schedule", "check", "args",
                                               "silence_days")},
            "_path": target}


def cmd_list(radars_dir: Path) -> dict:
    out = []
    for path in sorted(radars_dir.glob("*.md")) if radars_dir.is_dir() else []:
        entry = {"slug": path.stem, "valid": True, "error": None}
        try:
            raw, _ = split_file(path)
            core.load_radar(path)
            entry.update(name=raw.get("name"), description=raw.get("description"), check=raw.get("check"),
                         args=[str(a) for a in raw.get("args") or []],
                         checks=[f.get("type") for f in raw.get("find") or []], parameters=parameters(raw))
        except (RadarError, StopIteration) as e:
            entry.update(valid=False, error=str(e), parameters=[])
        out.append(entry)
    return {"command": "list", "radars_dir": str(radars_dir), "count": len(out), "templates": out,
            "fixed": "check (the tool), the subcommands and flags in args, and the type, path, over, key, report, "
                     "fingerprint_fields and message of every check"}


def main() -> None:
    p = db.base_parser(__doc__)
    common = argparse_common()
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="every Radar that can serve as a template, with its parameters")
    for name in ("preview", "create"):
        s = sub.add_parser(name, parents=[common])
        s.add_argument("--from", dest="template", required=True, help="the Radar to start from (file name without .md)")
        s.add_argument("--slug", required=True, help="file name of the new Radar, without .md")
        s.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="a parameter to change")
        if name == "create":
            s.add_argument("--confirm", action="store_true", help="write the file (without it: preview only)")
            s.add_argument("--expect-sha256", help="refuse unless the text is exactly this previewed one")
    p.add_argument("--radars-dir", help="folder with the Radar files (default: workflows/radars)")
    args = p.parse_args()
    radars_dir = Path(args.radars_dir) if args.radars_dir else RADARS_DIR
    if args.command == "list":
        db.emit(cmd_list(radars_dir))
        return
    out = make(radars_dir, args.template, args.slug, args.set)
    path = out.pop("_path")
    if args.command == "preview" or not args.confirm:
        db.emit({"command": args.command, **out, "written": False,
                 **({"note": "preview only: add --confirm to write the file"} if args.command == "create" else {})})
        return
    if args.expect_sha256 is not None:
        if not SHA_RE.match(args.expect_sha256):
            db.fail("--expect-sha256 must be 64 lower-case hex characters")
        if args.expect_sha256 != out["sha256"]:
            db.fail("the file would differ from the one that was previewed (the template changed, or the day "
                    "did); preview again")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        db.fail(f"a Radar called '{out['slug']}' already exists; nothing is overwritten")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(out["text"])
    try:
        core.load_radar(path)
    except RadarError as e:                       # cannot happen after the check above; never leave a broken file
        path.unlink(missing_ok=True)
        db.fail(f"the written file did not validate and was removed: {e}")
    db.emit({"command": "create", **out, "written": True})


def argparse_common() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="accepted and ignored: no ledger is read")
    common.add_argument("--radars-dir", default=argparse.SUPPRESS,
                        help="folder with the Radar files (default: workflows/radars)")
    return common


if __name__ == "__main__":
    main()
