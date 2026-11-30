#!/usr/bin/env python3
"""
explored_receiver.py - small upload receiver for Biscuit's "Custom Endpoint" feature.

What it does:
  Biscuit sends each finished wardrive with an HTTP POST (multipart, file field "file").
  This program checks a secret token, saves the WiGLE CSV (or a .gpx) into ~/explored/inbox,
  and the normal 10 minute check (explored_pi.sh) then adds it to the map.
  Biscuit JSON payloads (which can carry extras such as ADS-B) are saved on their own into
  ~/explored/inbox_json, where the map pipeline never touches them.

Biscuit settings (on the phone):
  URL           https://<your upload address>/upload
  Method        POST
  Payloads      WiGLE CSV on. Biscuit JSON on only if you want the extras (ADS-B etc.) saved in inbox_json
  Body          Multipart, file field: file
  Extra header  Authorization: Bearer <token from ~/explored/receiver_token>
  Auto-upload   on, once the test upload works

Answers it gives Biscuit:
  200  saved (CSV/GPX into inbox, JSON into inbox_json) or a test upload
  400  empty or unrecognised file
  401  wrong or missing token
  409  this exact file was already received (duplicate)
  413  file bigger than 200 MB
No secrets are written to the log. Standard library only.
"""
import os, re, sys, json, time, hmac, hashlib, threading
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.environ.get("EXPLORED_BASE", os.path.expanduser("~/explored"))
INBOX = os.path.join(BASE, "inbox")
JSON_DIR = os.path.join(BASE, "inbox_json")
TOKEN_FILE = os.path.join(BASE, "receiver_token")
SEEN_FILE = os.path.join(BASE, "receiver_seen.txt")
LOG_FILE = os.path.join(BASE, "receiver.log")
PORT = int(os.environ.get("RECEIVER_PORT", "8787"))
MAX_BYTES = 200 * 1024 * 1024
LOCK = threading.Lock()


def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def read_token():
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def extract_file(ctype, body):
    """Return (filename, bytes) from a multipart body (field 'file', else first file part). Raw bodies are accepted too."""
    if ctype.lower().startswith("multipart/"):
        raw = b"MIME-Version: 1.0\r\nContent-Type: " + ctype.encode("latin-1", "replace") + b"\r\n\r\n" + body
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        first = None
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            fname = part.get_filename()
            data = part.get_payload(decode=True) or b""
            if name == "file":
                return fname or "", data
            if first is None and fname:
                first = (fname, data)
        if first:
            return first
        return "", b""
    return "", body


def sniff(data):
    """Work out what the file is. Returns csv, csv.gz, gpx, json or None."""
    if data[:2] == b"\x1f\x8b":
        return "csv.gz"
    head = data[:2048].lstrip(b"\xef\xbb\xbf \r\n\t")
    if head.startswith(b"WigleWifi"):
        return "csv"
    if head.startswith(b"<?xml") or head.startswith(b"<gpx"):
        return "gpx" if b"<gpx" in data[:4096] else None
    if head.startswith(b"{") or head.startswith(b"["):
        return "json"
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "explored-receiver"

    def log_message(self, fmt, *args):  # keep the default request log quiet
        pass

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorised(self):
        token = read_token()
        if not token:
            return False
        given = ""
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
        elif self.headers.get("X-Api-Key"):
            given = self.headers.get("X-Api-Key").strip()
        elif self.headers.get("X-Upload-Token"):
            given = self.headers.get("X-Upload-Token").strip()
        return hmac.compare_digest(given.encode(), token.encode())

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health", "/upload"):
            self.reply(200, {"ok": True, "service": "explored-receiver"})
        else:
            self.reply(404, {"ok": False})

    def do_POST(self):
        who = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        if not self.authorised():
            log("401 bad or missing token from %s" % who)
            self.reply(401, {"ok": False, "error": "unauthorised"})
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0:
            self.reply(411, {"ok": False, "error": "length required"})
            return
        if length > MAX_BYTES:
            log("413 too big (%d bytes) from %s" % (length, who))
            self.reply(413, {"ok": False, "error": "file too large"})
            return
        body = self.rfile.read(length)
        orig, data = extract_file(self.headers.get("Content-Type", ""), body)
        is_test = self.headers.get("X-Biscuit-Test", "") == "1"
        if is_test:
            log("200 test upload from %s (nothing saved)" % who)
            self.reply(200, {"ok": True, "test": True})
            return
        if not data:
            log("400 empty file from %s" % who)
            self.reply(400, {"ok": False, "error": "empty file"})
            return
        kind = sniff(data)
        if kind is None:
            log("400 unrecognised file '%s' from %s" % (orig[:60], who))
            self.reply(400, {"ok": False, "error": "not a WiGLE CSV or GPX"})
            return
        digest = hashlib.sha256(data).hexdigest()
        with LOCK:
            seen = set()
            try:
                with open(SEEN_FILE) as f:
                    seen = set(x.strip() for x in f)
            except OSError:
                pass
            if digest in seen:
                log("409 duplicate %s from %s" % (digest[:12], who))
                self.reply(409, {"ok": False, "error": "duplicate"})
                return
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(orig or "wardrive"))[:80]
            safe = re.sub(r"\.(csv|csv\.gz|gpx|json)$", "", safe, flags=re.I) or "wardrive"
            name = "biscuit_%s_%s.%s" % (time.strftime("%Y%m%d-%H%M%S"), safe, kind)
            dest = JSON_DIR if kind == "json" else INBOX     # JSON never goes where the map pipeline looks
            os.makedirs(dest, exist_ok=True)
            tmp = os.path.join(dest, name + ".part")
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(dest, name))
            with open(SEEN_FILE, "a") as f:
                f.write(digest + "\n")
        log("200 saved %s%s (%d bytes) from %s" % ("[json] " if kind == "json" else "", name, len(data), who))
        self.reply(200, {"ok": True, "saved": name})


def main():
    if not read_token():
        print("No token found in %s. Run: bash explored_pi.sh receiver-install" % TOKEN_FILE)
        return 1
    os.makedirs(INBOX, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log("listening on port %d, inbox %s" % (PORT, INBOX))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
