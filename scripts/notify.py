#!/usr/bin/env python3
"""Email notifications for the BlazeMeter CSV rotation (one call per application: --app).

  --event result      after each test: CSV file, test status, file action, files left, report
  --event pool-empty  the rotation stopped: no unused CSV file left in BlazeMeter
  --event bad-file    the selected CSV file was unusable and was set aside

A "files running low" line is added to the result email when the unused files left are at or
below PTEST_POOL_LOW (default 2).

Settings (GitHub: Settings -> Secrets and variables -> Actions), e.g. for Gmail:
  variables  PTEST_SMTP_HOST=smtp.gmail.com  PTEST_SMTP_PORT=587
             PTEST_MAIL_FROM=<the Gmail address>  PTEST_MAIL_TO=<recipients, comma separated>
             PTEST_SMTP_SECURITY (optional: starttls | ssl | none)
  secrets    PTEST_SMTP_USERNAME=<the Gmail address>  PTEST_SMTP_PASSWORD=<Google app password>

Never fails the workflow: a missing setting or a mail error only gives a warning.
"""
import argparse
import os
import re
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

APPLICATION = ""   # set from --app


def env(name, default=""):
    return os.environ.get(name, default).strip()


def warn(message):
    print(f"::warning::Email not sent: {message}")
    path = env("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"- Email not sent: {message}\n")


def build(args):
    low = int(args.low or env("PTEST_POOL_LOW", "2") or 2)
    remaining = args.remaining
    footer = f"\nWorkflow run: {args.run_url}\n\nSent by the {APPLICATION} performance test workflow.\n"
    if args.event == "pool-empty":
        return (f"[{APPLICATION}] Rotation stopped: no unused CSV files left in BlazeMeter",
                f"No performance test was run for {APPLICATION}.\n\n"
                f"Every CSV file in the BlazeMeter pool folder has been consumed or set aside.\n\n"
                f"To continue: upload new CSV test data files to the BlazeMeter shared folder\n"
                f"for {APPLICATION} (or put a set-aside file back with the input release_file), then run again.\n"
                + footer)
    if args.event == "bad-file":
        return (f"[{APPLICATION}] CSV file {args.file} could not be used and was set aside",
                f"The selected CSV file {args.file} was not usable: {args.note}\n\n"
                f"No test was run. The file stays in BlazeMeter and is skipped from now on;\n"
                f"the next run takes the next file. Fix or replace it, then release it if needed.\n"
                + footer)
    status = args.status.upper()
    low_line = ""
    if remaining != "" and int(remaining) <= low:
        low_line = (f"\nWARNING: only {remaining} unused CSV file(s) left in BlazeMeter. "
                    f"Upload new test data files soon.\n")
    report = f"BlazeMeter report: {args.report_url}\n" if args.report_url else ""
    return (f"[{APPLICATION}] Test {status} with {args.file}" + (" - test data running low" if low_line else ""),
            f"Application: {APPLICATION}\nCSV test data file: {args.file} ({args.rows} rows)\n"
            f"Test status: {status}\nFile action: {args.action}\n"
            f"Unused CSV files left in BlazeMeter: {remaining}\n{report}{low_line}"
            + ("" if args.status == "success" else
               "\nThe file was kept in BlazeMeter for troubleshooting and is skipped by the next runs.\n")
            + footer)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--app", required=True)
    p.add_argument("--low", default="", help="files-left warning level (pool.json low_threshold)")
    p.add_argument("--mail-to", default="", help="recipients for this app (pool.json mail_to)")
    p.add_argument("--event", required=True, choices=["result", "pool-empty", "bad-file"])
    p.add_argument("--file", default="")
    p.add_argument("--rows", default="")
    p.add_argument("--status", default="")
    p.add_argument("--action", default="")
    p.add_argument("--remaining", default="")
    p.add_argument("--report-url", default="")
    p.add_argument("--run-url", default="")
    p.add_argument("--note", default="")
    args = p.parse_args()
    global APPLICATION
    APPLICATION = args.app

    subject, body = build(args)
    subject = re.sub(r"[\r\n]+", " ", subject)
    print(f"Email: {subject}")
    host, sender = env("SMTP_HOST"), env("MAIL_FROM")
    to = [a.strip() for a in re.split(r"[,;]", args.mail_to or env("MAIL_TO")) if a.strip()]
    if not host or not sender or not to:
        warn("set PTEST_SMTP_HOST, PTEST_MAIL_FROM and PTEST_MAIL_TO (repository variables)")
        return
    port = int(env("SMTP_PORT", "587") or 587)
    security = (env("SMTP_SECURITY") or ("ssl" if port == 465 else "starttls")).lower()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(to)
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1] or None)
    msg.set_content(body)
    try:
        ctx = ssl.create_default_context()
        server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) if security == "ssl" \
            else smtplib.SMTP(host, port, timeout=30)
        with server:
            server.ehlo()
            if security == "starttls":
                server.starttls(context=ctx)
                server.ehlo()
            if env("SMTP_USERNAME"):
                server.login(env("SMTP_USERNAME"), os.environ.get("SMTP_PASSWORD", ""))
            server.send_message(msg)
        print(f"Emailed {len(to)} recipient(s)")
    except (smtplib.SMTPException, OSError, ValueError) as err:
        warn(f"{host}:{port} ({security}): {type(err).__name__}: {err}")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        warn(f"unexpected error: {type(err).__name__}: {err}")
    sys.exit(0)
