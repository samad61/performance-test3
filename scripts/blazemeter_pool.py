#!/usr/bin/env python3
"""BlazeMeter CSV file rotation for several applications in one repository.

Every command takes --app <name>. The app has its own folder in the repository:

  <app>/pool.json                 which BlazeMeter shared folder holds this app's CSV files
  <app>/test-config.yml           Taurus config (concurrency = minimum rows per CSV file)
  <app>/data/csv-state.json       files set aside (failed) or consumed but not deleted
  <app>/logs/csv-rotation-log.csv one line per run
  <app>/data/selected_users.csv   written by select, never committed

pool.json:
  {"workspace_id": 2285612, "folder_name": "PERFORMANCE_TEST2_CSV_POOL"}
  or {"folder_id": "5b96c41fad67294528f03df8"}
  optional: "pattern": "*.csv", "low_threshold": 2, "mail_to": "a@x.com, b@x.com"

The CSV test data files live in a BlazeMeter *shared folder* (the "pool"). Each test run:

  select   picks the next unused CSV file from the pool (natural name order: users_001.csv,
           users_002.csv, ...), downloads it and writes data/selected_users.csv for JMeter.
           Files set aside after a failed run are skipped. No unused file left -> the
           rotation stops (exit code 3) with a clear message and a log entry.
  finish   after the test: on SUCCESS the file is deleted from the BlazeMeter folder; on
           FAILURE or a cancelled run it is kept in BlazeMeter for troubleshooting and set
           aside, so the next run takes the next file. Writes one line to the execution log.

Other commands (all with --app <name>):
  list               show every file in the pool and its status
  upload FILE...     upload CSV files to the pool folder
  release FILE       put a set-aside file back into the rotation

Settings (environment, same for all apps in the repository):
  BZM_API_KEY_ID, BZM_API_KEY_SECRET   BlazeMeter API key
  BZM_WORKSPACE_ID                     used when pool.json has no workspace_id
  BZM_API_URL                          default https://a.blazemeter.com/api/v4
"""
import argparse
import base64
import csv
import fnmatch
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# set by use_app()
APPLICATION = ""
APP_DIR = STATE = LOG = SELECTED = CONFIG = None
POOL = {}
LOG_FIELDS = ["timestamp_utc", "application", "run_id", "build", "csv_file", "rows",
              "test_status", "file_action", "remaining_unused", "report_url", "run_url", "note"]
EXIT_POOL_EMPTY = 3
EXIT_BAD_FILE = 4


class PoolError(Exception):
    pass


