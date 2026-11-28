#!/usr/bin/env python3
"""
M3uDownload.py - converte una playlist .m3u / .m3u8 (HLS) in mp4 con ffmpeg.
SOLO libreria standard + ffmpeg/ffprobe.

Uso: python M3uDownload.py <link o file .m3u> [-o cartella] [--name nome] [--events]

- Playlist "master": video alla massima risoluzione, audio e sottotitoli italiano/inglese.
- Playlist semplice (senza risoluzioni): copia diretta del flusso.
- Sono ammessi solo indirizzi http/https (ffmpeg non può leggere file locali dalla playlist).
- Con --events stampa una riga JSON per evento (name, progress, info, path, note, error).
"""
import argparse
import collections
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

WL = "http,https,tcp,tls,crypto"  # protocolli consentiti a ffmpeg
UA = "Mozilla/5.0"
EVENTS = False


def emit(**kw):
    if EVENTS:
        print(json.dumps(kw, ensure_ascii=False), flush=True)


class Fail(Exception):
    pass


def safe_name(n):
    n = os.path.basename(str(n).replace("\\", "/"))
    n = re.sub(r"\.m3u8?$", "", n, flags=re.I)
    n = re.sub(r'[\x00-\x1f<>:"|?*]', "_", n).strip(" .")
    return (n or "video")[:150]


def is_http(u):
    return bool(u) and re.match(r"^https?://", u, re.I) is not None


def hsize(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def hms(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02d}:{sec % 60:02d}"


def load_playlist(src):
    """Testo della playlist (da link o da file) e indirizzo base per i percorsi relativi."""
    if is_http(src):
        req = urllib.request.Request(src, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(3 * 1024 * 1024 + 1)
        if len(data) > 3 * 1024 * 1024:
            raise Fail("Playlist troppo grande")
        return data.decode("utf-8", "replace"), src
    data = Path(src).read_bytes()[:3 * 1024 * 1024]
    return data.decode("utf-8", "replace"), ""


def parse_playlist(text):
    """Sceglie video (massima risoluzione), audio e sottotitoli it/en da una playlist master."""
    lines = [l.strip() for l in text.splitlines()]
    best = None
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"RESOLUTION=(\d+)x(\d+)", l)
            if not m:
                continue
            url = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
            if not url:
                continue
            key = (int(m.group(1)), int(m.group(2)))
            if best is None or key > best[0]:
                best = (key, url)

    def media(kind, lang):
        for l in lines:
            if ("TYPE=" + kind) in l and lang in l.lower():
                m = re.search(r'URI="([^"]*)"', l)
                if m and m.group(1):
                    return m.group(1)
        return None

    return {"video": best[1] if best else None,
            "audio_it": media("AUDIO", "italian"), "audio_en": media("AUDIO", "english"),
            "subs_it": media("SUBTITLES", "italian"), "subs_en": media("SUBTITLES", "english")}


def build_cmd(p, tmp):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-nostats",
           "-progress", "pipe:1"]
    inputs = [p["video"]]
    maps, codecs = ["-map", "0:v:0"], ["-c:v", "copy"]
    idx, ai, si = 1, 0, 0

    if p["audio_it"]:
        inputs.append(p["audio_it"])
        maps += ["-map", f"{idx}:a:0"]
        idx += 1
    else:
        maps += ["-map", "0:a:0?"]
    maps += [f"-metadata:s:a:{ai}", "language=ita", f"-metadata:s:a:{ai}", "title=Italiano"]
    codecs += [f"-c:a:{ai}", "copy"]
    ai += 1

    if p["audio_en"]:
        inputs.append(p["audio_en"])
        maps += ["-map", f"{idx}:a:0", f"-metadata:s:a:{ai}", "language=eng",
                 f"-metadata:s:a:{ai}", "title=English"]
        codecs += [f"-c:a:{ai}", "copy"]
        idx += 1
        ai += 1

    for url, lang, title in ((p["subs_it"], "ita", "Italiano"), (p["subs_en"], "eng", "English")):
        if not url:
            continue
        inputs.append(url)
        maps += ["-map", str(idx), f"-metadata:s:s:{si}", "language=" + lang,
                 f"-metadata:s:s:{si}", "title=" + title]
        codecs += [f"-c:s:{si}", "mov_text"]
        idx += 1
        si += 1

    for u in inputs:
        cmd += ["-protocol_whitelist", WL, "-i", u]
    return cmd + maps + codecs + ["-movflags", "+faststart", "-f", "mp4", tmp]


