#!/usr/bin/env python3
"""Webhook Telegram "pappagallo" per umbrelOS (solo libreria standard)."""
import importlib.util
import io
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
import zipfile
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


ARCHIVE_URL = f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}"
CATALOG_TTL = 300
_catalog = {"at": 0.0, "plugins": None, "warnings": []}


def zip_files(name, raw):
    """File di un plugin letti in memoria da uno zip.
    Accetta i file nella radice oppure dentro un'unica cartella (di solito <name>/)."""
    zf = zipfile.ZipFile(io.BytesIO(raw))
    entries = {}
    for info in zf.infolist():
        n = info.filename
        if info.is_dir() or n.startswith("__MACOSX/"):
            continue
        if n.startswith("/") or "\\" in n or ".." in n.split("/"):
            raise ValueError("percorso non valido nello zip")
        entries[n] = info
    if "plugin.json" in entries:
        prefix = ""
    else:
        dirs = sorted({n[:-len("plugin.json")] for n in entries if n.endswith("/plugin.json") and n.count("/") == 1})
        if not dirs:
            raise ValueError("plugin.json non trovato nello zip")
        prefix = name + "/" if name + "/" in dirs else dirs[0]
    out = {}
    for n, info in entries.items():
        if not n.startswith(prefix):
            continue
        rest = n[len(prefix):]
        if "/" in rest or rest.startswith("."):
            continue
        if not FILE_RE.fullmatch(rest):
            raise ValueError("file non valido: " + rest)
        with zf.open(info) as fh:
            data = fh.read(300_001)
        if len(data) > 300_000:
            raise ValueError("file troppo grande: " + rest)
        out[rest] = data
    if len(out) > 20 or {"plugin.json", "plugin.py"} - out.keys():
        raise ValueError("lo zip deve contenere plugin.json e plugin.py (max 20 file)")
    return out


def fetch_plugin_zips():
    """Scarica l'archivio del repository (nessun limite dell'API GitHub) e ne estrae plugins/*.zip."""
    zf = zipfile.ZipFile(io.BytesIO(http_get(ARCHIVE_URL, limit=20_000_000)))
    zips = {}
    for info in zf.infolist():
        if info.is_dir() or "/" not in info.filename:
            continue
        rel = info.filename.split("/", 1)[1]  # toglie la cartella radice <repo>-<branch>/
        folder, _, fname = rel.rpartition("/")
        name = fname[:-4]
        if folder != PLUGINS_REPO_DIR or not fname.endswith(".zip") or not NAME_RE.fullmatch(name):
            continue
        with zf.open(info) as fh:
            data = fh.read(300_001)
        if len(data) <= 300_000:
            zips[name] = data
    return zips


def remote_catalog(force=False):
    """(plugin, avvisi): elenco dal repository, in cache per qualche minuto."""
    if not force and _catalog["plugins"] is not None and time.time() - _catalog["at"] < CATALOG_TTL:
        return [dict(p) for p in _catalog["plugins"]], list(_catalog["warnings"])
    out, warnings = [], []
    for name, data in sorted(fetch_plugin_zips().items()):
        try:
            out.append(parse_manifest(name, zip_files(name, data)["plugin.json"]))
        except Exception as e:
            warnings.append(f"{name}.zip: {e}")
    _catalog.update(at=time.time(), plugins=out, warnings=warnings)
    return [dict(p) for p in out], warnings


