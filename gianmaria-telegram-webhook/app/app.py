#!/usr/bin/env python3
"""Webhook Telegram "pappagallo" per umbrelOS (solo libreria standard)."""
import importlib.util
import json
import os
import re
import shutil
import secrets
import threading
import time
import traceback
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

# ---------- plugin ----------
REPO = "GianmariaPrevitera/Umbrel_Store"
BRANCH = "master"
PLUGINS_REPO_DIR = "gianmaria-telegram-webhook/plugins"
PLUGINS_DIR = os.path.join(DATA_DIR, "plugins")
PLUGINS_DATA = os.path.join(DATA_DIR, "plugins_data")
STATE_PATH = os.path.join(DATA_DIR, "plugins_state.json")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
CMD_RE = re.compile(r"[a-z0-9_]{1,32}")
FILE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
RAW_PREFIX = "https://raw.githubusercontent.com/"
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



# ---------- gestione plugin ----------
def http_get(url, limit=300_000):
    req = urllib.request.Request(url, headers={"User-Agent": "umbrel-telegram-webhook"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file troppo grande")
    return data


def parse_manifest(name, raw):
    m = json.loads(raw)
    if not isinstance(m, dict):
        raise ValueError("plugin.json non valido")
    cmd = str(m.get("command") or name.replace("-", "_")).lower().lstrip("/")
    if not CMD_RE.fullmatch(cmd):
        raise ValueError("comando non valido")
    return {
        "name": name,
        "command": cmd,
        "description": str(m.get("description", ""))[:300],
        "version": str(m.get("version", ""))[:20],
    }


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_PATH)


def installed_plugins():
    state, out = load_state(), []
    try:
        names = sorted(os.listdir(PLUGINS_DIR))
    except OSError:
        return out
    for name in names:
        if not NAME_RE.fullmatch(name):
            continue
        try:
            with open(os.path.join(PLUGINS_DIR, name, "plugin.json"), "rb") as f:
                m = parse_manifest(name, f.read())
        except (OSError, ValueError):
            continue
        m["enabled"] = bool(state.get(name))
        out.append(m)
    return out


def remote_catalog():
    url = f"https://api.github.com/repos/{REPO}/contents/{PLUGINS_REPO_DIR}?ref={BRANCH}"
    items = json.loads(http_get(url))
    out = []
    for it in items:
        name = it.get("name", "")
        if it.get("type") != "dir" or not NAME_RE.fullmatch(name):
            continue
        try:
            raw = http_get(f"{RAW_PREFIX}{REPO}/{BRANCH}/{PLUGINS_REPO_DIR}/{name}/plugin.json")
            out.append(parse_manifest(name, raw))
        except Exception:
            continue
    return out


def install_plugin(name):
    url = f"https://api.github.com/repos/{REPO}/contents/{PLUGINS_REPO_DIR}/{name}?ref={BRANCH}"
    files = [f for f in json.loads(http_get(url)) if f.get("type") == "file"]
    if len(files) > 20 or {"plugin.json", "plugin.py"} - {f.get("name") for f in files}:
        raise ValueError("il plugin deve contenere plugin.json e plugin.py (max 20 file)")
    os.makedirs(PLUGINS_DIR, exist_ok=True)
    tmp = os.path.join(PLUGINS_DIR, "." + name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        for f in files:
            fname, dl = f.get("name", ""), f.get("download_url") or ""
            if not FILE_RE.fullmatch(fname) or not dl.startswith(RAW_PREFIX):
                raise ValueError("file non valido: " + fname)
            with open(os.path.join(tmp, fname), "wb") as fh:
                fh.write(http_get(dl))
        with open(os.path.join(tmp, "plugin.json"), "rb") as fh:
            parse_manifest(name, fh.read())
        dest = os.path.join(PLUGINS_DIR, name)
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(tmp, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_plugin(cmd):
    state = load_state()
    for p in installed_plugins():
        if p["command"] == cmd and state.get(p["name"]):
            return p
    return None


class Ctx:
    """Oggetto passato a run(ctx) dei plugin."""

    def __init__(self, token, chat_id, plugin, args, msg):
        self._token, self.chat_id, self.args, self.message = token, chat_id, args, msg
        self.data_dir = os.path.join(PLUGINS_DATA, plugin["name"])
        os.makedirs(self.data_dir, exist_ok=True)

    def send(self, text):
        return tg(self._token, "sendMessage", {"chat_id": self.chat_id, "text": str(text)[:4000]})


def run_plugin(plugin, token, chat_id, args, msg):
    path = os.path.join(PLUGINS_DIR, plugin["name"], "plugin.py")
    spec = importlib.util.spec_from_file_location("plugin_" + plugin["name"].replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ctx = Ctx(token, chat_id, plugin, args, msg)
    out = mod.run(ctx)
    if isinstance(out, str) and out:
        return ctx.send(out)
    return {"ok": True}


def parrot(token, update):
    """Pappagallo: ripete il messaggio ricevuto."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = msg.get("text") or ""
    if text.startswith("/"):
        parts = text.split(None, 1)
        cmd = parts[0][1:].split("@")[0].lower()
        plugin = find_plugin(cmd)
        if plugin:
            try:
                res = run_plugin(plugin, token, chat_id, parts[1] if len(parts) > 1 else "", msg)
            except Exception:
                print(f"ERRORE plugin {plugin['name']}:\n{traceback.format_exc()}", flush=True)
                res = tg(token, "sendMessage", {"chat_id": chat_id, "text": f"Errore nel plugin /{cmd}"})
            if res.get("ok"):
                last["send_error"] = None
                print(f"Plugin {plugin['name']} eseguito per la chat {chat_id}", flush=True)
            else:
                last["send_error"] = str(res.get("description"))
                print(f"ERRORE invio plugin {plugin['name']}: {last['send_error']}", flush=True)
            return
    if text:
        res = tg(token, "sendMessage", {"chat_id": chat_id, "text": text})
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
        if path == "/api/plugins":
            return self.send_json(200, {"plugins": installed_plugins()})
        if path == "/api/plugins/available":
            return self.plugins_available()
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
    POST_ROUTES = {
        "/api/setup": "register",
        "/api/delete": "unregister",
        "/api/plugins/install": "plugin_install",
        "/api/plugins/toggle": "plugin_toggle",
        "/api/plugins/delete": "plugin_delete",
    }

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == HOOK_PATH:
            return self.webhook()
        handler = self.POST_ROUTES.get(path)
        if handler:
            # difesa CSRF: solo richieste JSON (non inviabili da un form cross-site)
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self.send_json(415, {"ok": False, "error": "Content-Type non valido"})
            return getattr(self, handler)()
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

    def plugins_available(self):
        try:
            installed = {p["name"]: p for p in installed_plugins()}
            cat = remote_catalog()
        except Exception as e:
            return self.send_json(502, {"ok": False, "error": "Repository non raggiungibile: " + str(e)})
        for p in cat:
            p["installed"] = p["name"] in installed
            p["update"] = p["name"] in installed and installed[p["name"]]["version"] != p["version"]
        self.send_json(200, {"ok": True, "available": cat})

    def plugin_body(self):
        data = self.read_json()
        name = str(data.get("name", "")) if isinstance(data, dict) else ""
        if not NAME_RE.fullmatch(name):
            self.send_json(400, {"ok": False, "error": "Nome plugin non valido"})
            return None, None
        return name, data

    def plugin_install(self):
        name, _ = self.plugin_body()
        if not name:
            return
        try:
            install_plugin(name)
        except Exception as e:
            return self.send_json(400, {"ok": False, "error": "Installazione fallita: " + str(e)})
        self.send_json(200, {"ok": True})

    def plugin_toggle(self):
        name, data = self.plugin_body()
        if not name:
            return
        enabled = data.get("enabled") is True
        with lock:
            plugins = {p["name"]: p for p in installed_plugins()}
            if name not in plugins:
                return self.send_json(404, {"ok": False, "error": "Plugin non installato"})
            if enabled:
                clash = [p["name"] for p in plugins.values()
                         if p["enabled"] and p["name"] != name and p["command"] == plugins[name]["command"]]
                if clash:
                    return self.send_json(409, {"ok": False, "error": f"Il comando /{plugins[name]['command']} è già usato da {clash[0]}"})
            st = load_state()
            st[name] = enabled
            save_state(st)
        self.send_json(200, {"ok": True})

    def plugin_delete(self):
        name, _ = self.plugin_body()
        if not name:
            return
        with lock:
            shutil.rmtree(os.path.join(PLUGINS_DIR, name), ignore_errors=True)
            shutil.rmtree(os.path.join(PLUGINS_DATA, name), ignore_errors=True)
            st = load_state()
            st.pop(name, None)
            save_state(st)
        self.send_json(200, {"ok": True})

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
