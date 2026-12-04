#!/usr/bin/env python3
"""PC Bridge relay server.

Queues operator jobs and hands them to the PC client; returns results back.
Zero dependencies (Python 3.8+ stdlib). Designed for Render or any small host.

Required environment:
  OPERATOR_TOKEN  bearer token used by the operator (AI agent) side
  DEVICE_TOKEN    bearer token used by the PC client
Optional:
  PORT  listen port (Render sets this; default 8899)
  HOST  bind address (default 0.0.0.0)
"""
import hmac
import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OPERATOR_TOKEN = os.environ.get("OPERATOR_TOKEN", "").encode()
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "").encode()
PORT = int(os.environ.get("PORT", "8899"))
HOST = os.environ.get("HOST", "0.0.0.0")

if not OPERATOR_TOKEN or not DEVICE_TOKEN:
    raise SystemExit("Set OPERATOR_TOKEN and DEVICE_TOKEN environment variables")

ALLOWED_OPS = {"status", "run", "list", "read", "write"}
ONLINE_WINDOW = 60.0
POLL_WAIT = 25.0
MAX_BODY = 1_000_000
MAX_JOBS = 200

lock = threading.Lock()
jobs = {}
order = []
seq = 0
device_seen = 0.0
waiters = []


def now():
    return time.time()


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def clip(value, limit=4000):
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "\n...[clipped, %d chars total]" % len(value)
    if isinstance(value, dict):
        return {k: clip(v, limit) for k, v in value.items()}
    return value


def sweep_locked():
    t = now()
    for jid in order:
        j = jobs[jid]
        if j["state"] in ("queued", "delivered") and t > j["expires_at"]:
            j["state"] = "expired"
            j["updated_at"] = t


def active_locked():
    for jid in order:
        if jobs[jid]["state"] in ("queued", "delivered"):
            return jobs[jid]
    return None


def prune_locked():
    while len(order) > MAX_JOBS:
        for i, jid in enumerate(order):
            if jobs[jid]["state"] not in ("queued", "delivered"):
                order.pop(i)
                jobs.pop(jid)
                break
        else:
            break


def summary_locked(j):
    return {
        "id": j["id"],
        "op": j["fields"].get("op"),
        "state": j["state"],
        "created_at": iso(j["created_at"]),
        "updated_at": iso(j["updated_at"]),
        "result": clip(j.get("result")),
    }


def enqueue(fields):
    global seq
    with lock:
        sweep_locked()
        if active_locked():
            return None, 409
        seq += 1
        ttl = fields.get("ttl", 120)
        try:
            ttl = int(ttl)
        except (TypeError, ValueError):
            ttl = 120
        ttl = max(10, min(600, ttl))
        jid = "job-%06d" % seq
        job = {
            "id": jid,
            "state": "queued",
            "created_at": now(),
            "updated_at": now(),
            "expires_at": now() + ttl,
            "fields": fields,
        }
        jobs[jid] = job
        order.append(jid)
        prune_locked()
        for q in list(waiters):
            try:
                q.put_nowait(job)
            except queue.Full:
                continue
            waiters.remove(q)
            job["state"] = "delivered"
            job["updated_at"] = now()
            break
        return job, 200


def poll_device():
    global device_seen
    q = queue.Queue(maxsize=1)
    with lock:
        device_seen = now()
        sweep_locked()
        for jid in order:
            j = jobs[jid]
            if j["state"] == "queued":
                j["state"] = "delivered"
                j["updated_at"] = now()
                return j
        waiters.append(q)
    try:
        return q.get(timeout=POLL_WAIT)
    except queue.Empty:
        return None
    finally:
        with lock:
            if q in waiters:
                waiters.remove(q)


def complete(jid, payload):
    with lock:
        j = jobs.get(jid)
        if not j:
            return None
        j["state"] = "answered"
        j["updated_at"] = now()
        j["result"] = {
            "ok": bool(payload.get("ok")),
            "data": clip(payload.get("data")),
            "error": payload.get("error"),
        }
        return j


def operator_status():
    with lock:
        sweep_locked()
        active = active_locked()
        recent = [summary_locked(jobs[jid]) for jid in reversed(order[-20:])]
        return {
            "online": bool(device_seen) and now() - device_seen < ONLINE_WINDOW,
            "device_last_seen": iso(device_seen),
            "server_time": iso(now()),
            "active": summary_locked(active) if active else None,
            "jobs": recent,
        }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PCBridge/1.0"

    def log_message(self, fmt, *args):
        print("[%s] %s %s" % (time.strftime("%H:%M:%S"), self.address_string(), fmt % args), flush=True)

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _bearer(self):
        h = self.headers.get("Authorization", "")
        return h[7:] if h.startswith("Bearer ") else ""

    def _auth(self, role):
        token = self._bearer().encode()
        want = OPERATOR_TOKEN if role == "operator" else DEVICE_TOKEN
        if not token or not hmac.compare_digest(token, want):
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            return None
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def do_GET(self):
        if self.path == "/healthz":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/v1/operator/status":
            if not self._auth("operator"):
                return
            self._json(200, operator_status())
            return
        if self.path.startswith("/v1/device/poll"):
            if not self._auth("device"):
                return
            job = poll_device()
            self._json(200, {"job": job["fields"] | {"id": job["id"]} if job else None})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/v1/operator/job":
            if not self._auth("operator"):
                return
            fields = self._body()
            if not fields or fields.get("op") not in ALLOWED_OPS:
                self._json(400, {"error": "invalid request", "allowed_ops": sorted(ALLOWED_OPS)})
                return
            job, code = enqueue(fields)
            if job is None:
                with lock:
                    act = active_locked()
                self._json(409, {"error": "busy", "active": summary_locked(act) if act else None})
                return
            self._json(200, {"id": job["id"], "state": job["state"]})
            return
        if self.path == "/v1/device/result":
            if not self._auth("device"):
                return
            payload = self._body()
            if not payload or not payload.get("id"):
                self._json(400, {"error": "invalid request"})
                return
            j = complete(str(payload["id"]), payload)
            if not j:
                self._json(404, {"error": "unknown job"})
                return
            self._json(200, {"ok": True, "state": j["state"]})
            return
        self._json(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    srv = Server((HOST, PORT), Handler)
    print("PC Bridge relay on %s:%d (ops: %s)" % (HOST, PORT, ",".join(sorted(ALLOWED_OPS))), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
