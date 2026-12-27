#!/usr/bin/env python3
"""Webhook Telegram "pappagallo" per umbrelOS (solo libreria standard)."""
import collections
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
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
from plugin_api import (RESULT_PREFIX, add_schedule, locked_json, pending_take, pop_due_schedules,  # noqa: E402
                        purge_plugin, tg)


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


ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "my_chat_member",
                   "channel_post", "edited_channel_post", "inline_query"]
PLUGIN_TIMEOUT = 30            # secondi: oltre, il processo del plugin viene terminato
MAX_PLUGIN_PROCS = 4           # plugin in esecuzione contemporaneamente
RATE_WINDOW, RATE_MAX = 10, 10  # al massimo 10 eventi ogni 10 secondi per chat
RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runner.py")
RESERVED_COMMANDS = {"id", "annulla", "r"}  # comandi dell'app, non assegnabili ai plugin

_slots = threading.BoundedSemaphore(MAX_PLUGIN_PROCS)
_rl = threading.Lock()          # protegge _hits e _seen (separato da `lock`, che può restare occupato a lungo)
_hits = {}
_seen = collections.OrderedDict()
_hook_cache = {}
blocked = set()                 # chat private che hanno bloccato il bot (solo in memoria)


# ---------- esecuzione dei plugin ----------
def hook_defined(plugin, hook):
    """True se plugin.py definisce `def <hook>(...)` (senza eseguirlo)."""
    path = os.path.join(PLUGINS_DIR, plugin["name"], "plugin.py")
    try:
        key = (path, os.path.getmtime(path))
        if key not in _hook_cache:
            if len(_hook_cache) > 200:
                _hook_cache.clear()
            with open(path, encoding="utf-8") as f:
                _hook_cache[key] = set(re.findall(r"^def (\w+)\s*\(", f.read(), re.M))
        return hook in _hook_cache[key]
    except OSError:
        return False


def plugin_by_name(name):
    return next((p for p in installed_plugins() if p["name"] == name and p["enabled"]), None)


def invoke(plugin, hook, token, **info):
    """Esegue un hook del plugin in un processo separato, terminato dopo PLUGIN_TIMEOUT secondi."""
    job = dict(info, token=token, hook=hook, plugin={"name": plugin["name"], "command": plugin["command"]})
    if not _slots.acquire(timeout=60):
        print(f"ERRORE plugin {plugin['name']}: troppi plugin in esecuzione", flush=True)
        return {"ok": False, "busy": True, "answered": False}
    try:
        proc = subprocess.run([sys.executable, "-u", RUNNER], input=json.dumps(job).encode(),
                              capture_output=True, timeout=PLUGIN_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"ERRORE plugin {plugin['name']}: oltre {PLUGIN_TIMEOUT}s, terminato", flush=True)
        return {"ok": False, "timeout": True, "answered": False}
    except Exception as e:
        print(f"ERRORE plugin {plugin['name']}: {e}", flush=True)
        return {"ok": False, "answered": False}
    finally:
        _slots.release()
    result = {"ok": False, "answered": False}
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line.startswith(RESULT_PREFIX):
            try:
                result = json.loads(line[len(RESULT_PREFIX):])
            except ValueError:
                pass
        elif line.strip():
            print(f"[{plugin['name']}] {line}", flush=True)
    if proc.stderr:
        print(f"[{plugin['name']}] " + proc.stderr.decode(errors="replace")[-1500:], flush=True)
    return result


def say(token, chat_id, thread_id, text):
    payload = {"chat_id": chat_id, "text": text}
    if thread_id:
        payload["message_thread_id"] = thread_id
    return tg(token, "sendMessage", payload)


def report(token, chat_id, thread_id, plugin, res, label):
    """Aggiorna lo stato mostrato nella pagina e avvisa la chat se il plugin è fallito."""
    if res.get("ok"):
        last["send_error"] = None
        return
    if res.get("timeout"):
        text = f"⏱ Il plugin {label} non ha risposto in tempo."
    elif res.get("busy"):
        text = "⏳ Troppe richieste in corso, riprova tra poco."
    else:
        text = f"⚠️ Errore nel plugin {label}."
    last["send_error"] = text
    if chat_id is not None:
        say(token, chat_id, thread_id, text)


