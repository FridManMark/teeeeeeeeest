#!/usr/bin/env python3
"""PC Bridge operator client for the AI agent side.

One job at a time, no automatic POST retries. The bearer token is accepted
only from PC_BRIDGE_OPERATOR_TOKEN; nothing secret is written to disk.

Usage:
  python pcbridge.py status
  python pcbridge.py job '{"op":"status","ttl":60}'
  python pcbridge.py job '{"op":"run","cmd":"dir","ttl":120}'
  python pcbridge.py job '{"op":"list","path":".","ttl":60}'
  python pcbridge.py job '{"op":"read","path":"note.txt","ttl":60}'
  python pcbridge.py job '{"op":"write","path":"note.txt","content":"hi","ttl":60}'
"""
import argparse
import json
import os
import time
from pathlib import Path
from urllib import request as urlrequest, error as urlerror

BASE = os.environ.get("PC_BRIDGE_URL", "").rstrip("/")
TOKEN = os.environ.get("PC_BRIDGE_OPERATOR_TOKEN", "")
ROOT = Path(__file__).resolve().parent
ALLOWED_OPS = {"status", "run", "list", "read", "write"}


def sanitize(obj, key=""):
    low = key.lower()
    if any(x in low for x in ("token", "secret", "password", "authorization", "cookie", "pairing", "email", "account")):
        return "[redacted]" if obj else obj
    if isinstance(obj, dict):
        return {k: sanitize(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    return obj


def request(path, body=None):
    if not BASE or not TOKEN:
        raise RuntimeError("Set PC_BRIDGE_URL and PC_BRIDGE_OPERATOR_TOKEN")
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json", "Cache-Control": "no-cache"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urlrequest.Request(
        BASE + path,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
    )
    try:
        with urlrequest.urlopen(req, timeout=30) as response:
            return json.load(response)
    except urlerror.HTTPError as exc:
        text = exc.read(12000).decode("utf-8", errors="replace").replace(TOKEN, "[redacted]")
        try:
            detail = sanitize(json.loads(text))
        except ValueError:
            detail = text
        raise RuntimeError(json.dumps({"http_status": exc.code, "detail": detail}, ensure_ascii=False)) from None


def status():
    return request("/v1/operator/status")


def print_safe(obj):
    print(json.dumps(sanitize(obj), ensure_ascii=False, indent=2), flush=True)


def append_journal(record):
    record = {"time": time.time(), **sanitize(record)}
    with (ROOT / "job-journal.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_job(fields, wait_seconds=90):
    s = status()
    if s.get("online") is not True:
        raise RuntimeError("Device offline; no job sent")
    if s.get("active"):
        print_safe({"active_job": s["active"]})
        raise RuntimeError("Pending job exists; no new job sent")
    fields = dict(fields)
    fields.pop("session", None)
    op = fields.get("op")
    if op not in ALLOWED_OPS:
        raise RuntimeError("Unsupported op; allowed: %s" % sorted(ALLOWED_OPS))
    fields.setdefault("ttl", 120)
    append_journal({"phase": "before_post", "op": op, "name": fields.get("name") or fields.get("path")})
    try:
        receipt = request("/v1/operator/job", fields)
    except Exception:
        append_journal({"phase": "post_failed_or_unknown", "op": op, "warning": "Inspect status before any further POST; never auto-retry"})
        raise
    print_safe({"receipt": receipt})
    jid = receipt.get("id")
    if not jid:
        append_journal({"phase": "receipt_without_id", "op": op, "receipt": receipt})
        raise RuntimeError("No job ID in receipt; inspect status, do not repeat POST")
    append_journal({"phase": "submitted", "op": op, "job_id": jid})
    deadline = time.monotonic() + wait_seconds
    delay = 1.7
    while time.monotonic() < deadline:
        current = status()
        match = next((j for j in current.get("jobs", []) if j.get("id") == jid), None)
        if match and match.get("state") not in ("queued", "delivered"):
            append_journal({"phase": "resolved", "op": op, "job_id": jid, "state": match.get("state"),
                            "result_ok": (match.get("result") or {}).get("ok")})
            return match
        if current.get("online") is False:
            print_safe({"warning": "Device went offline; job still unresolved", "job_id": jid})
        time.sleep(delay)
        delay = min(3.5, delay + 0.3)
    append_journal({"phase": "wait_timeout", "op": op, "job_id": jid})
    raise RuntimeError("Timed out waiting for job %s; no automatic retry" % jid)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["status", "job"])
    p.add_argument("fields", nargs="?")
    p.add_argument("--out")
    p.add_argument("--wait", type=int, default=90)
    args = p.parse_args()
    result = status() if args.action == "status" else run_job(json.loads(args.fields), args.wait)
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sanitize(result), ensure_ascii=False, indent=2), encoding="utf-8")
    print_safe(result)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print_safe({"error": str(exc), "exception_type": type(exc).__name__})
        raise SystemExit(1)