def use_app(app):
    """Point every path and setting at one application's folder."""
    global APPLICATION, APP_DIR, STATE, LOG, SELECTED, CONFIG, POOL
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", app or ""):
        raise PoolError(f"Invalid app name '{app}'")
    APP_DIR = ROOT / app
    if not APP_DIR.is_dir():
        raise PoolError(f"No folder '{app}/' in the repository")
    APPLICATION = app
    STATE = APP_DIR / "data" / "csv-state.json"
    LOG = APP_DIR / "logs" / "csv-rotation-log.csv"
    SELECTED = APP_DIR / "data" / "selected_users.csv"
    CONFIG = APP_DIR / "test-config.yml"
    pool_file = APP_DIR / "pool.json"
    if not pool_file.is_file():
        raise PoolError(f"Missing {app}/pool.json (which BlazeMeter shared folder holds this app's CSV files)")
    try:
        POOL = json.loads(pool_file.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as err:
        raise PoolError(f"{app}/pool.json is not valid JSON: {err}")


# ---------------------------------------------------------------- helpers ----
def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gh_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            for key, value in values.items():
                fh.write(f"{key}={value}\n")


def summary(line):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def natural_key(name):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def load_state():
    state = {"application": APPLICATION, "set_aside": {}, "consumed_not_deleted": {}, "runs": 0}
    if STATE.is_file():
        state.update(json.loads(STATE.read_text(encoding="utf-8-sig")))
    for key in ("set_aside", "consumed_not_deleted"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def save_state(state):
    write_atomic(STATE, json.dumps(state, indent=2, sort_keys=True) + "\n")


def append_log(**row):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    new = not LOG.is_file() or LOG.stat().st_size == 0
    with open(LOG, "a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=LOG_FIELDS, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow({"timestamp_utc": now(), "application": APPLICATION, **row})


def threads_from_config():
    if CONFIG.is_file():
        match = re.search(r"^\s*(?:-\s*)?concurrency:\s*(\d+)", CONFIG.read_text(encoding="utf-8"), re.M)
        if match:
            return int(match.group(1))
    return 1


# ------------------------------------------------------------- BlazeMeter ----
class BlazeMeter:
    def __init__(self):
        key_id = os.environ.get("BZM_API_KEY_ID", "")
        secret = os.environ.get("BZM_API_KEY_SECRET", "")
        if not key_id or not secret:
            raise PoolError("BZM_API_KEY_ID and BZM_API_KEY_SECRET are not set")
        self.base = os.environ.get("BZM_API_URL", "https://a.blazemeter.com/api/v4").rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"{key_id}:{secret}".encode()).decode()

    def request(self, method, path, body=None, headers=None, raw=False):
        url = path if path.startswith("http") else f"{self.base}{path}"
        hdrs = {"Authorization": self.auth, "Accept": "application/json", **(headers or {})}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        last = None
        for attempt in range(1, 4):
            req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = resp.read()
                    return data if raw else (json.loads(data) if data else {})
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", "replace")[:300]
                last = f"HTTP {err.code} for {method} {path}: {detail}"
                if err.code < 500:
                    break
            except urllib.error.URLError as err:
                last = f"{method} {path}: {err.reason}"
            time.sleep(2 * attempt)
        raise PoolError(last)

    def folder_id(self):
        fid = str(POOL.get("folder_id") or "").strip()
        if fid:
            return fid
        ws = str(POOL.get("workspace_id") or os.environ.get("BZM_WORKSPACE_ID", "")).strip()
        name = str(POOL.get("folder_name") or "").strip()
        if not ws or not name:
            raise PoolError(f"{APPLICATION}/pool.json needs folder_id, or folder_name and workspace_id "
                            f"(or the BZM_WORKSPACE_ID variable)")
        skip = 0
        while True:
            res = self.request("GET", f"/folders?workspaceId={urllib.parse.quote(ws)}&limit=100&skip={skip}")
            folders = res.get("result") or []
            for folder in folders:
                if folder.get("name") == name:
                    return folder["id"]
            skip += len(folders)
            if not folders or skip >= int(res.get("total") or 0):
                raise PoolError(f"No shared folder named '{name}' in workspace {ws}")

    def list_files(self, fid):
        res = self.request("GET", f"/folders/{fid}/files")
        result = res.get("result")
        files = result.get("files", []) if isinstance(result, dict) else (result or [])
        return [f for f in files if isinstance(f, dict) and f.get("name")]

    def download(self, link):
        # signed storage link (valid ~20 minutes): no BlazeMeter auth header
        req = urllib.request.Request(link, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except (urllib.error.HTTPError, urllib.error.URLError) as err:
            raise PoolError(f"Download failed: {err}")

    def delete_file(self, fid, name):
        res = self.request("POST", f"/folders/{fid}/delete-file", body={"fileName": name})
        return bool(res.get("result"))

    def upload(self, fid, path):
        if os.environ.get("BZM_PRIVATE_CLOUD", "").lower() in ("1", "true", "yes"):
            # private cloud: one multipart POST
            boundary = uuid.uuid4().hex
            data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                    f"Content-Type: text/csv\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            self.request("POST", f"/folders/{fid}/files", body=data,
                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            return
        # BlazeMeter cloud: 1) get a signed URL  2) PUT the file there (no BlazeMeter auth header)
        res = self.request("GET", f"/folders/{fid}/s3/sign?fileName={urllib.parse.quote(path.name)}")
        signed = res.get("result")
        if isinstance(signed, dict):
            signed = signed.get("url") or signed.get("signedUrl")
        if not signed:
            raise PoolError(f"BlazeMeter returned no upload URL for {path.name}")
        req = urllib.request.Request(signed, data=path.read_bytes(), method="PUT",
                                     headers={"Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=120):
                pass
        except (urllib.error.HTTPError, urllib.error.URLError) as err:
            raise PoolError(f"Upload of {path.name} failed: {err}")


# ------------------------------------------------------------------ logic ----
def pool_view(bzm, state):
    fid = bzm.folder_id()
    pattern = POOL.get("pattern") or "*.csv"
    files = sorted((f for f in bzm.list_files(fid) if fnmatch.fnmatch(f["name"], pattern)),
                   key=lambda f: natural_key(f["name"]))
    blocked = set(state["set_aside"]) | set(state["consumed_not_deleted"])
    available = [f for f in files if f["name"] not in blocked]
    return fid, files, available


def normalise(raw, name, min_rows):
    """Downloaded CSV -> text for JMeter: UTF-8 without BOM, comma separated, header kept."""
    text = raw.decode("utf-8-sig")
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    delimiter = ";" if ";" in first else ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter, skipinitialspace=True)
            if any(c.strip() for c in r)]
    if len(rows) < 2:
        raise PoolError(f"{name} needs a header line and at least one data line")
    header = [c.strip() for c in rows[0]]
    if not any(h.upper() == "USERNAME" for h in header):
        print(f"::warning::{name}: no USERNAME column in the header {header}; the .jmx must use these names")
    data = [[c.strip() for c in r] for r in rows[1:]]
    if len(data) < min_rows:
        raise PoolError(f"{name} has {len(data)} data lines, need at least {min_rows} (threads in the config)")
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(data)
    return buf.getvalue(), len(data)


def prune(state, files):
    """Forget set-aside / not-deleted entries whose file is no longer in BlazeMeter
    (deleted by hand), so a new upload with the same name is used again."""
    present = {f["name"] for f in files}
    gone = [n for key in ("set_aside", "consumed_not_deleted") for n in list(state[key]) if n not in present]
    for key in ("set_aside", "consumed_not_deleted"):
        for name in [n for n in state[key] if n not in present]:
            del state[key][name]
    if gone:
        print(f"No longer in BlazeMeter, removed from the state: {', '.join(gone)}")
        save_state(state)


def cmd_select(args):
    state = load_state()
    bzm = BlazeMeter()
    fid, files, available = pool_view(bzm, state)
    before = len(state["set_aside"]) + len(state["consumed_not_deleted"])
    prune(state, files)
    if len(state["set_aside"]) + len(state["consumed_not_deleted"]) != before:
        fid, files, available = pool_view(bzm, state)
    print(f"Pool: {len(files)} file(s), {len(available)} unused, "
          f"{len(state['set_aside'])} set aside, {len(state['consumed_not_deleted'])} consumed-not-deleted")
    if not available:
        msg = (f"Rotation stopped: no unused CSV file left in the BlazeMeter pool folder "
               f"({len(files)} file(s) there, all set aside or consumed). Upload new CSV files to continue.")
        print(f"::error::{msg}")
        append_log(run_id=args.run_id, build=args.build, test_status="not run",
                   file_action="none", remaining_unused=0, run_url=args.run_url, note=msg)
        summary(f"### {APPLICATION}: rotation stopped\n- {msg}")
        gh_output(pool_empty="true", remaining=0, total=len(files))
        return EXIT_POOL_EMPTY

    chosen = available[0]
    name = chosen["name"]
    link = chosen.get("link")
    if not link:   # refresh the folder listing for a fresh signed link
        link = next((f.get("link") for f in bzm.list_files(fid) if f["name"] == name), None)
    if not link:
        raise PoolError(f"BlazeMeter returned no download link for {name}")
    try:
        text, rows = normalise(bzm.download(link), name, max(args.min_rows or threads_from_config(), 1))
    except PoolError as err:
        # unusable file: keep it in BlazeMeter, set it aside, stop this run
        state["set_aside"][name] = {"at": now(), "run_id": args.run_id, "reason": f"invalid: {err}"}
        save_state(state)
        append_log(run_id=args.run_id, build=args.build, csv_file=name, test_status="not run",
                   file_action="retained (invalid file, set aside)", remaining_unused=len(available) - 1,
                   run_url=args.run_url, note=str(err))
        print(f"::error::{err}. The file stays in BlazeMeter and is set aside; the next run takes the next file.")
        gh_output(pool_empty="false", bad_file="true", file=name)
        return EXIT_BAD_FILE

    if not args.dry_run:
        write_atomic(SELECTED, text)
    remaining = len(available) - 1
    report = f"{APPLICATION}_{Path(name).stem}"
    print(f"Selected {name} ({rows} rows) -> {SELECTED.relative_to(ROOT)} | unused after this run: {remaining}")
    gh_output(pool_empty="false", bad_file="false", file=name, rows=rows, remaining=remaining,
              total=len(files), report_name=report, folder_id=fid)
    if POOL.get("low_threshold") is not None:
        gh_output(low_threshold=POOL["low_threshold"])
    return 0


def cmd_finish(args):
    state = load_state()
    name = args.file
    result = args.result
    action, note = "", ""
    state["runs"] = int(state.get("runs", 0)) + 1
    if result == "success":
        try:
            bzm = BlazeMeter()
            deleted = bzm.delete_file(bzm.folder_id(), name)
        except PoolError as err:
            deleted, note = False, str(err)
        if deleted:
            action = "deleted from BlazeMeter"
            state["consumed_not_deleted"].pop(name, None)
        else:
            action = "delete FAILED (kept, will not be reused)"
            state["consumed_not_deleted"][name] = {"at": now(), "run_id": args.run_id, "error": note}
            print(f"::warning::Could not delete {name} from BlazeMeter: {note or 'API returned false'}. "
                  f"It will not be selected again; delete it by hand.")
    else:
        action = "retained in BlazeMeter (set aside)"
        state["set_aside"][name] = {"at": now(), "run_id": args.run_id, "result": result,
                                    "report": args.report_url}
        print(f"Test {result}: {name} stays in BlazeMeter for troubleshooting and is set aside. "
              f"Put it back with: blazemeter_pool.py release {name} --app {APPLICATION}")
    save_state(state)

    remaining = ""
    try:
        bzm = BlazeMeter()
        _, _, available = pool_view(bzm, state)
        remaining = len(available)
    except PoolError as err:
        print(f"::warning::Could not count the remaining files: {err}")
    append_log(run_id=args.run_id, build=args.build, csv_file=name, rows=args.rows, test_status=result,
               file_action=action, remaining_unused=remaining, report_url=args.report_url,
               run_url=args.run_url, note=note)
    summary(f"### {APPLICATION}: {name}\n- Test: **{result}**\n- File: **{action}**\n"
            f"- Unused CSV files left in BlazeMeter: **{remaining}**")
    gh_output(file_action=action, remaining=remaining,
              deleted="true" if action.startswith("deleted") else "false")
    print(f"{name}: test {result}, {action}; unused files left: {remaining}")
    return 0


def cmd_list(args):
    state = load_state()
    _, files, available = pool_view(BlazeMeter(), state)
    nxt = available[0]["name"] if available else None
    for f in files:
        status = ("set aside" if f["name"] in state["set_aside"] else
                  "consumed, not deleted" if f["name"] in state["consumed_not_deleted"] else "unused")
        print(f"{'-> ' if f['name'] == nxt else '   '}{f['name']:<40} {status}")
    print(f"{len(available)} unused of {len(files)}" + (f"; next: {nxt}" if nxt else "; rotation would stop"))
    return 0


def cmd_upload(args):
    bzm = BlazeMeter()
    fid = bzm.folder_id()
    for p in args.files:
        path = Path(p)
        if not path.is_file():
            raise PoolError(f"No file {path}")
        bzm.upload(fid, path)
        print(f"Uploaded {path.name}")
    return 0


def cmd_release(args):
    state = load_state()
    found = state["set_aside"].pop(args.file, None) or state["consumed_not_deleted"].pop(args.file, None)
    if not found:
        print(f"::warning::{args.file} is not set aside; nothing to release")
        return 0
    save_state(state)
    append_log(csv_file=args.file, test_status="-", file_action="released back into the rotation",
               run_id=args.run_id, run_url=args.run_url)
    print(f"{args.file} is back in the rotation")
    gh_output(released=args.file)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--app", required=True, help="application folder name, e.g. performance-test2")
    common.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    common.add_argument("--run-url", default="")
    common.add_argument("--build", default="")
    s = sub.add_parser("select", parents=[common])
    s.add_argument("--min-rows", type=int, default=0, help="default: concurrency in config/test-config.yml")
    s.add_argument("--dry-run", action="store_true")
    f = sub.add_parser("finish", parents=[common])
    f.add_argument("--file", required=True)
    f.add_argument("--result", required=True, choices=["success", "failure", "cancelled"])
    f.add_argument("--rows", default="")
    f.add_argument("--report-url", default="")
    sub.add_parser("list", parents=[common])
    u = sub.add_parser("upload", parents=[common])
    u.add_argument("files", nargs="+")
    r = sub.add_parser("release", parents=[common])
    r.add_argument("file")
    args = p.parse_args()
    handlers = {"select": cmd_select, "finish": cmd_finish, "list": cmd_list,
                "upload": cmd_upload, "release": cmd_release}
    try:
        use_app(args.app)
        return handlers[args.cmd](args)
    except PoolError as err:
        print(f"::error::{err}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
