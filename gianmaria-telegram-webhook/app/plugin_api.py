"""API condivisa tra l'app e i plugin.

I plugin non girano nel processo dell'app: ogni invocazione parte in un processo separato
(runner.py) che l'app termina se supera il tempo massimo. Quello che deve sopravvivere
(conversazioni in corso, promemoria) sta in file protetti da lock.
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import secrets
import time
import traceback
import urllib.error
import urllib.request

DATA_DIR = os.environ.get("DATA_DIR", "/data")
API_BASE = os.environ.get("TELEGRAM_API", "https://api.telegram.org").rstrip("/")
PLUGINS_DIR = os.path.join(DATA_DIR, "plugins")
PLUGINS_DATA = os.path.join(DATA_DIR, "plugins_data")
PENDING_PATH = os.path.join(DATA_DIR, "pending.json")
SCHEDULES_PATH = os.path.join(DATA_DIR, "schedules.json")
RESULT_PREFIX = "@@RESULT@@"
MAX_DOWNLOAD = 20 * 1024 * 1024   # limite di Telegram per getFile
MAX_UPLOAD = 50 * 1024 * 1024     # limite di Telegram per i bot
MAX_SCHEDULES = 200
MAX_SCHEDULES_PER_CHAT = 25
MAX_STATE_BYTES = 4096


# ---------- Telegram ----------
def tg(token, method, payload=None, timeout=15):
    req = urllib.request.Request(
        f"{API_BASE}/bot{token}/{method}",
        data=json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json"},
    )
    return _send(req, timeout)


def tg_multipart(token, method, fields, file_field, filename, data, timeout=60):
    """Chiamata con upload di un file (multipart/form-data)."""
    boundary = "----tg" + secrets.token_hex(12)
    parts = []
    for k, v in fields.items():
        if v is None:
            continue
        v = v if isinstance(v, str) else json.dumps(v)
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename or file_field)[:64]
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                  f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"{API_BASE}/bot{token}/{method}",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return _send(req, timeout)


def _send(req, timeout):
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


# ---------- file di stato condivisi (app + processi dei plugin) ----------
@contextlib.contextmanager
def locked_json(path, default):
    """Legge il JSON sotto lock esclusivo e lo riscrive alla fine (non se il blocco solleva un errore)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = default()
        yield data
        tmp = path + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _new_schedules():
    return {"next_id": 1, "items": []}


def pending_key(chat_id, user_id):
    return f"{chat_id}:{user_id}"


def pending_take(chat_id, user_id):
    """Toglie e restituisce la conversazione in corso con l'utente (None se assente o scaduta)."""
    with locked_json(PENDING_PATH, dict) as p:
        now = time.time()
        for k in [k for k, v in p.items() if v.get("expires", 0) < now]:
            del p[k]
        return p.pop(pending_key(chat_id, user_id), None)


def pop_due_schedules(max_late=86400):
    """Promemoria scaduti. Quelli ripetuti restano in elenco con la scadenza successiva."""
    now, due = time.time(), []
    with locked_json(SCHEDULES_PATH, _new_schedules) as s:
        keep = []
        for it in s["items"]:
            if it["due"] > now:
                keep.append(it)
                continue
            if it.get("repeat") or now - it["due"] <= max_late:
                due.append(dict(it))
            if it.get("repeat"):
                while it["due"] <= now:
                    it["due"] += it["repeat"]
                keep.append(it)
        s["items"] = keep
    return due


def add_schedule(plugin, chat_id, thread_id, user_id, due, data, repeat=None):
    """Aggiunge un messaggio programmato. `plugin` può essere "_app" (azioni dei pulsanti di /send)."""
    with locked_json(SCHEDULES_PATH, _new_schedules) as s:
        mine = [i for i in s["items"] if i["plugin"] == plugin and i["chat_id"] == chat_id]
        if len(s["items"]) >= MAX_SCHEDULES or len(mine) >= MAX_SCHEDULES_PER_CHAT:
            raise ValueError("troppi messaggi programmati")
        sid = s["next_id"]
        s["next_id"] += 1
        s["items"].append({"id": sid, "plugin": plugin, "chat_id": chat_id, "thread_id": thread_id,
                           "user_id": user_id, "due": due, "repeat": float(repeat) if repeat else None, "data": data})
    return sid