# ---------- ACL (elenco utenti autorizzati, per ID numerico) ----------
ACL_PATH = os.path.join(DATA_DIR, "acl.json")
CHATS_PATH = os.path.join(DATA_DIR, "chats.json")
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


def load_chats():
    """Gruppi e canali in cui il bot è stato aggiunto da un utente autorizzato: {id: {title, type, by}}."""
    try:
        with open(CHATS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_chats(chats):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CHATS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(chats, f)
    os.replace(tmp, CHATS_PATH)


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


# ---------- robustezza: limite di frequenza e aggiornamenti duplicati ----------
def rate_ok(key):
    """False se la chat ha superato RATE_MAX eventi negli ultimi RATE_WINDOW secondi."""
    now = time.time()
    with _rl:
        q = _hits.setdefault(key, collections.deque())
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(_hits) > 2000:
            for k in [k for k, v in _hits.items() if not v]:
                del _hits[k]
        if len(q) >= RATE_MAX:
            return False
        q.append(now)
        return True


def seen_before(update_id):
    """True se questo update_id è già stato elaborato (Telegram a volte lo rimanda)."""
    if not isinstance(update_id, int):
        return False
    with _rl:
        if update_id in _seen:
            return True
        _seen[update_id] = True
        while len(_seen) > 2000:
            _seen.popitem(last=False)
    return False


# ---------- smistamento degli aggiornamenti ----------
def thread_of(msg):
    return msg.get("message_thread_id") if msg.get("is_topic_message") else None


def parrot(token, msg):
    """Pappagallo: ripete il messaggio ricevuto."""
    chat_id = msg["chat"]["id"]
    thread = thread_of(msg)
    text = msg.get("text") or ""
    if text:
        res = say(token, chat_id, thread, text)
    else:  # foto, vocali, sticker...: li rimanda uguali
        payload = {"chat_id": chat_id, "from_chat_id": chat_id, "message_id": msg["message_id"]}
        if thread:
            payload["message_thread_id"] = thread
        res = tg(token, "copyMessage", payload)
    if res.get("ok"):
        last["send_error"] = None
        print(f"Risposta inviata alla chat {chat_id}", flush=True)
    else:
        last["send_error"] = str(res.get("description"))
        print(f"ERRORE invio alla chat {chat_id}: {last['send_error']}", flush=True)


def handle_message(token, update, user):
    msg = update.get("message") or update.get("edited_message") or {}
    edited = "edited_message" in update
    chat_id, uid, thread = msg["chat"]["id"], user["id"], thread_of(msg)
    text = msg.get("text") or ""
    if text.startswith("/") and not edited:
        parts = text.split(None, 1)
        cmd = parts[0][1:].split("@")[0].lower()
        if cmd == "annulla":
            had = pending_take(chat_id, uid)
            say(token, chat_id, thread, "↩️ Operazione annullata." if had else "Nessuna operazione in corso.")
            return
        plugin = find_plugin(cmd)
        if plugin and hook_defined(plugin, "run"):
            pending_take(chat_id, uid)  # un comando interrompe la conversazione in corso
            res = invoke(plugin, "run", token, chat_id=chat_id, thread_id=thread, user=user,
                         args=parts[1] if len(parts) > 1 else "", message=msg)
            return report(token, chat_id, thread, plugin, res, "/" + cmd)
    if not edited:
        pend = pending_take(chat_id, uid)  # conversazione avviata da un plugin con ctx.ask()
        if pend:
            plugin = plugin_by_name(pend.get("plugin"))
            if plugin and hook_defined(plugin, "on_message"):
                res = invoke(plugin, "on_message", token, chat_id=chat_id, thread_id=thread, user=user,
                             message=msg, state=pend.get("state"))
                return report(token, chat_id, thread, plugin, res, "/" + plugin["command"])
    parrot(token, msg)


# ---------- richieste con pulsanti da /send ----------
REQUESTS_PATH = os.path.join(DATA_DIR, "requests.json")
REQUEST_TTL = 7 * 86400


URL_RE = r"https?://\S{3,500}"
UNITS = {"s": 1, "m": 60, "h": 3600, "g": 86400, "d": 86400}
ACTION_KEYS = ("actions", "action", "callback_url", "callback")


def parse_duration(v):
    """Durata in secondi: numero o testo come "30s", "10m", "2h", "1g" (g/d = giorni). Da 5 s a 30 giorni."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        sec = float(v)
    else:
        m = re.fullmatch(r"\s*(\d+)\s*([smhgd])\s*", str(v), re.I)
        if not m:
            raise ValueError('durata non valida (esempi: "30s", "10m", "2h", "1g")')
        sec = int(m[1]) * UNITS[m[2].lower()]
    if not 5 <= sec <= 30 * 86400:
        raise ValueError("la durata deve essere tra 5 secondi e 30 giorni")
    return sec


def parse_actions(raw, method="POST"):
    """Azioni di un pulsante (una o una lista, eseguite in ordine). Ogni azione è:
    - un indirizzo http/https (o {"http": url, "method": "GET"|"POST", "body": {...}}): chiamata HTTP firmata;
    - un /comando di un plugin abilitato (o {"command": "/promemoria 10m ..."}): eseguito come se lo scrivesse chi clicca;
    - {"remind": "1h", "text": "...", "ask_again": true}: promemoria (e, con ask_again, la domanda viene riproposta);
    - {"send": "testo"}: messaggio nella chat."""
    items = raw if isinstance(raw, list) else [raw]
    if not 0 < len(items) <= 10:
        raise ValueError("da 1 a 10 azioni per pulsante")
    out = []
    for a in items:
        if isinstance(a, str):
            a = a.strip()
            if re.fullmatch(URL_RE, a):
                a = {"http": a, "method": method}
            elif re.fullmatch(r"/\w{1,32}(\s.{0,300})?", a, re.S):
                a = {"command": a}
            else:
                raise ValueError(f'azione non riconosciuta: "{a[:40]}" (serve un indirizzo http/https oppure un /comando)')
        if not isinstance(a, dict):
            raise ValueError("azione non valida")
        kinds = [k for k in ("http", "command", "remind", "send") if k in a]
        if len(kinds) != 1:
            raise ValueError('ogni azione ha una sola chiave tra "http", "command", "remind" e "send"')
        kind = kinds[0]
        if kind == "http":
            if not (isinstance(a["http"], str) and re.fullmatch(URL_RE, a["http"])):
                raise ValueError("http: indirizzo non valido")
            m = str(a.get("method", method)).upper()
            if m not in ("GET", "POST"):
                raise ValueError('"method" può essere GET o POST')
            act = {"http": a["http"], "method": m}
            if "body" in a:
                if m == "GET" or len(json.dumps(a["body"])) > 2000:
                    raise ValueError('"body" solo con POST e al massimo 2 KB')
                act["body"] = a["body"]
        elif kind == "command":
            mt = re.fullmatch(r"/(\w{1,32})(?:\s+(.{0,300}))?", str(a["command"]).strip(), re.S)
            if not mt:
                raise ValueError("command: serve un /comando")
            plugin = find_plugin(mt[1].lower())
            if not (plugin and hook_defined(plugin, "run")):
                raise ValueError(f"command: il plugin /{mt[1]} non è abilitato")
            act = {"command": str(a["command"]).strip()}
        elif kind == "remind":
            text = a.get("text")
            ask = a.get("ask_again") is True
            if text is not None and not (isinstance(text, str) and len(text) <= 200):
                raise ValueError('remind: "text" al massimo 200 caratteri')
            if not text and not ask:
                raise ValueError('remind: serve "text" oppure "ask_again": true')
            act = {"remind": parse_duration(a["remind"]), "text": text or "", "ask_again": ask}
        else:
            if not (isinstance(a["send"], str) and 0 < len(a["send"]) <= 4000):
                raise ValueError("send: serve un testo (1-4000 caratteri)")
            act = {"send": a["send"]}
        out.append(act)
    return out


def parse_send_buttons(data):
    """Valida i pulsanti di /send. Restituisce (tastiera, scelte, id) oppure solleva ValueError.
    Ogni pulsante con "data" ha le sue azioni ("actions", oppure "action" / "callback_url" / "callback"):
    vedi parse_actions. Le azioni a livello di richiesta valgono per i pulsanti che non hanno le proprie.
    In alternativa "plugin": il clic va a on_callback di quel plugin (dati: comando:dati, max 64 byte)."""
    buttons, plugin_name = data.get("buttons"), data.get("plugin")
    default_raw = next((data[k] for k in ACTION_KEYS if k in data), None)
    default = parse_actions(default_raw) if default_raw is not None else None
    cmd = None
    if plugin_name:
        plugin = find_plugin(str(plugin_name).lstrip("/").lower())
        if not (plugin and hook_defined(plugin, "on_callback")):
            raise ValueError("plugin non abilitato o senza on_callback")
        cmd = plugin["command"]
    rows = [buttons] if isinstance(buttons, list) and buttons and all(isinstance(b, dict) for b in buttons) else buttons
    if not (isinstance(rows, list) and 0 < len(rows) <= 10 and all(isinstance(r, list) and 0 < len(r) <= 8 for r in rows)):
        raise ValueError('"buttons" deve essere una lista di pulsanti o di righe di pulsanti')
    rid, choices, out_rows = secrets.token_hex(4), {}, []
    for row in rows:
        out = []
        for b in row:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) or not 0 < len(b["text"]) <= 64:
                raise ValueError('ogni pulsante ha bisogno di "text" (1-64 caratteri)')
            if isinstance(b.get("url"), str) and re.fullmatch(URL_RE, b["url"]):
                out.append({"text": b["text"], "url": b["url"]})
                continue
            if "data" not in b:
                raise ValueError('ogni pulsante ha bisogno di "data" oppure "url"')
            d = str(b["data"])
            own_raw = next((b[k] for k in ACTION_KEYS if k in b), None)
            try:
                actions = parse_actions(own_raw, str(b.get("method", "POST")).upper()) if own_raw is not None else default
            except ValueError as e:
                raise ValueError(f'pulsante "{b["text"]}": {e}')
            if cmd:
                if actions:
                    raise ValueError('usa "plugin" oppure le azioni dei pulsanti, non entrambi')
                cd = f"{cmd}:{d}"
                if len(cd.encode()) > 64:
                    raise ValueError("dati del pulsante troppo lunghi (max 64 byte con il comando del plugin)")
            elif actions:
                k = str(len(choices))
                choices[k] = {"text": b["text"], "data": d[:500], "actions": actions}
                cd = f"r:{rid}.{k}"
            else:
                raise ValueError(f'il pulsante "{b["text"]}" richiede delle azioni (o "plugin")')
            out.append({"text": b["text"], "callback_data": cd})
        out_rows.append(out)
    return {"inline_keyboard": out_rows}, choices, rid


def save_request(rid, choices, text, body=None):
    """Salva le scelte di una richiesta. `body` (la richiesta originale) serve a riproporre la domanda ("ask_again")."""
    keep = {k: body[k] for k in ("text", "buttons", "callback_url", "callback", "action", "actions", "parse_mode")
            if body and k in body}
    if len(json.dumps(keep)) > 20000:
        keep = None
    with locked_json(REQUESTS_PATH, dict) as reqs:
        now = time.time()
        for r in [r for r, v in reqs.items() if v.get("expires", 0) < now]:
            del reqs[r]
        if len(reqs) >= 500:
            raise ValueError("troppe richieste in attesa di risposta")
        reqs[rid] = {"choices": choices, "text": text[:200], "body": keep or None,
                     "expires": now + REQUEST_TTL, "answered": None}


def send_request(cfg, chat_id, body, thread_id=None):
    """Invia un messaggio con i suoi pulsanti (come /send) a una chat."""
    payload = {"chat_id": chat_id, "text": body["text"]}
    if thread_id:
        payload["message_thread_id"] = thread_id
    if body.get("parse_mode") in ("HTML", "MarkdownV2"):
        payload["parse_mode"] = body["parse_mode"]
    if body.get("buttons") is not None:
        markup, choices, rid = parse_send_buttons(body)
        if choices:
            save_request(rid, choices, body["text"], body)
        payload["reply_markup"] = markup
    return tg(cfg["token"], "sendMessage", payload)


def post_signed(url, body, method="POST", rid="", data=""):
    """Consegna la scelta firmata con la chiave API.
    POST: corpo JSON, X-Signature = sha256 HMAC del corpo.
    GET: nessun corpo; intestazioni X-Request-Id e X-Answer (codificata URL), X-Signature = HMAC di '<id>.<dati>'."""
    key = (get_api_key() or "").encode()
    headers = {"User-Agent": "umbrel-telegram-webhook"}
    if method == "GET":
        sig = hmac.new(key, f"{rid}.{data}".encode(), hashlib.sha256).hexdigest()
        headers.update({"X-Request-Id": rid, "X-Answer": urllib.parse.quote(str(data)), "X-Signature": "sha256=" + sig})
        req = urllib.request.Request(url, headers=headers)
    else:
        raw = json.dumps(body).encode()
        sig = hmac.new(key, raw, hashlib.sha256).hexdigest()
        headers.update({"Content-Type": "application/json", "X-Signature": "sha256=" + sig})
        req = urllib.request.Request(url, data=raw, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def run_action(token, act, ctx):
    """Esegue una azione di un pulsante. `ctx`: request_id, choice, user, chat_id, thread_id, message, text, body."""
    chat_id, thread, user = ctx["chat_id"], ctx["thread_id"], ctx["user"]
    if "http" in act:
        payload = act["body"] if "body" in act else {
            "request_id": ctx["rid"], "data": ctx["choice"]["data"], "label": ctx["choice"]["text"],
            "text": ctx["text"], "user_id": user.get("id"), "chat_id": chat_id,
            "message_id": ctx["message"].get("message_id")}
        return 200 <= post_signed(act["http"], payload, act["method"], ctx["rid"], ctx["choice"]["data"]) < 300
    if "command" in act:
        mt = re.fullmatch(r"/(\w+)(?:\s+(.*))?", act["command"], re.S)
        plugin = find_plugin(mt[1].lower())
        if not (plugin and hook_defined(plugin, "run")):
            print(f"Azione {act['command']}: plugin non abilitato", flush=True)
            return False
        fake = {"message_id": ctx["message"].get("message_id"), "chat": {"id": chat_id}, "from": user,
                "text": act["command"]}
        res = invoke(plugin, "run", token, chat_id=chat_id, thread_id=thread, user=user, args=mt[2] or "", message=fake)
        report(token, chat_id, thread, plugin, res, "/" + plugin["command"])
        return bool(res.get("ok"))
    if "remind" in act:
        data = {"text": act["text"]}
        if act["ask_again"] and ctx["body"]:
            data["resend"] = ctx["body"]
        add_schedule("_app", chat_id, thread, user.get("id"), time.time() + act["remind"], data)
        return True
    if "send" in act:
        return bool(say(token, chat_id, thread, act["send"]).get("ok"))
    return False


def handle_request_reply(token, cq, payload):
    """Clic su un pulsante di /send: esegue in ordine le azioni di quel pulsante."""
    def answer(text, alert=False):
        tg(token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": text, "show_alert": alert})

    if payload == "done":
        return answer("Hai già risposto")
    rid, _, k = payload.partition(".")
    msg, user = cq.get("message") or {}, cq.get("from") or {}
    with locked_json(REQUESTS_PATH, dict) as reqs:
        now = time.time()
        for r in [r for r, v in reqs.items() if v.get("expires", 0) < now]:
            del reqs[r]
        req = reqs.get(rid)
        if not req:
            return answer("Richiesta scaduta", True)
        if req.get("answered"):
            return answer("Qualcuno ha già risposto")
        choice = req["choices"].get(k)
        if not choice:
            return answer("Scelta non valida", True)
        req["answered"] = {"by": user.get("id"), "at": now}
        # richieste salvate dalle versioni precedenti: un solo URL
        actions = choice.get("actions") or [
            {"http": choice.get("url") or req.get("url"), "method": choice.get("method", "POST")}]
        text, body = req.get("text", ""), req.get("body")
    answer("Ricevuto ✅")  # subito: le azioni possono richiedere tempo
    chat_id, thread = (msg.get("chat") or {}).get("id"), thread_of(msg)
    ctx = {"rid": rid, "choice": choice, "user": user, "chat_id": chat_id, "thread_id": thread,
           "message": msg, "text": text, "body": body}
    done, failed = 0, None
    for i, act in enumerate(actions, 1):
        try:
            ok = run_action(token, act, ctx)
        except Exception as e:
            print(f"ERRORE azione {i} del pulsante '{choice['text']}': {e}", flush=True)
            ok = False
        if not ok:
            failed = i
            break
        done += 1
    if failed and not done:  # niente è stato eseguito: si può riprovare a cliccare
        with locked_json(REQUESTS_PATH, dict) as reqs:
            if rid in reqs:
                reqs[rid]["answered"] = None
        if chat_id:
            say(token, chat_id, thread, "⚠️ Non sono riuscito a eseguire l'azione, riprova.")
        return
    print(f"Pulsante '{choice['text']}': {done} di {len(actions)} azioni eseguite", flush=True)
    if chat_id and msg.get("message_id"):  # al posto dei pulsanti resta la risposta data
        tg(token, "editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg["message_id"], "reply_markup": {
            "inline_keyboard": [[{"text": ("⚠️ " if failed else "✅ ") + choice["text"], "callback_data": "r:done"}]]}})
    if failed and chat_id:
        say(token, chat_id, thread, f"⚠️ Azione {failed} di {len(actions)} non riuscita (eseguite: {done}).")


def handle_callback(token, cq):
    """Clic su un pulsante: i dati sono 'comando:dati' e vanno a on_callback(ctx) del plugin abilitato."""
    cmd, sep, payload = (cq.get("data") or "").partition(":")
    if sep and cmd == "r":
        return handle_request_reply(token, cq, payload)
    plugin = find_plugin(cmd) if sep else None
    msg = cq.get("message") or {}
    res = None
    if plugin and hook_defined(plugin, "on_callback"):
        chat_id = (msg.get("chat") or {}).get("id")
        res = invoke(plugin, "on_callback", token, chat_id=chat_id, thread_id=thread_of(msg),
                     user=cq.get("from"), message=msg, callback={
                         "id": cq.get("id"), "data": payload, "raw": cq.get("data"), "from": cq.get("from"),
                         "chat_id": chat_id, "message_id": msg.get("message_id"),
                         "inline_message_id": cq.get("inline_message_id")})
        print(f"Pulsante gestito dal plugin {plugin['name']}", flush=True)
    # Telegram deve sempre ricevere la risposta, altrimenti il pulsante resta in caricamento
    if cq.get("id") and not (res and res.get("answered")):
        ans = {"callback_query_id": cq["id"]}
        if res is None:
            ans["text"] = "Azione non più disponibile"
        elif not res.get("ok"):
            ans.update(text="Il plugin non ha risposto in tempo" if res.get("timeout") else "Errore nel plugin",
                       show_alert=True)
        tg(token, "answerCallbackQuery", ans)


def handle_inline(token, iq):
    """Ricerca inline (@bot comando testo): va a on_inline(ctx) del plugin con quel comando."""
    user = iq.get("from") or {}
    uid = user.get("id")

    def empty():
        tg(token, "answerInlineQuery", {"inline_query_id": iq["id"], "results": [], "cache_time": 0,
                                        "is_personal": True})

    if not (isinstance(uid, int) and uid in load_acl()):
        note_denied(user)
        return empty()
    if not rate_ok(uid):
        return empty()
    cmd, _, rest = (iq.get("query") or "").strip().partition(" ")
    plugin = find_plugin(cmd.lstrip("/").lower()) if cmd else None
    if not (plugin and hook_defined(plugin, "on_inline")):
        return empty()
    res = invoke(plugin, "on_inline", token, user=user, query=rest.strip(), inline_query_id=iq["id"])
    if not res.get("answered"):
        empty()


def handle_channel_post(token, post):
    """Post di un canale: solo se il bot è stato aggiunto da un utente autorizzato."""
    chat = post.get("chat") or {}
    cid = chat.get("id")
    if str(cid) not in load_chats() or not rate_ok(cid):
        return
    for plugin in installed_plugins():
        if plugin["enabled"] and hook_defined(plugin, "on_channel_post"):
            res = invoke(plugin, "on_channel_post", token, chat_id=cid, message=post)
            if not res.get("ok"):
                print(f"ERRORE plugin {plugin['name']} (post del canale {cid})", flush=True)


def handle_my_chat_member(token, ev):
    """Il bot è stato aggiunto/tolto da una chat, o un utente lo ha bloccato/sbloccato."""
    chat, user = ev.get("chat") or {}, ev.get("from") or {}
    cid, status = chat.get("id"), (ev.get("new_chat_member") or {}).get("status")
    if chat.get("type") == "private":
        if status == "kicked":
            blocked.add(cid)
            print(f"Il bot è stato bloccato dall'utente {cid}", flush=True)
        elif status == "member":
            blocked.discard(cid)
        return
    with lock:
        chats = load_chats()
        if status in ("member", "administrator"):
            if user.get("id") in load_acl():
                chats[str(cid)] = {"title": chat.get("title") or "", "type": chat.get("type") or "",
                                   "by": user.get("id")}
                save_chats(chats)
                print(f"Bot aggiunto a {chat.get('type')} {cid} da {user.get('id')}", flush=True)
                return
            print(f"Bot aggiunto a {cid} da un utente non autorizzato ({user.get('id')}): esco", flush=True)
            tg(token, "leaveChat", {"chat_id": cid})
        elif status in ("left", "kicked") and chats.pop(str(cid), None) is not None:
            save_chats(chats)
            print(f"Bot rimosso da {cid}", flush=True)


def handle_update(token, update):
    if update.get("my_chat_member"):
        return handle_my_chat_member(token, update["my_chat_member"])
    post = update.get("channel_post") or update.get("edited_channel_post")
    if post:
        return handle_channel_post(token, post)
    if update.get("inline_query"):
        return handle_inline(token, update["inline_query"])

    cq = update.get("callback_query")
    msg = update.get("message") or update.get("edited_message") or {}
    user = (cq or msg).get("from") or {}
    uid = user.get("id")
    chat_id = ((cq or {}).get("message") or msg).get("chat", {}).get("id", uid)
    if not rate_ok(chat_id):  # troppi eventi ravvicinati dalla stessa chat
        print(f"Limite di frequenza superato dalla chat {chat_id}", flush=True)
        if cq and cq.get("id"):
            tg(token, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Troppo veloce, riprova tra poco"})
        return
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
    handle_message(token, update, user)


# ---------- messaggi programmati ----------
def run_app_schedule(cfg, item):
    """Promemoria creati dalle azioni dei pulsanti di /send ({"remind": ...})."""
    data = item.get("data") or {}
    chat_id, thread = item["chat_id"], item.get("thread_id")
    if data.get("text"):
        say(cfg["token"], chat_id, thread, "⏰ Promemoria: " + data["text"])
    if data.get("resend"):  # ask_again: la domanda viene riproposta, con nuovi pulsanti
        try:
            res = send_request(cfg, chat_id, data["resend"], thread)
        except ValueError as e:
            print(f"ERRORE nel riproporre la domanda: {e}", flush=True)
            return
        if not res.get("ok"):
            print(f"ERRORE nel riproporre la domanda: {res.get('description')}", flush=True)


def run_schedule(item):
    cfg = load_config()
    if cfg and item["plugin"] == "_app":
        if item.get("user_id") in load_acl() and item["chat_id"] not in blocked:
            run_app_schedule(cfg, item)
        return
    plugin = plugin_by_name(item["plugin"])
    if not (cfg and plugin and hook_defined(plugin, "on_schedule")):
        return
    if item.get("user_id") not in load_acl() or item["chat_id"] in blocked:
        print(f"Messaggio programmato {item['id']} scartato (utente non autorizzato o chat bloccata)", flush=True)
        return
    res = invoke(plugin, "on_schedule", cfg["token"], chat_id=item["chat_id"], thread_id=item.get("thread_id"),
                 user={"id": item["user_id"]}, schedule={"id": item["id"], "data": item.get("data")})
    report(cfg["token"], item["chat_id"], item.get("thread_id"), plugin, res, "/" + plugin["command"])


def scheduler_loop():
    while True:
        time.sleep(5)
        try:
            for item in pop_due_schedules():
                threading.Thread(target=run_schedule, args=(item,), daemon=True).start()
        except Exception:
            print("ERRORE scheduler:\n" + traceback.format_exc(), flush=True)


def sync_webhook():
    """Se il webhook già registrato non riceve tutti i tipi di aggiornamento, aggiorna allowed_updates."""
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
    print("Webhook aggiornato per ricevere i nuovi tipi di aggiornamento" if res.get("ok")
          else "ERRORE aggiornamento webhook: " + str(res.get("description")), flush=True)


def startup_sync():
    sync_webhook()
    sync_commands()


# ---------- chiave API per l'invio dall'esterno ----------
API_KEY_PATH = os.path.join(DATA_DIR, "api_key")


def get_api_key(create=False, regenerate=False):
    if not regenerate:
        try:
            with open(API_KEY_PATH, encoding="utf-8") as f:
                key = f.read().strip()
            if key:
                return key
        except OSError:
            pass
    if not (create or regenerate):
        return None
    os.makedirs(DATA_DIR, exist_ok=True)
    key = secrets.token_urlsafe(32)
    fd = os.open(API_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key)
    return key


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
        if path == "/api/apikey":
            cfg = load_config()
            return self.send_json(200, {
                "key": get_api_key(create=True),
                "url": f"{cfg['public_url']}{PUBLIC_PREFIX}/send" if cfg else None})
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
        "/api/chats/leave": "chat_leave",
        "/api/apikey/regenerate": "apikey_regenerate",
    }

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == HOOK_PATH:
            return self.webhook()
        if path == "/send":
            return self.api_send()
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
        if isinstance(update, dict) and not seen_before(update.get("update_id")):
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
            "users": [{"id": i, "label": l, "blocked": i in blocked} for i, l in users.items()],
            "denied": [{k: d[k] for k in ("id", "name", "username", "count", "last")} for d in den],
            "chats": [dict(id=int(k), **v) for k, v in load_chats().items()],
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

    def chat_leave(self):
        data = self.read_json()
        try:
            cid = int(str((data or {}).get("id", "")).strip())
        except ValueError:
            return self.send_json(400, {"ok": False, "error": "ID non valido"})
        cfg = load_config()
        with lock:
            chats = load_chats()
            if chats.pop(str(cid), None) is not None:
                save_chats(chats)
        if cfg:
            tg(cfg["token"], "leaveChat", {"chat_id": cid})
        self.send_json(200, {"ok": True})

    def apikey_regenerate(self):
        get_api_key(regenerate=True)
        self.send_json(200, {"ok": True})

    def api_send(self):
        """POST /send: fa scrivere il bot agli utenti autorizzati (per script e automazioni).
        Autenticazione con la chiave API: Authorization: Bearer <chiave> oppure X-Api-Key."""
        key = get_api_key()
        auth = self.headers.get("Authorization") or ""
        got = auth[7:] if auth.lower().startswith("bearer ") else (self.headers.get("X-Api-Key") or "")
        if not key or not secrets.compare_digest(got.encode(), key.encode()):
            return self.send_json(401, {"ok": False, "error": "Chiave API mancante o errata"})
        cfg = load_config()
        if not cfg:
            return self.send_json(503, {"ok": False, "error": "Webhook non registrato"})
        if not rate_ok("api_send"):
            return self.send_json(429, {"ok": False, "error": "Troppe richieste"})
        data = self.read_json()
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not 0 < len(text) <= 4096:
            return self.send_json(400, {"ok": False, "error": "Serve \"text\" (1-4096 caratteri)"})
        users = load_acl()
        try:
            targets = [int(data["chat_id"])] if data.get("chat_id") is not None else list(users)
        except (TypeError, ValueError):
            return self.send_json(400, {"ok": False, "error": "chat_id non valido"})
        if any(t not in users for t in targets):
            return self.send_json(403, {"ok": False, "error": "chat_id non autorizzato: solo utenti dell'ACL"})
        if not targets:
            return self.send_json(409, {"ok": False, "error": "Nessun utente autorizzato"})
        payload = {"text": text}
        rid = choices = None
        if data.get("buttons") is not None:
            try:
                markup, choices, rid = parse_send_buttons(data)
                if choices:
                    save_request(rid, choices, text, data)
            except ValueError as e:
                return self.send_json(400, {"ok": False, "error": str(e)})
            payload["reply_markup"] = markup
        if data.get("parse_mode") in ("HTML", "MarkdownV2"):
            payload["parse_mode"] = data["parse_mode"]
        if data.get("silent") is True:
            payload["disable_notification"] = True
        sent, failed = [], {}
        for t in targets:
            res = tg(cfg["token"], "sendMessage", dict(payload, chat_id=t))
            if res.get("ok"):
                sent.append(t)
            else:
                failed[str(t)] = str(res.get("description"))
        out = {"ok": bool(sent), "sent": sent, "failed": failed}
        if choices:
            out["request_id"] = rid
        self.send_json(200 if sent else 502, out)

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
                purge_plugin(name)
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
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print("In ascolto sulla porta 8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
