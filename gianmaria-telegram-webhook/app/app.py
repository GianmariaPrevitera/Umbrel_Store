#!/usr/bin/env python3
"""Webhook Telegram "pappagallo" per umbrelOS (solo libreria standard)."""
import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WWW_DIR = os.environ.get("WWW_DIR", "/www")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
lock = threading.Lock()


# ---------- configurazione ----------
def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    os.replace(tmp, CONFIG_PATH)


def delete_config():
    try:
        os.remove(CONFIG_PATH)
    except OSError:
        pass


# ---------- Telegram ----------
def tg(token, method, payload=None, timeout=15):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"ok": False, "description": f"HTTP {e.code}"}
    except Exception as e:  # rete, timeout...
        return {"ok": False, "description": str(e)}


def parrot(token, update):
    """Pappagallo: ripete il messaggio ricevuto."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    if msg.get("text"):
        tg(token, "sendMessage", {"chat_id": chat_id, "text": msg["text"]})
    else:  # foto, vocali, sticker...: li rimanda uguali
        tg(token, "copyMessage", {
            "chat_id": chat_id,
            "from_chat_id": chat_id,
            "message_id": msg["message_id"],
        })


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "TgWebhook/1.0"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def send(self, code, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send(code, json.dumps(obj), "application/json; charset=utf-8")

    def read_json(self, limit=1_000_000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None

    # --- GET ---
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        cfg = load_config()
        if path == "/":
            return self.page()
        if path == "/api/status":
            return self.status(cfg)
        if path == "/healthz":
            return self.send(200, "ok")
        self.send(404, "Not found")

    def page(self):
        with open(os.path.join(WWW_DIR, "index.html"), "rb") as f:
            self.send(200, f.read(), "text/html; charset=utf-8")

    def status(self, cfg):
        if not cfg:
            return self.send_json(200, {"registered": False})
        info = tg(cfg["token"], "getWebhookInfo").get("result", {})
        self.send_json(200, {
            "registered": True,
            "bot": cfg.get("bot"),
            "public_url": cfg.get("public_url"),
            "webhook_url": f'{cfg.get("public_url")}/webhook/{cfg["path"]}',
            "pending_update_count": info.get("pending_update_count"),
            "last_error_message": info.get("last_error_message"),
            "telegram_url_matches": info.get("url", "").endswith("/webhook/" + cfg["path"]),
        })

    # --- POST ---
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/webhook/"):
            return self.webhook(path[len("/webhook/"):])
        if path in ("/api/setup", "/api/delete"):
            # difesa CSRF: solo richieste JSON (non inviabili da un form cross-site)
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self.send_json(415, {"ok": False, "error": "Content-Type non valido"})
            return self.register() if path == "/api/setup" else self.unregister()
        self.send(404, "Not found")

    def webhook(self, key):
        cfg = load_config()
        got = self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        if not cfg or not secrets.compare_digest(key, cfg["path"]) \
                or not secrets.compare_digest(got, cfg["secret"]):
            return self.send(403, "Forbidden")
        update = self.read_json()
        self.send(200, "ok")  # risposta subito: Telegram non deve riprovare
        if isinstance(update, dict):
            threading.Thread(target=parrot, args=(cfg["token"], update), daemon=True).start()

    def register(self):
        data = self.read_json()
        if not isinstance(data, dict):
            return self.send_json(400, {"ok": False, "error": "Richiesta non valida"})
        token = str(data.get("token", "")).strip()
        base = str(data.get("public_url", "")).strip().rstrip("/")
        if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", token):
            return self.send_json(400, {"ok": False, "error": "Token del bot non valido"})
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?(/[^\s?#]*)?", base):
            return self.send_json(400, {"ok": False, "error": "L'indirizzo pubblico deve essere HTTPS (es. https://bot.miodominio.it)"})
        me = tg(token, "getMe")
        if not me.get("ok"):
            return self.send_json(400, {"ok": False, "error": "Token rifiutato da Telegram: " + str(me.get("description"))})
        with lock:
            old = load_config()
            if old and old["token"] != token:
                tg(old["token"], "deleteWebhook")
            path, secret = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
            res = tg(token, "setWebhook", {
                "url": f"{base}/webhook/{path}",
                "secret_token": secret,
                "allowed_updates": ["message", "edited_message"],
                "drop_pending_updates": True,
            })
            if not res.get("ok"):
                return self.send_json(400, {"ok": False, "error": "setWebhook fallito: " + str(res.get("description"))})
            save_config({
                "token": token, "public_url": base, "path": path, "secret": secret,
                "bot": "@" + me["result"].get("username", ""),
            })
        self.send_json(200, {"ok": True, "bot": "@" + me["result"].get("username", "")})

    def unregister(self):
        with lock:
            cfg = load_config()
            if cfg:
                tg(cfg["token"], "deleteWebhook")
            delete_config()
        self.send_json(200, {"ok": True})


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    print("In ascolto sulla porta 8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
