#!/usr/bin/env python3
"""PC Bridge client: runs on your PC, executes jobs received from the relay.

Environment:
  PC_BRIDGE_URL    relay base URL (required), e.g. https://xxx.onrender.com
  PC_DEVICE_TOKEN  device bearer token (required)
  PC_POLICY        path to policy file (default: policy.json next to this script)
  PC_MODE          override policy mode: "auto" or "confirm"
  PC_WORKDIR       override policy workdir

Jobs are executed one at a time. Results are posted back with the real job id.
No automatic retries of posted results; failures are logged to job-journal.jsonl.
"""
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import request as urlrequest, error as urlerror

BASE = os.environ.get("PC_BRIDGE_URL", "").rstrip("/")
TOKEN = os.environ.get("PC_DEVICE_TOKEN", "")
SCRIPT_DIR = Path(__file__).resolve().parent
POLICY_PATH = Path(os.environ.get("PC_POLICY", SCRIPT_DIR / "policy.json"))
JOURNAL = SCRIPT_DIR / "job-journal.jsonl"
MAX_OUTPUT = 100_000
READ_CAP = 200_000
ALLOWED_OPS = {"status", "run", "list", "read", "write"}

if not BASE or not TOKEN:
    raise SystemExit("Set PC_BRIDGE_URL and PC_DEVICE_TOKEN")

with open(POLICY_PATH, encoding="utf-8") as f:
    POLICY = json.load(f)
if os.environ.get("PC_MODE"):
    POLICY["mode"] = os.environ["PC_MODE"]
if os.environ.get("PC_WORKDIR"):
    POLICY["workdir"] = os.environ["PC_WORKDIR"]
POLICY["workdir"] = str(Path(POLICY["workdir"]).expanduser().resolve())
Path(POLICY["workdir"]).mkdir(parents=True, exist_ok=True)

DENY = [re.compile(p, re.IGNORECASE) for p in POLICY.get("deny_patterns", [])]
IS_WINDOWS = os.name == "nt"


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def journal(record):
    rec = {"time": datetime.now(tz=timezone.utc).isoformat(), **record}
    with JOURNAL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def clip(text, limit=None):
    limit = limit or POLICY.get("max_output_chars", MAX_OUTPUT)
    if isinstance(text, str) and len(text) > limit:
        return text[:limit] + "\n...[clipped, %d chars total]" % len(text)
    return text


def api(path, body=None, timeout=40):
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(BASE + path, data=data, headers=headers)
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def resolve_path(p):
    root = Path(POLICY["workdir"])
    target = Path(p).expanduser()
    target = (root / target).resolve() if not target.is_absolute() else target.resolve()
    if not POLICY.get("allow_outside_workdir"):
        if target != root and root not in target.parents:
            raise PermissionError("path outside workdir: %s" % target)
    return target


def confirm(summary):
    if POLICY.get("mode") == "auto":
        return True
    answer = {"v": None}

    def ask():
        try:
            answer["v"] = input("%s\nProceed? [y/N] " % summary).strip().lower()
        except EOFError:
            answer["v"] = ""

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    t.join(POLICY.get("confirm_timeout", 120))
    return answer["v"] in ("y", "yes", "д", "да")


def check_deny(cmd):
    for rx in DENY:
        if rx.search(cmd):
            raise PermissionError("command matches deny pattern: %s" % rx.pattern)


def op_status(params):
    return {
        "hostname": platform.node(),
        "user": os.environ.get("USERNAME") or os.environ.get("USER"),
        "os": platform.platform(),
        "python": sys.version.split()[0],
        "workdir": POLICY["workdir"],
        "mode": POLICY.get("mode"),
        "time": datetime.now(tz=timezone.utc).isoformat(),
        "agent": "pc_agent/1.0",
    }


def op_run(params):
    cmd = params.get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValueError("run requires a non-empty 'cmd' string")
    check_deny(cmd)
    if not POLICY.get("allow", {}).get("run", True):
        raise PermissionError("run is disabled in policy")
    if not confirm("RUN in %s:\n  %s" % (POLICY["workdir"], cmd[:1000])):
        raise PermissionError("user did not confirm the command")
    exe = ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd] if IS_WINDOWS else ["bash", "-lc", cmd]
    try:
        proc = subprocess.run(
            exe, cwd=POLICY["workdir"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=POLICY.get("run_timeout", 120),
        )
        return {"exit_code": proc.returncode, "stdout": clip(proc.stdout), "stderr": clip(proc.stderr)}
    except subprocess.TimeoutExpired:
        raise TimeoutError("command exceeded run_timeout (%ss)" % POLICY.get("run_timeout", 120))


def op_list(params):
    target = resolve_path(params.get("path", "."))
    if not target.is_dir():
        raise ValueError("not a directory: %s" % target)
    entries = []
    for e in sorted(target.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))[:300]:
        try:
            st = e.stat()
        except OSError:
            continue
        entries.append({
            "name": e.name,
            "type": "dir" if e.is_dir() else "file",
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        })
    return {"path": str(target), "entries": entries}


def op_read(params):
    target = resolve_path(params.get("path", ""))
    if not target.is_file():
        raise ValueError("not a file: %s" % target)
    raw = target.read_bytes()[:READ_CAP]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("binary file, refusing to read: %s" % target)
    return {"path": str(target), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "content": text}


def op_write(params):
    target = resolve_path(params.get("path", ""))
    content = params.get("content")
    if not isinstance(content, str):
        raise ValueError("write requires string 'content'")
    if not POLICY.get("allow", {}).get("write", True):
        raise PermissionError("write is disabled in policy")
    if not confirm("WRITE %d chars to %s" % (len(content), target)):
        raise PermissionError("user did not confirm the write")
    backup = None
    if target.exists():
        bdir = Path(POLICY["workdir"]) / ".pcbridge-backups"
        bdir.mkdir(parents=True, exist_ok=True)
        backup = bdir / ("%s-%s" % (datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S"), target.name))
        backup.write_bytes(target.read_bytes())
    target.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    target.write_bytes(data)
    return {"path": str(target), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "backup": str(backup) if backup else None}


OPS = {"status": op_status, "run": op_run, "list": op_list, "read": op_read, "write": op_write}


def handle(job):
    jid = job.get("id")
    op = job.get("op")
    journal({"phase": "received", "id": jid, "op": op})
    if op not in OPS or op not in ALLOWED_OPS:
        result = {"ok": False, "error": "unsupported op: %r" % op}
    else:
        try:
            result = {"ok": True, "data": OPS[op](job)}
        except Exception as exc:
            result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    journal({"phase": "answered", "id": jid, "op": op, "ok": result["ok"],
             "error": clip(result.get("error"), 500) if result.get("error") else None})
    return {"id": jid, **result}


def main():
    log("PC Bridge agent starting")
    log("  relay:    %s" % BASE)
    log("  workdir:  %s" % POLICY["workdir"])
    log("  mode:     %s" % POLICY.get("mode"))
    backoff = 2
    while True:
        try:
            resp = api("/v1/device/poll?wait=25", timeout=45)
            backoff = 2
        except (urlerror.URLError, OSError, ValueError) as exc:
            log("poll error: %s; retry in %ss" % (exc, backoff))
            time.sleep(backoff)
            backoff = min(30, backoff * 2)
            continue
        job = resp.get("job")
        if not job:
            continue
        log("job %s op=%s" % (job.get("id"), job.get("op")))
        result = handle(job)
        try:
            api("/v1/device/result", result, timeout=30)
        except Exception as exc:
            log("result post failed for %s: %s (manual reconciliation needed)" % (job.get("id"), exc))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped by user")
