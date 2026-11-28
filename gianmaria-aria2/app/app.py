#!/usr/bin/env python3
"""
app.py - pagina web + coda + gestione dei worker. Non scarica nulla da solo:
ogni tipo di link ha il suo worker, in un file separato, lanciato come processo:

  Spotify / Apple Music          -> MusicDownload.py
  link e file .m3u / .m3u8       -> M3uDownload.py   (ffmpeg)
  tutto il resto (+ .torrent)    -> AriaDownload.py  (demone aria2 via JSON-RPC)

Protocollo dei worker: argomenti `<sorgente> -o <cartella> --events`; su stdout una riga JSON
per evento con le chiavi name, progress, info, path, note, error; codice di uscita 0 = ok.

Solo libreria standard. Storico in SQLite. Login opzionale (APP_USER + APP_PASSWORD).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))
DL = Path(os.environ.get("DOWNLOAD_DIR", "/downloads"))
PORT = int(os.environ.get("PORT", "8080"))
APP_USER = os.environ.get("APP_USER", "")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
AUTH = bool(APP_USER and APP_PASSWORD)
SESSION_DAYS = 30
SESSION_KEY = hashlib.sha256(f"k|{APP_USER}|{APP_PASSWORD}".encode()).digest()

# tipo -> (file del worker, cartella di destinazione, download contemporanei)
WORKERS = {
    "music": ("MusicDownload.py", DL / "Musica", int(os.environ.get("MAX_MUSIC", "4"))),
    "m3u": ("M3uDownload.py", DL, int(os.environ.get("MAX_M3U", "3"))),
    "aria": ("AriaDownload.py", DL, int(os.environ.get("MAX_ARIA", "5"))),
}
UPLOAD_EXT = {".m3u": "m3u", ".m3u8": "m3u", ".torrent": "aria"}
MAX_UPLOAD = 8 * 1024 * 1024

lock = threading.Lock()
conn = None
procs = {}  # id -> Popen del worker


def now():
    return int(time.time())


# ---------------------------------------------------------------- database
def init_db():
    global conn
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "uploads").mkdir(exist_ok=True)
    conn = sqlite3.connect(DATA / "history.db", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS downloads(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT NOT NULL, kind TEXT NOT NULL,
        name TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'queued',
        progress REAL DEFAULT 0, info TEXT DEFAULT '',
        path TEXT DEFAULT '', error TEXT DEFAULT '', gid TEXT DEFAULT '',
        created INTEGER, started INTEGER, finished INTEGER)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(downloads)")}
    if "source" not in cols:  # file caricato: percorso locale da dare al worker
        conn.execute("ALTER TABLE downloads ADD COLUMN source TEXT DEFAULT ''")
    conn.execute("UPDATE downloads SET kind='m3u' WHERE kind='m3u8'")
    # download interrotti da un riavvio: tornano in coda (i worker riprendono da dove possibile)
    conn.execute("UPDATE downloads SET status='queued', info='' WHERE status='running'")
    conn.commit()


def q(sql, args=()):
    with lock:
        cur = conn.execute(sql, args)
        conn.commit()
        return [dict(r) for r in cur.fetchall()] if cur.description else []


def upd(i, running_only=False, **kw):
    """Aggiorna una riga. Con running_only non sovrascrive un download annullato."""
    cols = ", ".join(f"{k}=?" for k in kw)
    extra = " AND status='running'" if running_only else ""
    q(f"UPDATE downloads SET {cols} WHERE id=?{extra}", (*kw.values(), i))


def get(i):
    r = q("SELECT * FROM downloads WHERE id=?", (i,))
    return r[0] if r else None


# ---------------------------------------------------------------- smistamento
URL_OK = re.compile(r"^(https?://|ftp://|magnet:\?)\S+$", re.I)


def kind_of(url):
    if re.search(r"^https?://([\w.-]+\.)?(spotify\.com|spotify\.link|music\.apple\.com)/", url, re.I):
        return "music"
    if re.search(r"\.m3u8?$", urllib.parse.urlparse(url).path, re.I):
        return "m3u"
    return "aria"


def safe(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", s).strip(" .")
    return s[:150] or "file"


# ---------------------------------------------------------------- worker
def worker_cmd(r):
    script, out, _ = WORKERS[r["kind"]]
    src = r["source"] or r["url"]
    cmd = [sys.executable, "-u", str(BASE / script), src, "-o", str(out), "--events"]
    if r["kind"] == "m3u" and r["source"]:  # file caricato: il nome dell'mp4 è quello del file
        cmd += ["--name", Path(r["url"].removeprefix("file:")).stem]
    if r["kind"] == "aria":
        cmd += ["--id", str(r["id"])]
    return cmd


def run_worker(r):
    i = r["id"]
    out = WORKERS[r["kind"]][1]
    try:
        out.mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen(worker_cmd(r), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1)
    except Exception as e:
        upd(i, True, status="error", error=str(e), finished=now())
        return
    procs[i] = p
    last_err, note, final_info, tail = "", "", "", ""
    try:
        for line in p.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                assert isinstance(ev, dict)
            except (ValueError, AssertionError):
                tail = line  # riga non JSON (es. traceback): utile se il worker fallisce
                continue
            kw = {k: ev[k] for k in ("name", "progress", "info", "path") if k in ev}
            if kw:
                upd(i, True, **kw)
            if "note" in ev:
                note = str(ev["note"])
            if "error" in ev:
                last_err = str(ev["error"])
            if "path" in ev:
                final_info = str(ev.get("info", ""))
        rc = p.wait()
    finally:
        procs.pop(i, None)
    if rc == 0:
        upd(i, True, status="complete", progress=100, info=final_info, error=note, finished=now())
    else:
        upd(i, True, status="error", error=last_err or note or tail or f"worker uscito con codice {rc}",
            finished=now())


def tick():
    running = {}
    for r in q("SELECT kind, COUNT(*) c FROM downloads WHERE status='running' GROUP BY kind"):
        running[r["kind"]] = r["c"]
    for r in q("SELECT * FROM downloads WHERE status='queued' ORDER BY id"):
        k = r["kind"]
        if k not in WORKERS:
            upd(r["id"], status="error", error="tipo di download sconosciuto", finished=now())
        elif running.get(k, 0) < WORKERS[k][2]:
            upd(r["id"], status="running", started=now(), progress=0, error="")
            threading.Thread(target=run_worker, args=(r,), daemon=True).start()
            running[k] = running.get(k, 0) + 1


def scheduler():
    while True:
        try:
            tick()
        except Exception as e:
            print("scheduler:", e, file=sys.stderr)
        time.sleep(1)


def cancel(i):
    r = get(i)
    if not r or r["status"] not in ("queued", "running"):
        return
    upd(i, status="cancelled", finished=now())
    p = procs.get(i)
    if p:
        p.terminate()  # il worker pulisce da solo (es. aria2 rimuove il download)


# ---------------------------------------------------------------- login
def make_token():
    exp = str(now() + SESSION_DAYS * 86400)
    return f"{exp}.{hmac.new(SESSION_KEY, exp.encode(), 'sha256').hexdigest()}"


def valid_token(t):
    try:
        exp, sig = t.split(".", 1)
        good = hmac.new(SESSION_KEY, exp.encode(), "sha256").hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > now()
    except Exception:
        return False


def check_login(user, pw):
    a = hashlib.sha256(f"{user}\0{pw}".encode()).digest()
    b = hashlib.sha256(f"{APP_USER}\0{APP_PASSWORD}".encode()).digest()
    return hmac.compare_digest(a, b)


# ---------------------------------------------------------------- HTTP
def rel_file(path):
    """Percorso relativo a DL se è un file scaricabile dentro la cartella dei download."""
    try:
        p = Path(path).resolve()
        if p.is_file():
            return str(p.relative_to(DL.resolve()))
    except (OSError, ValueError):
        pass
    return ""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200, cookie=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def send_file_bytes(self, name, ctype):
        data = (BASE / name).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        if not AUTH:
            return True
        m = re.search(r"(?:^|;\s*)session=([^;]+)", self.headers.get("Cookie", ""))
        return bool(m and valid_token(m.group(1)))

    def body(self, limit=1_000_000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def serve_download(self, rel):
        try:
            p = (DL / urllib.parse.unquote(rel)).resolve()
            p.relative_to(DL.resolve())
            if not p.is_file():
                raise FileNotFoundError
        except (ValueError, OSError):
            return self.send_json({"error": "non trovato"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(p.stat().st_size))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" + urllib.parse.quote(p.name))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(p, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/":
            self.send_file_bytes("index.html", "text/html; charset=utf-8")
        elif u.path == "/service-worker.js":  # elimina il vecchio service worker della WebUI di aria2
            self.send_file_bytes("service-worker.js", "application/javascript")
        elif u.path == "/api/auth":
            self.send_json({"required": AUTH, "ok": self.authed()})
        elif not self.authed():
            self.send_json({"error": "non autorizzato"}, 401)
        elif u.path == "/api/downloads":
            st = urllib.parse.parse_qs(u.query).get("status", [""])[0]
            rows = q("SELECT * FROM downloads ORDER BY id DESC LIMIT 500")
            for r in rows:
                r.pop("gid", None)
                r.pop("source", None)
                r["file"] = rel_file(r["path"]) if r["status"] == "complete" and r["path"] else ""
            self.send_json({"items": [r for r in rows if not st or r["status"] == st]})
        elif u.path.startswith("/files/"):
            self.serve_download(u.path[len("/files/"):])
        else:
            self.send_json({"error": "non trovato"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self.body(MAX_UPLOAD * 2 if path == "/api/upload" else 1_000_000)
        if data is None:
            return self.send_json({"error": "richiesta troppo grande"}, 413)
        if path == "/api/login":
            if not AUTH:
                return self.send_json({"ok": True})
            if check_login(str(data.get("user", "")), str(data.get("password", ""))):
                c = f"session={make_token()}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_DAYS * 86400}"
                return self.send_json({"ok": True}, cookie=c)
            time.sleep(1)  # rallenta i tentativi a raffica
            return self.send_json({"error": "credenziali errate"}, 401)
        if path == "/api/logout":
            return self.send_json({"ok": True}, cookie="session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
        if not self.authed():
            return self.send_json({"error": "non autorizzato"}, 401)

        if path == "/api/add":
            added, rejected, seen = 0, [], set()
            for url in re.split(r"\s+", str(data.get("urls", "")).strip()):
                if not url or url in seen:
                    continue
                seen.add(url)
                if not URL_OK.match(url) or (kind_of(url) in ("music", "m3u") and not url.lower().startswith("http")):
                    rejected.append(url)
                    continue
                q("INSERT INTO downloads(url, kind, created) VALUES(?,?,?)", (url, kind_of(url), now()))
                added += 1
            return self.send_json({"added": added, "rejected": rejected})
        if path == "/api/upload":  # file .m3u / .m3u8 (ffmpeg) oppure .torrent (aria2)
            name = safe(str(data.get("name", "")))
            ext = Path(name).suffix.lower()
            if ext not in UPLOAD_EXT:
                return self.send_json({"error": "sono ammessi solo file .m3u, .m3u8 e .torrent"}, 400)
            try:
                raw = base64.b64decode(str(data.get("data", "")), validate=True)
            except ValueError:
                return self.send_json({"error": "file non valido"}, 400)
            if not raw or len(raw) > MAX_UPLOAD:
                return self.send_json({"error": "file vuoto o troppo grande"}, 400)
            if ext != ".torrent" and b"#EXTM3U" not in raw:
                return self.send_json({"error": "non sembra una playlist .m3u"}, 400)
            dest = DATA / "uploads" / f"{uuid.uuid4().hex}{ext}"
            dest.write_bytes(raw)
            q("INSERT INTO downloads(url, kind, source, created) VALUES(?,?,?,?)",
              (f"file:{name}", UPLOAD_EXT[ext], str(dest), now()))
            return self.send_json({"ok": True})
        if path == "/api/clear":
            q("DELETE FROM downloads WHERE status IN ('complete','error','cancelled')")
            return self.send_json({"ok": True})
        m = re.fullmatch(r"/api/(cancel|retry|remove)/(\d+)", path)
        if m:
            act, i = m.group(1), int(m.group(2))
            if act == "cancel":
                cancel(i)
            elif act == "retry":
                q("UPDATE downloads SET status='queued', progress=0, info='', error='', "
                  "finished=NULL WHERE id=? AND status IN ('error','cancelled','complete')", (i,))
            else:
                cancel(i)
                q("DELETE FROM downloads WHERE id=?", (i,))
            return self.send_json({"ok": True})
        self.send_json({"error": "non trovato"}, 404)


def main():
    init_db()
    DL.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"In ascolto su :{PORT} - login {'attivo' if AUTH else 'disattivato'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