def purge_plugin(name):
    """Dimentica conversazioni e promemoria di un plugin (quando viene disabilitato)."""
    with locked_json(PENDING_PATH, dict) as p:
        for k in [k for k, v in p.items() if v.get("plugin") == name]:
            del p[k]
    with locked_json(SCHEDULES_PATH, _new_schedules) as s:
        s["items"] = [i for i in s["items"] if i["plugin"] != name]


# ---------- contesto dei plugin ----------
class Ctx:
    """Oggetto passato ai plugin: run(ctx), on_message(ctx), on_callback(ctx), on_schedule(ctx),
    on_channel_post(ctx), on_inline(ctx)."""

    def __init__(self, token, plugin, job):
        self._token = token
        self._plugin = plugin["name"]
        self._command = plugin["command"]
        self.chat_id = job.get("chat_id")
        self.thread_id = job.get("thread_id")
        self.user = job.get("user") or {}
        self.user_id = self.user.get("id")
        self.args = job.get("args", "")
        self.message = job.get("message") or {}
        self.callback = job.get("callback")
        self.state = job.get("state")
        self.query = job.get("query", "")
        self.inline_query_id = job.get("inline_query_id")
        sched = job.get("schedule") or {}
        self.schedule_id = sched.get("id")
        self.data = self.callback["data"] if self.callback else sched.get("data")
        self.answered = False
        self.data_dir = os.path.join(PLUGINS_DATA, plugin["name"])
        os.makedirs(self.data_dir, exist_ok=True)

    # --- contenuto del messaggio ricevuto ---
    @property
    def kind(self):
        for k in ("text", "photo", "document", "voice", "audio", "video", "video_note", "animation",
                  "sticker", "location", "contact", "poll"):
            if self.message.get(k):
                return k
        return "other"

    @property
    def text(self):
        return self.message.get("text") or self.message.get("caption") or ""

    @property
    def photo(self):
        """file_id della foto alla risoluzione maggiore."""
        p = self.message.get("photo")
        return p[-1]["file_id"] if p else None

    @property
    def document(self):
        return self.message.get("document")

    @property
    def voice(self):
        return self.message.get("voice")

    @property
    def location(self):
        return self.message.get("location")

    @property
    def contact(self):
        return self.message.get("contact")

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

    # --- chiamate a Telegram ---
    def _call(self, method, payload):
        res = tg(self._token, method, payload)
        if not res.get("ok"):
            print(f"ERRORE {method}: {res.get('description')}", flush=True)
        return res

    def _base(self, reply_to=None, silent=False):
        if self.chat_id is None:
            raise ValueError("nessuna chat disponibile (nelle ricerche inline usa answer_inline)")
        p = {"chat_id": self.chat_id}
        if self.thread_id:
            p["message_thread_id"] = self.thread_id
        if reply_to is True:
            reply_to = self.message.get("message_id")
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to}
        if silent:
            p["disable_notification"] = True
        return p

    def _target(self, message_id=None):
        cb = self.callback or {}
        if message_id is None and cb.get("inline_message_id"):
            return {"inline_message_id": cb["inline_message_id"]}
        mid = message_id or cb.get("message_id")
        if not mid or self.chat_id is None:
            raise ValueError("message_id mancante")
        return {"chat_id": self.chat_id, "message_id": mid}

    # --- invio ---
    def send(self, text, buttons=None, parse_mode=None, reply_to=None, silent=False):
        payload = dict(self._base(reply_to, silent), text=str(text)[:4000])
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if buttons:
            payload["reply_markup"] = self._markup(buttons)
        return self._call("sendMessage", payload)

    def _send_media(self, method, field, media, caption, filename, buttons, parse_mode, reply_to, silent):
        payload = self._base(reply_to, silent)
        if caption:
            payload["caption"] = str(caption)[:1024]
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if buttons:
            payload["reply_markup"] = self._markup(buttons)
        data = None
        if isinstance(media, (bytes, bytearray)):
            data, filename = bytes(media), filename or field
        elif isinstance(media, str):  # file nella cartella del plugin, altrimenti file_id o URL
            path, root = os.path.realpath(media), os.path.realpath(self.data_dir)
            if path.startswith(root + os.sep) and os.path.isfile(path):
                with open(path, "rb") as f:
                    data = f.read(MAX_UPLOAD + 1)
                filename = filename or os.path.basename(path)
        if data is None:
            payload[field] = media
            return self._call(method, payload)
        if len(data) > MAX_UPLOAD:
            raise ValueError("file troppo grande (max 50 MB)")
        res = tg_multipart(self._token, method, payload, field, filename, data)
        if not res.get("ok"):
            print(f"ERRORE {method}: {res.get('description')}", flush=True)
        return res

    def send_photo(self, photo, caption=None, buttons=None, parse_mode=None, reply_to=None, silent=False):
        """`photo`: file_id, URL, byte oppure percorso di un file nella cartella del plugin (ctx.data_dir)."""
        return self._send_media("sendPhoto", "photo", photo, caption, None, buttons, parse_mode, reply_to, silent)

    def send_document(self, document, caption=None, filename=None, buttons=None, parse_mode=None,
                      reply_to=None, silent=False):
        """`document`: file_id, URL, byte oppure percorso di un file nella cartella del plugin."""
        return self._send_media("sendDocument", "document", document, caption, filename, buttons,
                                parse_mode, reply_to, silent)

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

    def delete(self, message_id=None):
        """Cancella un messaggio (di default quello del pulsante cliccato)."""
        t = self._target(message_id)
        if "chat_id" not in t:
            raise ValueError("i messaggi inline non si possono cancellare")
        return self._call("deleteMessage", t)

    def download(self, file_id):
        """Scarica un file ricevuto (foto, documento, vocale...) e restituisce i byte (max 20 MB)."""
        r = self._call("getFile", {"file_id": file_id})
        if not r.get("ok"):
            raise ValueError("getFile: " + str(r.get("description")))
        if (r["result"].get("file_size") or 0) > MAX_DOWNLOAD:
            raise ValueError("file troppo grande (max 20 MB)")
        with urllib.request.urlopen(f"{API_BASE}/file/bot{self._token}/{r['result']['file_path']}", timeout=60) as resp:
            data = resp.read(MAX_DOWNLOAD + 1)
        if len(data) > MAX_DOWNLOAD:
            raise ValueError("file troppo grande (max 20 MB)")
        return data

    # --- clic sui pulsanti e ricerche inline ---
    def answer(self, text=None, alert=False):
        """Conferma il clic: toglie l'icona di caricamento dal pulsante (con `text` mostra un avviso)."""
        if not self.callback or self.answered:
            return {"ok": False, "description": "nessun clic da confermare"}
        self.answered = True
        payload = {"callback_query_id": self.callback["id"]}
        if text:
            payload.update(text=str(text)[:200], show_alert=bool(alert))
        return self._call("answerCallbackQuery", payload)

    def inline_article(self, id, title, text, description=None, parse_mode=None, buttons=None):
        """Risultato di testo per answer_inline."""
        content = {"message_text": str(text)[:4096]}
        if parse_mode:
            content["parse_mode"] = parse_mode
        r = {"type": "article", "id": str(id)[:64], "title": str(title)[:256], "input_message_content": content}
        if description:
            r["description"] = str(description)[:256]
        if buttons:
            r["reply_markup"] = self._markup(buttons)
        return r

    def answer_inline(self, results, cache_time=0):
        """Risponde alla ricerca inline (@bot comando testo) con una lista di risultati."""
        if not self.inline_query_id or self.answered:
            return {"ok": False, "description": "nessuna ricerca inline da rispondere"}
        self.answered = True
        return self._call("answerInlineQuery", {
            "inline_query_id": self.inline_query_id, "results": list(results)[:50],
            "cache_time": int(cache_time), "is_personal": True,
        })

    # --- conversazioni a più passaggi ---
    def ask(self, state=None, ttl=600):
        """Il prossimo messaggio di questo utente in questa chat arriva a on_message(ctx),
        con `ctx.state` = `state` (deve essere serializzabile in JSON). Vale una sola volta:
        per continuare il dialogo richiama ask() dentro on_message. Si annulla con /annulla."""
        if len(json.dumps(state)) > MAX_STATE_BYTES:
            raise ValueError("state troppo grande (max 4 KB)")
        if self.chat_id is None or self.user_id is None:
            raise ValueError("ask() richiede una chat e un utente")
        with locked_json(PENDING_PATH, dict) as p:
            p[pending_key(self.chat_id, self.user_id)] = {
                "plugin": self._plugin, "state": state, "expires": time.time() + min(max(int(ttl), 10), 3600)}

    def clear(self):
        """Annulla la conversazione in corso con questo utente."""
        with locked_json(PENDING_PATH, dict) as p:
            p.pop(pending_key(self.chat_id, self.user_id), None)

    # --- messaggi programmati ---
    def schedule(self, delay=None, at=None, data=None, repeat=None):
        """Programma una chiamata a on_schedule(ctx) di questo plugin per questa chat.
        `delay` secondi da adesso oppure `at` (timestamp Unix); `repeat` = ogni quanti secondi (min. 60);
        `data` (JSON, max 4 KB) torna in ctx.data. Restituisce l'id."""
        if (delay is None) == (at is None):
            raise ValueError("indica delay oppure at")
        if delay is not None and float(delay) < 1:
            raise ValueError("delay minimo 1 secondo")
        if repeat is not None and float(repeat) < 60:
            raise ValueError("repeat minimo 60 secondi")
        if len(json.dumps(data)) > MAX_STATE_BYTES:
            raise ValueError("data troppo grande (max 4 KB)")
        if self.chat_id is None:
            raise ValueError("schedule() richiede una chat")
        due = time.time() + float(delay) if delay is not None else float(at)
        return add_schedule(self._plugin, self.chat_id, self.thread_id, self.user_id, due, data, repeat)

    def schedules(self):
        """Messaggi programmati di questo plugin per questa chat: [{id, due, repeat, data}]."""
        with locked_json(SCHEDULES_PATH, _new_schedules) as s:
            return [{k: i[k] for k in ("id", "due", "repeat", "data")} for i in s["items"]
                    if i["plugin"] == self._plugin and i["chat_id"] == self.chat_id]

    def unschedule(self, schedule_id=None):
        """Cancella un messaggio programmato (o tutti quelli di questo plugin in questa chat). Restituisce quanti."""
        with locked_json(SCHEDULES_PATH, _new_schedules) as s:
            before = len(s["items"])
            s["items"] = [i for i in s["items"] if not (
                i["plugin"] == self._plugin and i["chat_id"] == self.chat_id
                and (schedule_id is None or i["id"] == schedule_id))]
            return before - len(s["items"])


# ---------- esecuzione di un hook (nel processo del runner) ----------
def run_job(job):
    plugin = job["plugin"]
    hook = job["hook"]
    ctx = Ctx(job["token"], plugin, job)
    try:
        path = os.path.join(PLUGINS_DIR, plugin["name"], "plugin.py")
        spec = importlib.util.spec_from_file_location("plugin_" + plugin["name"].replace("-", "_"), path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fn = getattr(mod, hook, None)
        if fn is None:
            return {"ok": True, "skipped": True, "answered": False}
        out = fn(ctx)
        if isinstance(out, str) and out:
            if hook == "on_callback":
                ctx.edit(out)
            elif hook in ("run", "on_message", "on_schedule"):
                ctx.send(out)
        return {"ok": True, "answered": ctx.answered}
    except Exception:
        traceback.print_exc()
        return {"ok": False, "answered": ctx.answered}
