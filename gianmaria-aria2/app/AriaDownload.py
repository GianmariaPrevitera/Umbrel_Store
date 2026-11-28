#!/usr/bin/env python3
"""
AriaDownload.py - scarica un link generico, un magnet o un file .torrent con un demone aria2
(JSON-RPC) e ne segue l'avanzamento. SOLO libreria standard.

Uso: python AriaDownload.py <link | magnet | file.torrent> [-o cartella] [--id N] [--events]
     [--rpc http://host:6800/jsonrpc] [--secret SEGRETO]
     (--rpc e --secret possono arrivare anche da ARIA_RPC e ARIA_SECRET)

- Il download ha un gid fisso ricavato da --id: se il worker viene rilanciato (riavvio,
  "Riprova") si riaggancia allo stesso download invece di duplicarlo.
- Un torrent già scaricato e in seeding conta come completato: il seeding prosegue in aria2.
- Con --events stampa una riga JSON per evento (name, progress, info, path, note, error).
"""
import argparse
import base64
import json
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EVENTS = False
KEYS = ["status", "totalLength", "completedLength", "downloadSpeed", "files", "errorMessage",
        "followedBy", "seeder", "bittorrent", "dir"]


def emit(**kw):
    if EVENTS:
        print(json.dumps(kw, ensure_ascii=False), flush=True)


class Fail(Exception):
    pass


class Stopped(Exception):
    pass


def hsize(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


class Aria:
    def __init__(self, url, secret):
        self.url, self.secret = url, secret

    def call(self, method, *params):
        p = ([f"token:{self.secret}"] if self.secret else []) + list(params)
        body = json.dumps({"jsonrpc": "2.0", "id": "1", "method": "aria2." + method, "params": p}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:  # aria2 risponde 400 con il messaggio d'errore
            d = json.loads(e.read().decode() or "{}")
        if "error" in d:
            raise RuntimeError(d["error"].get("message", "errore aria2"))
        return d["result"]


def make_gid(job_id):
    n = int(job_id) if job_id is not None else random.getrandbits(48)
    return f"{n:016x}"


def add(aria, source, out, gid):
    opts = {"gid": gid}
    if out:
        opts["dir"] = out
    p = Path(source)
    if not source.lower().startswith(("http://", "https://", "ftp://", "magnet:")) and p.is_file():
        data = base64.b64encode(p.read_bytes()).decode()
        return aria.call("addTorrent", data, [], opts)
    return aria.call("addUri", [source], opts)


def result_path(s):
    """Percorso finale: cartella del torrent se ha più file, altrimenti il file."""
    files = s.get("files") or []
    bt = (s.get("bittorrent") or {}).get("info", {}).get("name")
    if bt and len(files) > 1 and s.get("dir"):
        return str(Path(s["dir"]) / bt)
    return files[0].get("path", "") if files else ""


def follow(aria, gid):
    fails = 0
    while True:
        try:
            s = aria.call("tellStatus", gid, KEYS)
            fails = 0
        except urllib.error.URLError:
            fails += 1
            if fails > 30:
                raise Fail("aria2 non raggiungibile")
            time.sleep(1)
            continue
        except RuntimeError as e:
            raise Fail(str(e))
        if s.get("followedBy"):  # magnet: il vero download ha un altro gid
            gid = s["followedBy"][0]
            continue
        total, done = int(s.get("totalLength", 0)), int(s.get("completedLength", 0))
        path = result_path(s)
        name = Path(path).name if path else ""
        st = s.get("status")
        seeding = s.get("seeder") == "true" or (st == "active" and total and done >= total
                                                and s.get("bittorrent"))
        if st == "complete" or seeding:
            emit(progress=100, info=hsize(total) if total else "", path=path, **({"name": name} if name else {}))
            return gid
        if st == "error":
            raise Fail(s.get("errorMessage") or "errore aria2")
        if st == "removed":
            raise Stopped()
        kw = {}
        if name:
            kw["name"] = name
        if total:
            kw["progress"] = done / total * 100
            kw["info"] = f"{hsize(done)} / {hsize(total)} - {hsize(s.get('downloadSpeed', 0))}/s"
        elif s.get("bittorrent") or str(s.get("status")) == "waiting":
            kw["info"] = "in attesa / recupero metadati..." if st == "active" else "in coda su aria2"
        if kw:
            emit(**kw)
        time.sleep(1)


def run(args):
    aria = Aria(args.rpc, args.secret)
    gid = make_gid(args.id)
    try:
        aria.call("getVersion")
    except urllib.error.URLError:
        raise Fail("aria2 non raggiungibile")
    except RuntimeError as e:
        raise Fail(str(e))

    # già presente (riavvio / riprova)? Mi riaggancio, a meno che sia fallito o rimosso
    try:
        old = aria.call("tellStatus", gid, ["status"])
        if old.get("status") in ("error", "removed"):
            aria.call("removeDownloadResult", gid)
            raise RuntimeError("da riaggiungere")
    except RuntimeError:
        try:
            add(aria, args.source, args.out, gid)
        except Exception as e:
            raise Fail(str(e))

    def on_term(*_):
        raise Stopped()
    signal.signal(signal.SIGTERM, on_term)
    try:
        follow(aria, gid)
    except Stopped:
        for m in ("forceRemove", "removeDownloadResult"):
            try:
                aria.call(m, gid)
            except Exception:
                pass
        return 1
    return 0


def main():
    global EVENTS
    ap = argparse.ArgumentParser()
    ap.add_argument("source", help="link, magnet o file .torrent")
    ap.add_argument("-o", "--out", default="", help="cartella di destinazione (vista da aria2)")
    ap.add_argument("--id", default=None, help="identificativo del download (gid fisso)")
    ap.add_argument("--rpc", default=os.environ.get("ARIA_RPC", "http://127.0.0.1:6800/jsonrpc"))
    ap.add_argument("--secret", default=os.environ.get("ARIA_SECRET", ""))
    ap.add_argument("--events", action="store_true", help="output JSON per il gestore web (app.py)")
    args = ap.parse_args()
    EVENTS = args.events
    try:
        sys.exit(run(args))
    except Fail as e:
        msg = str(e)
    except Exception as e:
        msg = str(e) or e.__class__.__name__
    if EVENTS:
        emit(error=msg)
    else:
        print(f"errore: {msg}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
