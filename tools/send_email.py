#!/usr/bin/env python3
"""Send one email (subject, plain-text body, optional attachments) over SMTP with STARTTLS.

Usage: python tools/send_email.py --subject "Monthly close" --body-file report.txt [--attach FILE ...] [--dry-run]
       echo "text" | python tools/send_email.py --subject "Alert" [--dry-run]
Output: JSON saying what was sent (or would be sent with --dry-run). The SMTP password is never printed.

The recipient is ALERT_EMAIL_TO in .env and nothing else: there is no recipient argument. Other settings
from .env: SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM (default SMTP_USER).
The message is refused when the subject, body, an attachment name or a text attachment contains something
that looks like a full IBAN or a 12+ digit account number, unless --allow-account-numbers is given.
The connection must upgrade to TLS (STARTTLS) before login; a server that cannot do that is refused.
"""
from __future__ import annotations

import argparse
import mimetypes
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.lib import db, output_delivery as delivery  # noqa: E402

REQUIRED = ["ALERT_EMAIL_TO", "SMTP_HOST"]
MAX_ATTACH_BYTES = 20 * 1024 * 1024
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".log", ".html", ".tsv"}
TIMEOUT = 30


def check_attachments(paths: list[str]) -> list[Path]:
    files, total = [], 0
    for raw in paths:
        f = Path(raw).expanduser()
        if not f.is_file():
            db.fail(f"attachment not found: {f.name}")
        why = delivery.refuse_private(f)
        if why:
            db.fail(f"attachment refused: {why}", sent=False)
        total += f.stat().st_size
        files.append(f)
    if total > MAX_ATTACH_BYTES:
        db.fail(f"attachments total {total} bytes; the limit is {MAX_ATTACH_BYTES}")
    return files


def scan(subject: str, body: str, files: list[Path]) -> list[dict]:
    """Account-number findings with where they were seen. Binary attachments cannot be scanned."""
    found = [{**h, "where": "subject"} for h in delivery.find_account_numbers(subject)]
    found += [{**h, "where": "body"} for h in delivery.find_account_numbers(body)]
    for f in files:
        found += [{**h, "where": f"attachment name {f.name}"} for h in delivery.find_account_numbers(f.stem)]
        try:                                   # every attachment that reads as text is scanned, whatever its name
            text = f.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            text = None if f.suffix.lower() not in TEXT_SUFFIXES else f.read_text(encoding="utf-8", errors="replace")
        if text is not None:
            found += [{**h, "where": f"attachment {f.name}"} for h in delivery.find_account_numbers(text)]
    return found


def build_message(settings: dict, subject: str, body: str, files: list[Path]) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.get("SMTP_FROM") or settings.get("SMTP_USER") or settings["ALERT_EMAIL_TO"]
    msg["To"] = settings["ALERT_EMAIL_TO"]
    msg["Subject"] = " ".join(subject.split())          # no line breaks in a header
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="plutus.local")
    msg.set_content(body)
    for f in files:
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        main, sub = ctype.split("/", 1)
        msg.add_attachment(f.read_bytes(), maintype=main, subtype=sub, filename=f.name)
    return msg


def deliver(settings: dict, msg: EmailMessage, smtp_factory=smtplib.SMTP) -> None:
    """Connect, upgrade to TLS, log in when credentials are set, send. Raises on any failure."""
    port = int(settings.get("SMTP_PORT") or 587)
    with smtp_factory(settings["SMTP_HOST"], port, timeout=TIMEOUT) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())   # raises if the server has no STARTTLS
        smtp.ehlo()
        if settings.get("SMTP_USER"):
            smtp.login(settings["SMTP_USER"], settings.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg, to_addrs=[settings["ALERT_EMAIL_TO"]])


def main(argv: list[str] | None = None, env_path: Path | None = None, smtp_factory=smtplib.SMTP) -> None:
    p = db.base_parser(__doc__)
    p.formatter_class = argparse.RawDescriptionHelpFormatter   # keep the usage lines as written
    p.add_argument("--subject", required=True)
    p.add_argument("--body-file", help="text file with the message body (default: stdin)")
    p.add_argument("--attach", action="append", default=[], metavar="FILE", help="file to attach; repeatable")
    p.add_argument("--dry-run", action="store_true", help="print what would be sent; send nothing")
    p.add_argument("--allow-account-numbers", action="store_true",
                   help="send even if the text contains a full IBAN or long account number")
    args = p.parse_args(argv)

    try:
        body = delivery.read_body(args.body_file)
    except OSError as e:
        db.fail(f"cannot read body: {e}")
    if not body.strip():
        db.fail("the message body is empty")
    if not args.subject.strip():
        db.fail("the subject is empty")
    files = check_attachments(args.attach)

    found = scan(args.subject, body, files)
    if found and not args.allow_account_numbers:
        db.fail("refused: the message contains something that looks like a full IBAN or account number. "
                "Mask it (last 4 characters) or pass --allow-account-numbers.", found=found, sent=False)

    settings = delivery.load_settings(env_path)
    lacking = delivery.missing(settings, REQUIRED)
    if lacking:
        db.fail(f"missing in .env: {', '.join(lacking)}", sent=False)
    try:
        port = int(settings.get("SMTP_PORT") or 587)
    except ValueError:
        db.fail("SMTP_PORT in .env is not a number", sent=False)
    if "\n" in settings["ALERT_EMAIL_TO"] or "," in settings["ALERT_EMAIL_TO"]:
        db.fail("ALERT_EMAIL_TO must be exactly one address", sent=False)

    msg = build_message(settings, args.subject, body, files)
    out = {
        "tool": "send_email.py", "dry_run": args.dry_run, "sent": False,
        "to": msg["To"], "from": msg["From"], "subject": msg["Subject"],
        "smtp": {"host": settings["SMTP_HOST"], "port": port, "starttls": True,
                 "user": settings.get("SMTP_USER"), "password_set": bool(settings.get("SMTP_PASSWORD"))},
        "body_chars": len(body),
        "attachments": [{"name": f.name, "bytes": f.stat().st_size} for f in files],
        "account_numbers_allowed": found,
    }
    if args.dry_run:
        out["body"] = body
        db.emit(out)
        return
    try:
        deliver(settings, msg, smtp_factory)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as e:
        text = delivery.redact(f"{type(e).__name__}: {e}", [settings.get("SMTP_PASSWORD")])
        db.fail(f"email not sent: {text}", sent=False)
    out["sent"] = True
    db.emit(out)


if __name__ == "__main__":
    main()
