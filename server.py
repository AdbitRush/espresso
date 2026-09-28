#!/usr/bin/env python
"""Espresso app server: static files + a tiny JSON sync API.

- Serves the app from this directory.
- GET  /api/state/<code>  -> the saved JSON blob for that sync code (or {}).
- POST /api/state/<code>  -> save the JSON blob for that code.
CORS is open so the GitHub Pages copy can sync to this server too.
Data is stored OUTSIDE the served folder, so it is never exposed as a static
file and never committed.

HARDENING (fix queue F3, 2026-09-28). This endpoint is public, so it must be
useless to a stranger:
- A NEW sync code must be 24+ random characters (CODE_MIN_NEW). Nobody can guess
  one, and nobody can create arbitrary short codes to park data on the server.
  Existing shorter codes keep working (grandfathered) but are throttled like the rest.
- A new record must carry a PIN of 4+ characters (no unprotected records).
- PINs are compared in constant time.
- Every failure - wrong PIN, malformed code, refused creation, a lookup for a code
  that does not exist - counts against the client's IP. FAIL_LIMIT failures inside
  FAIL_WINDOW seconds bans that IP for BAN_SECONDS: HTTP 429 with Retry-After.
  Successes do not reset the count (an attacker holding one valid code must not be
  able to interleave guesses with it).
- At most MAX_RECORDS records; request bodies are size-capped.
The client IP is the first X-Forwarded-For entry, which Caddy sets itself (it discards
what a client sends); a direct connection falls back to the socket address.

Run:  python server.py [port]        (port also from $PORT, default 8899)
"""
import hmac
import json
import os
import re
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("ESPRESSO_DATA_DIR") or (ROOT.parent / "espresso_data"))
DATA.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("PORT") or (sys.argv[1] if len(sys.argv) > 1 else 8899))
CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
CODE_NEW_RE = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
CODE_MIN_NEW = 24
PIN_MIN = 4
MAX_BODY = 512 * 1024  # 512 KB per blob is plenty
MAX_RECORDS = int(os.environ.get("ESPRESSO_MAX_RECORDS") or 200)
FAIL_LIMIT = int(os.environ.get("ESPRESSO_FAIL_LIMIT") or 10)          # failures ...
FAIL_WINDOW = int(os.environ.get("ESPRESSO_FAIL_WINDOW") or 15 * 60)   # ... inside this many seconds
BAN_SECONDS = int(os.environ.get("ESPRESSO_BAN_SECONDS") or 15 * 60)   # ... ban for this long

_lock = threading.Lock()
_fails = {}      # ip -> [timestamps of recent failures]
_banned = {}     # ip -> unix time the ban ends


def _now():
    return time.time()


def banned_for(ip):
    """Seconds left on this IP's ban, or 0."""
    with _lock:
        until = _banned.get(ip, 0)
        if until > _now():
            return int(until - _now()) + 1
        _banned.pop(ip, None)
        return 0


def record_failure(ip):
    """Count one failure; returns True if this pushed the IP into a ban."""
    with _lock:
        t = _now()
        recent = [x for x in _fails.get(ip, []) if t - x < FAIL_WINDOW]
        recent.append(t)
        _fails[ip] = recent
        if len(recent) >= FAIL_LIMIT:
            _banned[ip] = t + BAN_SECONDS
            _fails.pop(ip, None)
            print(f"espresso: banned {ip} for {BAN_SECONDS}s after {FAIL_LIMIT} failures", flush=True)
            return True
        if len(_fails) > 5000:  # bound memory under a distributed spray
            for k in list(_fails)[:1000]:
                _fails.pop(k, None)
        return False


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    # --- helpers ---
    def _ip(self):
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return xff or self.client_address[0]

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Sync-Pin")

    def _json(self, status, obj, extra=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _throttled(self, ip):
        left = banned_for(ip)
        if left:
            self._json(429, {"error": "too many attempts"}, {"Retry-After": str(left)})
            return True
        return False

    def _fail(self, ip, status, err):
        """Answer a failed request and count it. The failure that trips the ban is
        itself answered 429 so the attacker learns nothing more from it."""
        if record_failure(ip):
            return self._json(429, {"error": "too many attempts"}, {"Retry-After": str(BAN_SECONDS)})
        return self._json(status, {"error": err})

    def _code(self):
        m = re.match(r"^/api/state/([^/?]+)", self.path)
        return m.group(1) if m else None

    def _load(self, f):
        """Return {pin, data}; migrate legacy raw blobs (no pin) as unlocked."""
        try:
            obj = json.loads(f.read_text("utf-8"))
        except Exception:
            return {"pin": "", "data": {}}
        if isinstance(obj, dict) and "data" in obj and "pin" in obj:
            return {"pin": str(obj.get("pin") or ""), "data": obj.get("data") or {}}
        return {"pin": "", "data": obj}  # legacy raw blob = no pin

    @staticmethod
    def _pin_ok(given, stored):
        return hmac.compare_digest(given.encode("utf-8"), stored.encode("utf-8"))

    # --- routes ---
    def do_OPTIONS(self):
        self.send_response(204)
        if self.path.startswith("/api/"):
            self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/api/state/"):
            ip = self._ip()
            if self._throttled(ip):
                return
            code = self._code()
            if not code or not CODE_RE.match(code):
                return self._fail(ip, 400, "bad code")
            f = DATA / (code + ".json")
            if not f.exists():
                # A lookup for a code that does not exist is exactly what guessing looks
                # like, so it counts. A genuine first-time client makes one such call.
                if record_failure(ip):
                    return self._json(429, {"error": "too many attempts"}, {"Retry-After": str(BAN_SECONDS)})
                return self._json(200, {})
            rec = self._load(f)
            pin = (self.headers.get("X-Sync-Pin") or "").strip()
            if rec["pin"] and not self._pin_ok(pin, rec["pin"]):
                return self._fail(ip, 403, "pin")
            return self._json(200, rec["data"])
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/state/"):
            ip = self._ip()
            if self._throttled(ip):
                return
            code = self._code()
            if not code or not CODE_RE.match(code):
                return self._fail(ip, 400, "bad code")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > MAX_BODY:
                return self._fail(ip, 413, "bad size")
            try:
                body = json.loads(self.rfile.read(n))
            except Exception:
                return self._fail(ip, 400, "bad json")
            if not isinstance(body, dict):
                return self._fail(ip, 400, "bad json")
            pin = str(body.get("pin") or "").strip()
            data = body.get("data")
            if data is None:
                return self._fail(ip, 400, "no data")
            f = DATA / (code + ".json")
            if f.exists():
                existing = self._load(f)
                if existing["pin"] and not self._pin_ok(pin, existing["pin"]):
                    return self._fail(ip, 403, "pin")  # can't overwrite with wrong pin
            else:
                # creating a record: long random code + a PIN, and only while there is room
                if not CODE_NEW_RE.match(code):
                    return self._fail(ip, 403, "new sync codes must be %d+ random characters" % CODE_MIN_NEW)
                if len(pin) < PIN_MIN:
                    return self._fail(ip, 400, "a PIN of %d+ characters is required" % PIN_MIN)
                if sum(1 for _ in DATA.glob("*.json")) >= MAX_RECORDS:
                    return self._json(507, {"error": "storage full"})
            f.write_text(json.dumps({"pin": pin, "data": data}), "utf-8")  # first write claims the pin
            return self._json(200, {"ok": True})
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):  # keep the journal quiet
        pass


if __name__ == "__main__":
    print(f"espresso server on :{PORT}  data={DATA}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
