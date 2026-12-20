#!/usr/bin/env python3
"""Webhook Telegram "pappagallo" per umbrelOS (solo libreria standard)."""
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WWW_DIR = os.environ.get("WWW_DIR", "/www")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
# nginx pubblica l'app sotto /webhook/ e toglie il prefisso prima di inoltrare:
# Telegram chiama <dominio>/webhook/telegram, l'app riceve /telegram
PUBLIC_PREFIX = "/webhook"
HOOK_PATH = "/telegram"
lock = threading.Lock()
last = {"received": None, "send_error": None}


# ---------- configurazione ----------
def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    ok = isinstance(cfg, dict) and str(cfg.get("webhook_url", "")).endswith(PUBLIC_PREFIX + HOOK_PATH)
    return cfg if ok else None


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
        res = tg(token, "sendMessage", {"chat_id": chat_id, "text": msg["text"]})
    else:  # foto, vocali, sticker...: li rimanda uguali
        res = tg(token, "copyMessage", {
            "chat_id": chat_id,
            "from_chat_id": chat_id,
            "message_id": msg["message_id"],
        })
    if res.get("ok"):
        last["send_error"] = None
        print(f"Risposta inviata alla chat {chat_id}", flush=True)
    else:
        last["send_error"] = str(res.get("description"))
        print(f"ERRORE invio alla chat {chat_id}: {last['send_error']}", flush=True)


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
            "webhook_url": cfg["webhook_url"],
            "pending_update_count": info.get("pending_update_count"),
            "last_error_message": info.get("last_error_message"),
            "last_received": last["received"],
            "last_send_error": last["send_error"],
            "telegram_url_matches": info.get("url") == cfg["webhook_url"],
        })

    # --- POST ---
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == HOOK_PATH:
            return self.webhook()
        if path in ("/api/setup", "/api/delete"):
            # difesa CSRF: solo richieste JSON (non inviabili da un form cross-site)
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self.send_json(415, {"ok": False, "error": "Content-Type non valido"})
            return self.register() if path == "/api/setup" else self.unregister()
        self.send(404, "Not found")

    def webhook(self):
        cfg = load_config()
        got = self.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
        if not cfg:
            print("Webhook rifiutato: nessuna configurazione", flush=True)
            return self.send(403, "Forbidden")
        if not secrets.compare_digest(got.encode(), cfg["secret"].encode()):
            print("Webhook rifiutato: intestazione segreta mancante o errata", flush=True)
            return self.send(403, "Forbidden")
        update = self.read_json()
        last["received"] = time.strftime("%Y-%m-%d %H:%M:%S")
        print("Aggiornamento ricevuto da Telegram", flush=True)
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
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", base):
            return self.send_json(400, {"ok": False, "error": "Inserisci solo il dominio in HTTPS, senza percorso (es. https://miodominio.com)"})
        me = tg(token, "getMe")
        if not me.get("ok"):
            return self.send_json(400, {"ok": False, "error": "Token rifiutato da Telegram: " + str(me.get("description"))})
        with lock:
            old = load_config()
            if old and old["token"] != token:
                tg(old["token"], "deleteWebhook")
            secret = secrets.token_urlsafe(32)
            webhook_url = f"{base}{PUBLIC_PREFIX}{HOOK_PATH}"
            res = tg(token, "setWebhook", {
                "url": webhook_url,
                "secret_token": secret,
                "allowed_updates": ["message", "edited_message"],
                "drop_pending_updates": True,
            })
            if not res.get("ok"):
                return self.send_json(400, {"ok": False, "error": "setWebhook fallito: " + str(res.get("description"))})
            save_config({
                "token": token, "public_url": base, "webhook_url": webhook_url, "secret": secret,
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