def install_plugin(name):
    zips = fetch_plugin_zips()
    if name not in zips:
        raise ValueError("plugin non presente nel repository")
    files = zip_files(name, zips[name])
    parse_manifest(name, files["plugin.json"])
    os.makedirs(PLUGINS_DIR, exist_ok=True)
    tmp = os.path.join(PLUGINS_DIR, "." + name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        for fname, data in files.items():
            with open(os.path.join(tmp, fname), "wb") as fh:
                fh.write(data)
        dest = os.path.join(PLUGINS_DIR, name)
        shutil.rmtree(dest, ignore_errors=True)
        os.replace(tmp, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


MANAGED_PATH = os.path.join(DATA_DIR, "commands_managed.json")
CMD_SCOPE = {"type": "all_private_chats"}


def load_managed():
    try:
        with open(MANAGED_PATH, encoding="utf-8") as f:
            v = json.load(f)
        return {str(c) for c in v} if isinstance(v, list) else set()
    except (OSError, ValueError):
        return set()


def sync_commands():
    """Aggiunge/toglie nel menu di Telegram i comandi dei plugin, senza toccare gli altri
    (quelli impostati a mano da BotFather restano). Restituisce None se va a buon fine,
    altrimenti il motivo dell'errore."""
    cfg = load_config()
    if not cfg:
        return None
    token = cfg["token"]
    cur = tg(token, "getMyCommands", {"scope": CMD_SCOPE})
    if cur.get("ok") and not cur.get("result"):
        # lista delle chat private ancora vuota: parte da quella generale, che altrimenti verrebbe nascosta
        cur = tg(token, "getMyCommands")
    if not cur.get("ok"):  # senza la lista attuale non si tocca nulla
        print("ERRORE lettura comandi da Telegram: " + str(cur.get("description")), flush=True)
        return str(cur.get("description"))
    current = cur.get("result") or []
    plugins = installed_plugins()
    enabled = []
    for p in sorted(plugins, key=lambda x: x["command"]):
        if p["enabled"]:
            desc = " ".join(p["description"].split())[:256]
            enabled.append({"command": p["command"], "description": desc if len(desc) >= 3 else f"Esegue /{p['command']}"})
    managed = load_managed() | {p["command"] for p in plugins}
    cmds = ([c for c in current if c.get("command") not in managed] + enabled)[:100]
    if cmds:
        res = tg(token, "setMyCommands", {"commands": cmds[:100], "scope": CMD_SCOPE})
    else:
        res = tg(token, "deleteMyCommands", {"scope": CMD_SCOPE})
    if res.get("ok"):
        try:
            with open(MANAGED_PATH, "w", encoding="utf-8") as f:
                json.dump(sorted(c["command"] for c in enabled), f)
        except OSError:
            pass
        print("Comandi su Telegram: " + (", ".join("/" + c["command"] for c in cmds) or "nessuno"), flush=True)
        return None
    print("ERRORE aggiornamento comandi su Telegram: " + str(res.get("description")), flush=True)
    return str(res.get("description"))


def find_plugin(cmd):
    state = load_state()
    for p in installed_plugins():
        if p["command"] == cmd and state.get(p["name"]):
            return p
    return None


ALLOWED_UPDATES = ["message", "edited_message", "callback_query"]


def load_plugin_module(plugin):
    path = os.path.join(PLUGINS_DIR, plugin["name"], "plugin.py")
    spec = importlib.util.spec_from_file_location("plugin_" + plugin["name"].replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Ctx:
    """Oggetto passato ai plugin: run(ctx) per i comandi, on_callback(ctx) per i clic sui pulsanti."""

    def __init__(self, token, chat_id, plugin, args, msg, callback=None):
        self._token = token
        self._command = plugin["command"]
        self.chat_id, self.args, self.message = chat_id, args, msg
        self.callback = callback  # None se non è un clic su un pulsante
        self.data = callback["data"] if callback else ""
        self.answered = False
        self.data_dir = os.path.join(PLUGINS_DATA, plugin["name"])
        os.makedirs(self.data_dir, exist_ok=True)

    # --- pulsanti ---
    def button(self, text, data=None, url=None):
        """Pulsante inline: con `data` il clic arriva a on_callback del plugin, con `url` apre un link."""
        b = {"text": str(text)}
        if url:
            b["url"] = str(url)
        else:
            cd = f"{self._command}:{'' if data is None else data}"
            if len(cd.encode()) > 64:
                raise ValueError("i dati del pulsante superano i 64 byte consentiti da Telegram")
            b["callback_data"] = cd
        return b

    @staticmethod
    def _markup(buttons):
        if not buttons:
            return None
        rows = [buttons] if all(isinstance(b, dict) for b in buttons) else buttons
        return {"inline_keyboard": rows}

    def _call(self, method, payload):
        res = tg(self._token, method, payload)
        if not res.get("ok"):
            print(f"ERRORE {method}: {res.get('description')}", flush=True)
        return res

    def _target(self, message_id):
        mid = message_id or (self.callback or {}).get("message_id")
        if not mid:
            raise ValueError("message_id mancante")
        return {"chat_id": self.chat_id, "message_id": mid}

    # --- messaggi ---
    def send(self, text, buttons=None, parse_mode=None):
        payload = {"chat_id": self.chat_id, "text": str(text)[:4000]}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if buttons:
            payload["reply_markup"] = self._markup(buttons)
        return self._call("sendMessage", payload)

    def edit(self, text, buttons=None, message_id=None, parse_mode=None):
        """Modifica il testo di un messaggio (di default quello del pulsante cliccato).
        Se non passi `buttons`, la tastiera viene tolta."""
        payload = dict(self._target(message_id), text=str(text)[:4000])
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if buttons:
            payload["reply_markup"] = self._markup(buttons)
        return self._call("editMessageText", payload)

    def edit_buttons(self, buttons, message_id=None):
        """Cambia solo i pulsanti di un messaggio (senza `buttons` li toglie)."""
        payload = dict(self._target(message_id), reply_markup=self._markup(buttons) or {"inline_keyboard": []})
        return self._call("editMessageReplyMarkup", payload)

    def answer(self, text=None, alert=False):
        """Conferma il clic: toglie l'icona di caricamento dal pulsante (con `text` mostra un avviso)."""
        if not self.callback or self.answered:
            return {"ok": False, "description": "nessun clic da confermare"}
        self.answered = True
        payload = {"callback_query_id": self.callback["id"]}
        if text:
            payload.update(text=str(text)[:200], show_alert=bool(alert))
        return self._call("answerCallbackQuery", payload)


def run_plugin(plugin, token, chat_id, args, msg):
    mod = load_plugin_module(plugin)
    ctx = Ctx(token, chat_id, plugin, args, msg)
    out = mod.run(ctx)
    if isinstance(out, str) and out:
        return ctx.send(out)
    return {"ok": True}


def handle_callback(token, cq):
    """Clic su un pulsante: i dati sono 'comando:dati' e vanno a on_callback(ctx) del plugin abilitato."""
    cmd, sep, payload = (cq.get("data") or "").partition(":")
    plugin = find_plugin(cmd) if sep else None
    msg = cq.get("message") or {}
    ctx = None
    try:
        if plugin:
            mod = load_plugin_module(plugin)
            if hasattr(mod, "on_callback"):
                callback = {
                    "id": cq.get("id"), "data": payload, "raw": cq.get("data"), "from": cq.get("from"),
                    "chat_id": (msg.get("chat") or {}).get("id"), "message_id": msg.get("message_id"),
                }
                ctx = Ctx(token, callback["chat_id"], plugin, "", msg, callback)
                out = mod.on_callback(ctx)
                if isinstance(out, str) and out:
                    ctx.edit(out)
                print(f"Pulsante gestito dal plugin {plugin['name']}", flush=True)
    except Exception:
        print(f"ERRORE plugin (pulsante {cq.get('data')}):\n{traceback.format_exc()}", flush=True)
        if ctx:
            ctx.answer("Errore nel plugin", alert=True)
    # Telegram deve sempre ricevere la risposta, altrimenti il pulsante resta in caricamento
    if cq.get("id") and not (ctx and ctx.answered):
        ans = {"callback_query_id": cq["id"]}
        if ctx is None:
            ans["text"] = "Azione non più disponibile"
        tg(token, "answerCallbackQuery", ans)


# ---------- ACL (elenco utenti autorizzati, per ID numerico) ----------
ACL_PATH = os.path.join(DATA_DIR, "acl.json")
RESERVED_COMMANDS = {"id"}  # comandi dell'app, non assegnabili ai plugin
denied = {}  # ID -> ultimi accessi negati (solo in memoria, max 20)


def load_acl():
    """{ID: etichetta}. File assente o illeggibile = nessun utente autorizzato."""
    try:
        with open(ACL_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {int(u["id"]): str(u.get("label", ""))[:40] for u in data.get("users", [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def save_acl(users):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = ACL_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"users": [{"id": i, "label": l} for i, l in users.items()]}, f)
    os.replace(tmp, ACL_PATH)


def note_denied(user):
    uid = user.get("id")
    if not isinstance(uid, int):
        return
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    with lock:
        e = denied.setdefault(uid, {"id": uid, "count": 0})
        e.update(name=name, username=user.get("username") or "", ts=time.time(),
                 last=time.strftime("%Y-%m-%d %H:%M:%S"), count=e["count"] + 1)
        while len(denied) > 20:
            denied.pop(min(denied, key=lambda k: denied[k]["ts"]))


def handle_update(token, update):
    cq = update.get("callback_query")
    msg = update.get("message") or update.get("edited_message") or {}
    user = (cq or msg).get("from") or {}
    uid = user.get("id")
    allowed = isinstance(uid, int) and uid in load_acl()

    # /id è sempre disponibile: serve a scoprire il proprio ID da far autorizzare
    text = (msg.get("text") or "").split(None, 1)
    if text and text[0].split("@")[0].lower() == "/id" and isinstance(uid, int):
        if not allowed:
            note_denied(user)
        tg(token, "sendMessage", {
            "chat_id": msg["chat"]["id"], "parse_mode": "HTML",
            "text": f"🆔 Il tuo ID Telegram è <code>{uid}</code>\n" + (
                "✅ Sei autorizzato." if allowed else "⛔ Non sei autorizzato: comunica questo ID all'amministratore."),
        })
        return

    if not allowed:
        note_denied(user)
        print(f"Accesso negato all'utente {uid}", flush=True)
        if cq and cq.get("id"):  # il pulsante non deve restare in caricamento
            tg(token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Non autorizzato"})
        return

    if cq:
        return handle_callback(token, cq)
    parrot(token, update)


def sync_webhook():
    """Se il webhook già registrato non riceve i clic sui pulsanti, aggiorna allowed_updates."""
    cfg = load_config()
    if not cfg:
        return
    info = tg(cfg["token"], "getWebhookInfo").get("result") or {}
    have = info.get("allowed_updates")
    if info.get("url") != cfg["webhook_url"] or have is None or set(ALLOWED_UPDATES) <= set(have):
        return
    res = tg(cfg["token"], "setWebhook", {
        "url": cfg["webhook_url"], "secret_token": cfg["secret"], "allowed_updates": ALLOWED_UPDATES,
    })
    print("Webhook aggiornato per ricevere i pulsanti" if res.get("ok")
          else "ERRORE aggiornamento webhook: " + str(res.get("description")), flush=True)


def startup_sync():
    sync_webhook()
    sync_commands()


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
            return self.plugins_list("refresh=1" in self.path)
        if path == "/api/acl":
            return self.acl_list()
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
        "/api/plugins/toggle": "plugin_toggle",
        "/api/acl/add": "acl_add",
        "/api/acl/remove": "acl_remove",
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
            threading.Thread(target=handle_update, args=(cfg["token"], update), daemon=True).start()

    def plugins_list(self, force=False):
        installed = {p["name"]: p for p in installed_plugins()}
        plugins, error = {}, None
        try:
            catalog, warnings = remote_catalog(force)
            for p in catalog:
                i = installed.get(p["name"])
                p["enabled"] = bool(i and i["enabled"])
                p["update"] = bool(i and i["version"] != p["version"])
                plugins[p["name"]] = p
            if warnings:
                error = "Zip ignorati: " + "; ".join(warnings)
        except Exception as e:
            error = "Repository non raggiungibile: " + str(e)
        for n, i in installed.items():  # installati ma non (più) nel repository
            if n not in plugins:
                i["update"] = False
                plugins[n] = i
        self.send_json(200, {"plugins": [plugins[n] for n in sorted(plugins)], "error": error})

    def acl_list(self):
        users = load_acl()
        with lock:
            den = sorted((dict(d) for d in denied.values() if d["id"] not in users), key=lambda d: -d["ts"])
        self.send_json(200, {
            "users": [{"id": i, "label": l} for i, l in users.items()],
            "denied": [{k: d[k] for k in ("id", "name", "username", "count", "last")} for d in den],
        })

    def acl_id(self):
        data = self.read_json()
        try:
            uid = int(str((data or {}).get("id", "")).strip())
        except ValueError:
            uid = 0
        if not 0 < uid < 2 ** 52:
            self.send_json(400, {"ok": False, "error": "ID non valido: serve il numero positivo dell'utente Telegram"})
            return None, data
        return uid, data

    def acl_add(self):
        uid, data = self.acl_id()
        if uid is None:
            return
        label = " ".join(str(data.get("label", "")).split())[:40]
        with lock:
            if not label and uid in denied:
                label = (denied[uid].get("name") or denied[uid].get("username") or "")[:40]
            users = load_acl()
            users[uid] = label
            save_acl(users)
        self.send_json(200, {"ok": True})

    def acl_remove(self):
        uid, _ = self.acl_id()
        if uid is None:
            return
        with lock:
            users = load_acl()
            users.pop(uid, None)
            save_acl(users)
        self.send_json(200, {"ok": True})

    def plugin_toggle(self):
        """Abilita = scarica + abilita (anche per aggiornare). Disabilita = disabilita + elimina."""
        data = self.read_json()
        name = str(data.get("name", "")) if isinstance(data, dict) else ""
        if not NAME_RE.fullmatch(name):
            return self.send_json(400, {"ok": False, "error": "Nome plugin non valido"})
        enabled = data.get("enabled") is True
        plugin_dir = os.path.join(PLUGINS_DIR, name)
        with lock:
            st = load_state()
            if enabled:
                try:
                    install_plugin(name)
                except Exception as e:
                    return self.send_json(400, {"ok": False, "error": "Installazione fallita: " + str(e)})
                mine = next((p for p in installed_plugins() if p["name"] == name), None)
                clash = [p["name"] for p in installed_plugins()
                         if mine and p["enabled"] and p["name"] != name and p["command"] == mine["command"]]
                reserved = bool(mine and mine["command"] in RESERVED_COMMANDS)
                if not mine or clash or reserved:
                    shutil.rmtree(plugin_dir, ignore_errors=True)
                    st.pop(name, None)
                    save_state(st)
                    msg = ("Plugin non valido" if not mine else
                           f"Il comando /{mine['command']} è riservato all'app" if reserved else
                           f"Il comando /{mine['command']} è già usato da {clash[0]}")
                    return self.send_json(409, {"ok": False, "error": msg})
                st[name] = True
            else:
                st.pop(name, None)
                shutil.rmtree(plugin_dir, ignore_errors=True)
            save_state(st)
            warn = sync_commands()
        if warn:
            return self.send_json(200, {"ok": True, "warning": "Plugin aggiornato, ma Telegram non ha accettato i comandi: " + warn})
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
                "allowed_updates": ALLOWED_UPDATES,
                "drop_pending_updates": True,
            })
            if not res.get("ok"):
                return self.send_json(400, {"ok": False, "error": "setWebhook fallito: " + str(res.get("description"))})
            save_config({
                "token": token, "public_url": base, "webhook_url": webhook_url, "secret": secret,
                "bot": "@" + me["result"].get("username", ""),
            })
        sync_commands()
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
    threading.Thread(target=startup_sync, daemon=True).start()
    print("In ascolto sulla porta 8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