def probe_duration(url):
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", WL,
                            "-show_entries", "format=duration", "-of",
                            "default=noprint_wrappers=1:nokey=1", url],
                           capture_output=True, text=True, timeout=90)
        return int(float(r.stdout.strip().splitlines()[0]))
    except Exception:
        return 0


def run(args):
    text, base = load_playlist(args.source)
    if "#EXTM3U" not in text:
        raise Fail("Non sembra una playlist .m3u")
    p = parse_playlist(text)
    if p["video"]:
        p = {k: (urllib.parse.urljoin(base, v) if (v and base) else v) for k, v in p.items()}
    elif is_http(args.source):  # playlist semplice: copio il flusso così com'è
        p = {"video": args.source, "audio_it": None, "audio_en": None, "subs_it": None, "subs_en": None}
        p["_simple"] = True
    else:
        raise Fail("Nessuno stream video trovato")
    for k, u in p.items():
        if k != "_simple" and u and not is_http(u):
            raise Fail("Sono supportati solo indirizzi http/https")

    name = safe_name(args.name or (urllib.parse.unquote(Path(urllib.parse.urlparse(args.source).path).name)
                                   if is_http(args.source) else Path(args.source).name))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{name}.mp4"
    emit(name=out.name)
    if out.exists():
        emit(path=str(out), note="File già presente")
        return 0
    tmp = str(out) + ".part"

    duration = probe_duration(p["video"])
    if duration <= 0 and not p.get("_simple"):
        raise Fail("Durata video non valida")
    cmd = build_cmd({k: v for k, v in p.items() if k != "_simple"}, tmp)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    errbuf = collections.deque(maxlen=5)

    def drain():
        for l in proc.stderr:
            errbuf.append(l.strip())
    threading.Thread(target=drain, daemon=True).start()

    start = last_t = time.time()
    last_out = speed = 0.0
    size = 0
    try:
        for line in proc.stdout:
            m = re.match(r"total_size=(\d+)", line)
            if m:
                size = int(m.group(1))
            m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
            if not m:
                continue
            cur = int(m.group(1)) / 1000000.0
            now = time.time()
            if now - last_t >= 1:
                inst = (cur - last_out) / (now - last_t)
                speed = inst if speed == 0 else (speed * 8 + inst * 2) / 10
                last_t, last_out = now, cur
            if duration:
                eta = int(max(0.0, duration - cur) / speed) if speed > 0 else -1
                emit(progress=max(0, min(100, 100 * cur / duration)),
                     info=f"{hms(cur)} / {hms(duration)} - ETA {hms(eta) if eta >= 0 else 'N/D'}")
            else:
                emit(info=f"{hms(cur)} - {hsize(size)}")
    except BaseException:
        proc.terminate()
        raise
    rc = proc.wait()
    if rc == 0 and os.path.exists(tmp):
        os.replace(tmp, out)
        emit(progress=100, path=str(out), info=hsize(out.stat().st_size))
        return 0
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise Fail(errbuf[-1] if errbuf else "ffmpeg ha restituito un errore")


def main():
    global EVENTS
    ap = argparse.ArgumentParser()
    ap.add_argument("source", help="link o file .m3u/.m3u8")
    ap.add_argument("-o", "--out", default=".", help="cartella di destinazione")
    ap.add_argument("--name", default="", help="nome del file mp4 (senza estensione)")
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
