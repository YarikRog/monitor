"""Temporary, password-protected Telegram login page. Disable after login."""
import asyncio
import concurrent.futures
import html
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
ADMIN_PASSWORD = os.environ["AUTH_PASSWORD"]
if len(ADMIN_PASSWORD) < 24:
    raise SystemExit("AUTH_PASSWORD must contain at least 24 characters")
SESSION_DIR = Path(os.environ.get("TELEGRAM_SESSION_DIR", "/data"))
SESSION_DIR.mkdir(parents=True, exist_ok=True)
SESSION_FILE = str(SESSION_DIR / "obukhiv_monitor_session")
loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()
client = TelegramClient(SESSION_FILE, API_ID, API_HASH)
state = {"phone": None, "phone_code_hash": None, "done": False, "attempts": 0}
lock = threading.Lock()

def run(coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=45)

async def connect():
    await client.connect()
    return await client.is_user_authorized()

def page(message="", stage="phone"):
    inputs = {
        "phone": '<label>Phone (+380...): <input name="phone" type="tel" required autocomplete="off"></label>',
        "code": '<label>Telegram code: <input name="code" required autocomplete="off"></label>',
        "password": '<label>Telegram 2FA password: <input name="password" type="password" required autocomplete="off"></label>',
    }
    form = "" if stage == "done" else '<form method="POST" action="/login">' + inputs[stage] + '<button type="submit">Continue</button></form>'
    return ('<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="referrer" content="no-referrer"><title>Telegram setup</title></head>'
            '<body style="font:18px system-ui;max-width:480px;margin:50px auto;padding:15px">'
            '<h2>Telegram account setup</h2><p>' + html.escape(message) + '</p>' + form + '</body></html>').encode()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, extra_headers=()):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
        for k,v in extra_headers:
            self.send_header(k,v)
        self.end_headers()
        self.wfile.write(body)

    def authenticated(self):
        import base64
        header = self.headers.get("Authorization", "")
        try:
            scheme, data = header.split(" ", 1)
            raw = base64.b64decode(data, validate=True).decode()
            username, password = raw.split(":", 1)
            return scheme.lower() == "basic" and username == "admin" and secrets.compare_digest(password, ADMIN_PASSWORD)
        except (ValueError, UnicodeError):
            return False

    def handle_request(self, post=False):
        if not self.authenticated():
            return self.respond(401, b"Authentication required", [("WWW-Authenticate", 'Basic realm="Telegram Setup"')])
        if self.path not in ("/", "/login"):
            return self.respond(404, b"Not found")
        if state["done"]:
            return self.respond(200, page("Login completed. Disable this setup service now.", "done"))
        if not post:
            stage = "code" if state["phone"] else "phone"
            return self.respond(200, page("Enter details only on this private page.", stage))
        length = int(self.headers.get("Content-Length", "0"))
        if length > 4096:
            return self.respond(413, b"Too large")
        fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
        with lock:
            if state["attempts"] >= 8:
                return self.respond(429, page("Too many attempts. Restart service to retry.", "done"))
            state["attempts"] += 1
            try:
                if not state["phone"]:
                    phone = fields.get("phone", [""])[0].strip()
                    if not phone.startswith("+") or len(phone) > 20:
                        raise ValueError("Enter phone in international format")
                    sent = run(client.send_code_request(phone))
                    state["phone"], state["phone_code_hash"] = phone, sent.phone_code_hash
                    return self.respond(200, page("Code requested. Check the Telegram app for your new account.", "code"))
                if "password" in fields:
                    run(client.sign_in(password=fields["password"][0]))
                else:
                    code = fields.get("code", [""])[0].strip()
                    try:
                        run(client.sign_in(phone=state["phone"], code=code, phone_code_hash=state["phone_code_hash"]))
                    except SessionPasswordNeededError:
                        return self.respond(200, page("Two-step verification enabled.", "password"))
                if run(client.is_user_authorized()):
                    state["done"] = True
                    run(client.disconnect())
                    return self.respond(200, page("Authorized. Session saved in /data. Disable this setup service.", "done"))
                raise ValueError("Login incomplete")
            except (Exception,) as exc:
                # Never show Telegram exception details or credentials in logs.
                stage = "code" if state["phone"] else "phone"
                return self.respond(400, page("Login failed. Check input or Telegram rate limits. " + type(exc).__name__, stage))

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request(post=True)

if __name__ == "__main__":
    if run(connect()):
        state["done"] = True
        run(client.disconnect())
    port = int(os.environ.get("PORT", "8080"))
    print("Temporary Telegram setup server ready; disable after authorization.", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
