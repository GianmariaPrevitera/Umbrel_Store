#!/usr/bin/env python3
"""
mori_music_stdlib.py - flusso Spotify (spotidown.app) e Apple Music (aplmate.com)
di Mori in un unico file, SOLO libreria standard (nessun pip install).

Uso: python mori_music_stdlib.py <url> [-o cartella] [--cover] [--list]
"""
import argparse
import base64
import http.cookiejar
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/116.0.0.0 Mobile Safari/537.36")
MAX_ATTEMPTS = 3
QUIET = False  # True quando l'elenco si aggiorna sul posto (terminale)
TIMEOUT = 30


# ---------------------------------------------------------------- HTTP
class Http:
    """Sessione con cookie automatici (sostituisce requests.Session)."""

    def __init__(self, base, extra_headers=None):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.headers = {"User-Agent": UA, "Origin": base, "Referer": base + "/",
                        "X-Requested-With": "XMLHttpRequest"}
        self.headers.update(extra_headers or {})

    def open(self, url, data=None, headers=None):
        if isinstance(data, dict):
            data = urllib.parse.urlencode(data).encode()
        h = {**self.headers, **(headers or {})}
        if data is not None:
            h.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
        req = urllib.request.Request(url, data=data, headers=h)
        return self.opener.open(req, timeout=TIMEOUT)

    def text(self, url, data=None, headers=None):
        try:
            with self.open(url, data, headers) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code} da {urllib.parse.urlparse(url).netloc}")

    def json(self, url, data=None, headers=None):
        t = self.text(url, data, headers).strip()
        if t.startswith("<"):
            raise RuntimeError("Il server ha risposto con una pagina HTML "
                               "(bloccato o rate-limited).")
        try:
            return json.loads(t)
        except ValueError:
            raise RuntimeError("Risposta del server non valida.")


# ---------------------------------------------------------------- HTML
class Page(HTMLParser):
    """Estrae form, link e primi h3/p/img (sostituisce BeautifulSoup)."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms, self.links = [], []
        self.h3 = self.p = self.hover = self.img = None
        self._form = self._a = self._cap = None
        self._buf = ""
        self.feed(html or "")

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "form":
            self._form = {"name": a.get("name"), "inputs": {}}
        elif tag == "input" and self._form is not None and a.get("name"):
            self._form["inputs"][a["name"]] = a.get("value") or ""
        elif tag == "a":
            self._a = {"href": a.get("href") or "", "cls": cls, "text": ""}
        elif tag == "img" and self.img is None:
            self.img = a.get("src")
        if self._cap is None:
            if "hover-underline" in cls and self.hover is None:
                self._cap, self._buf = (tag, "hover"), ""
            elif tag in ("h3", "p") and getattr(self, tag) is None:
                self._cap, self._buf = (tag, tag), ""

    def handle_data(self, data):
        if self._a is not None:
            self._a["text"] += data
        if self._cap is not None:
            self._buf += data

    def handle_endtag(self, tag):
        if tag == "form" and self._form is not None:
            self.forms.append(self._form)
            self._form = None
        elif tag == "a" and self._a is not None:
            self._a["text"] = self._a["text"].strip()
            self.links.append(self._a)
            self._a = None
        if self._cap and self._cap[0] == tag:
            setattr(self, self._cap[1], self._buf.strip())
            self._cap = None


def track_meta(form):
    """Decodifica l'input base64 'data' (nome/artista)."""
    v = form["inputs"].get("data")
    if not v:
        return {}
    try:
        return json.loads(base64.b64decode(v + "=" * (-len(v) % 4)))
    except Exception:
        return {}


def track_info(form, fallback):
    m = track_meta(form)
    return {"name": m.get("name") or m.get("title") or fallback,
            "artist": m.get("artist") or m.get("singer") or "",
            "album": m.get("album") or "",
            "number": next((int(m[k]) for k in ("track_number", "trackNumber", "track_no",
                                                  "number", "position", "index")
                            if str(m.get(k, "")).isdigit()), 0)}


def build_info(url, page_title, page_artist, forms, display_title):
    """Struttura artista/album/tracce usata per creare le cartelle."""
    # La pagina mostra "ARTISTA · ANNO - Album": tengo solo l'artista (l'anno non entra nelle cartelle)
    parts = re.split(r"\s*[\u00b7\u2022]\s*", page_artist or "", maxsplit=1)
    page_artist = parts[0].strip()
    ym = re.search(r"\b(19|20)\d{2}\b", parts[1]) if len(parts) > 1 else None
    year = ym.group(0) if ym else ""
    tracks = []
    for f in forms:
        t = track_info(f, page_title)
        t["payload"] = f["inputs"]
        tracks.append(t)
    if len(tracks) > 1:
        if "/playlist/" in url:
            artist, album = "Playlist", page_title
        else:
            artist = page_artist or tracks[0]["artist"] or "Artista sconosciuto"
            album = page_title
    else:
        artist = tracks[0]["artist"] or page_artist or "Artista sconosciuto"
        album = tracks[0]["album"] or "Singoli"
    return {"title": display_title, "artist": artist, "album": album, "year": year, "tracks": tracks}


def is_cover(href, text):
    return "cover" in text.lower() or "cover" in href


def cap_case(s):
    """LINKIN PARK -> Linkin Park. Cambia solo i nomi tutti MAIUSCOLI;
    gli altri (deadmau5, twenty one pilots, AC/DC...) restano come sono."""
    if s != s.upper():
        return s
    return re.sub(r"[^\s/\-]+", lambda m: m.group(0)[:1].upper() + m.group(0)[1:].lower(), s)


def itunes_meta(url, name, artist, album=""):
    """(numero traccia, anno) reali tramite iTunes API (solo singoli brani)."""
    def get(u):
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace")).get("results", [])

    def out(r):
        return int(r.get("trackNumber") or 0), (r.get("releaseDate") or "")[:4]

    norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())
    m = re.search(r"[?&]i=(\d+)", url)  # Apple Music: id del brano nell'URL
    try:
        if m:
            res = get(f"https://itunes.apple.com/lookup?id={m.group(1)}")
            if res and res[0].get("trackNumber"):
                return out(res[0])
        term = urllib.parse.quote(f"{artist} {name}")
        cands = [r for r in get(f"https://itunes.apple.com/search?term={term}&entity=song&limit=25")
                 if r.get("trackNumber") and norm(r.get("trackName", "")) == norm(name)
                 and (not artist or norm(artist) in norm(r.get("artistName", "")))]
        if album:  # preferisci l'album corrispondente
            same = [r for r in cands if norm(album) in norm(r.get("collectionName", ""))]
            cands = same or cands
        if cands:
            return out(cands[0])
    except Exception:
        pass
    return 0, ""


def itunes_album_year(artist, album):
    """Anno di uscita di un album tramite iTunes API (se la pagina non lo indica)."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())
    try:
        term = urllib.parse.quote(f"{artist} {album}")
        req = urllib.request.Request(
            f"https://itunes.apple.com/search?term={term}&entity=album&limit=10",
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            for x in json.loads(r.read().decode("utf-8", "replace")).get("results", []):
                if (norm(album) == norm(x.get("collectionName", ""))
                        and norm(artist) in norm(x.get("artistName", ""))):
                    return (x.get("releaseDate") or "")[:4]
    except Exception:
        pass
    return ""


def clean_title(n):
    """Toglie (feat. ...), [..] e '- Remastered 2011' dal titolo, per il confronto."""
    n = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", n)
    return re.sub(r"\s+-\s+.*$", "", n).strip() or n


def fetch_lyrics(artist, name, album=""):
    """Testo (non sincronizzato) da LRCLIB; stringa vuota se non trovato."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())
    title = clean_title(name)
    first = re.split(r"\s*(?:,|&|feat\.?|ft\.?|;)\s*", artist or "", maxsplit=1, flags=re.I)[0]

    def call(path, params):
        qs = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"https://lrclib.net/api/{path}?{qs}",
                                     headers={"User-Agent": "MusicDownload/1.0"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def text(x):
        if x.get("instrumental"):
            return ""
        t = x.get("plainLyrics") or ""
        if not t and x.get("syncedLyrics"):  # solo sincronizzato: tolgo i timestamp
            t = "\n".join(re.sub(r"^\[[^\]]*\]\s?", "", l) for l in x["syncedLyrics"].splitlines())
        return t.strip()

    attempts = [("get", {"track_name": title, "artist_name": first, "album_name": album}),
                ("search", {"track_name": title, "artist_name": first}),
                ("search", {"q": f"{first} {title}"})]
    for path, params in attempts:
        try:
            res = call(path, {k: v for k, v in params.items() if v})
        except Exception:
            continue
        res = [res] if isinstance(res, dict) else res
        res = [x for x in res if text(x)
               and norm(clean_title(x.get("trackName", ""))) == norm(title)
               and (not first or norm(first) in norm(x.get("artistName", "")))]
        if album:  # preferisci l'album corrispondente
            res = [x for x in res if norm(album) in norm(x.get("albumName", ""))] or res
        if res:
            return text(res[0])
    return ""


def _ss_dec(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _ss_enc(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def split_id3(data):
    """MP3 -> (frame ID3v2.3/2.4 esistenti [(id, payload)], audio puro). Toglie anche ID3v1."""
    frames, audio = [], data
    if data[:3] == b"ID3" and data[3] in (3, 4):
        ver, flags = data[3], data[5]
        size = _ss_dec(data[6:10])
        body, audio = data[10:10 + size], data[10 + size:]
        if ver == 4 and flags & 0x10:  # footer
            audio = audio[10:]
        if ver == 3 and flags & 0x80:  # unsynchronisation a livello di tag
            body = body.replace(b"\xff\x00", b"\xff")
        if flags & 0x40 and len(body) >= 4:  # header esteso
            body = body[(4 + int.from_bytes(body[:4], "big")) if ver == 3 else _ss_dec(body[:4]):]
        pos = 0
        while pos + 10 <= len(body) and re.fullmatch(rb"[A-Z0-9]{4}", body[pos:pos + 4]):
            n = int.from_bytes(body[pos + 4:pos + 8], "big") if ver == 3 else _ss_dec(body[pos + 4:pos + 8])
            if body[pos + 8:pos + 10] == b"\x00\x00":  # scarto frame con flag (compressi/cifrati)
                frames.append((body[pos:pos + 4], body[pos + 10:pos + 10 + n]))
            pos += 10 + n
    elif data[:3] == b"ID3":  # altra versione: ignoro il vecchio tag
        audio = data[10 + _ss_dec(data[6:10]):]
    if audio[-128:-125] == b"TAG":  # ID3v1
        audio = audio[:-128]
    return frames, audio


def text_frame(t):
    return b"\x03" + t.encode("utf-8")  # UTF-8 (ID3v2.4)


def main_artist(full, album_artist=""):
    """Artista principale: l'artista dell'album se compare in 'full', altrimenti il primo
    dell'elenco ('A & B', 'A, B', 'A feat. B')."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())
    if album_artist and norm(album_artist) and norm(album_artist) in norm(full):
        return album_artist
    first = re.split(r"\s*(?:,|;|&|\bfeat\.?|\bft\.?|\bwith\b)\s*", full or "", maxsplit=1, flags=re.I)[0]
    return first.strip() or full


def is_comment_txxx(fid, payload):
    """TXXX con descrizione 'comment' (alcuni programmi salvano così il commento)."""
    if fid != b"TXXX" or not payload:
        return False
    try:
        enc, rest = payload[0], payload[1:]
        if enc in (1, 2):
            desc = rest.split(b"\x00\x00", 1)[0] + (b"\x00" if len(rest.split(b"\x00\x00", 1)[0]) % 2 else b"")
            return desc.decode("utf-16" if enc == 1 else "utf-16-be").strip("\x00").lower() in ("comment", "comments")
        return rest.split(b"\x00", 1)[0].decode("utf-8", "ignore").lower() in ("comment", "comments")
    except Exception:
        return False


def tag_mp3(path, number, total, year, lyrics="", disc=0, discs=1, artist="", artist_sort="",
            title="", album="", album_artist=""):
    """Riscrive il tag ID3v2.4 dell'MP3 in puro Python (niente ffmpeg): aggiunge numero traccia,
    disco, anno, testo, artista principale e 'ordina come'; toglie il commento. Audio intatto."""
    new = {}
    if title:
        new[b"TIT2"] = text_frame(title)
    if artist:
        new[b"TPE1"] = text_frame(artist)
        if artist_sort:
            new[b"TSOP"] = text_frame(artist_sort)  # "Ordina come" artista
    if album:
        new[b"TALB"] = text_frame(album)
    if album_artist:
        new[b"TPE2"] = text_frame(album_artist)
    if number:
        new[b"TRCK"] = text_frame(f"{number}/{total}" if total > 1 else str(number))
    if disc and discs > 1:
        new[b"TPOS"] = text_frame(f"{disc}/{discs}")
    if year:
        new[b"TDRC"] = text_frame(year)
    if lyrics:
        new[b"USLT"] = b"\x03eng\x00" + lyrics.replace("\r\n", "\n").encode("utf-8")
    drop = {b"COMM"} | set(new) | ({b"TYER", b"TDAT", b"TIME", b"TRDA"} if year else set())
    try:
        frames, audio = split_id3(path.read_bytes())
        body = b"".join(fid + _ss_enc(len(p)) + b"\x00\x00" + p
                        for fid, p in [f for f in frames if f[0] not in drop and not is_comment_txxx(*f)]
                        + list(new.items()))
        tmp = path.with_name(path.stem + ".tag.mp3")
        tmp.write_bytes(b"ID3\x04\x00\x00" + _ss_enc(len(body)) + body + audio)
        tmp.replace(path)
    except Exception as e:
        log(f"  tag non scritti: {e}")


def log(msg):
    if not QUIET:
        print(msg)


def emit(**kw):
    """Modalità --events: una riga JSON per evento (name, progress, info, path, note, error).
    È il formato letto da app.py, uguale per tutti i worker."""
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def rate_limited(e):
    m = str(e).lower()
    return "429" in m or "too fast" in m or "too many" in m or "wait" in m


def analyze_retry(svc, url, tries=6):
    """analyze() con attesa e nuovi tentativi quando il sito risponde 'troppo veloce' (429)."""
    for k in range(1, tries + 1):
        try:
            return svc.analyze(url)
        except Exception as e:
            if k == tries or not rate_limited(e):
                raise
            time.sleep(6 + 2 * k)


def apple_album_tracks(url):
    """Album Apple Music -> elenco delle singole tracce (disco, numero, link) da iTunes.
    Ogni traccia viene poi scaricata come link singolo. None se non disponibile."""
    cc = (re.search(r"music\.apple\.com/([a-z]{2})/", url) or [0, "it"])[1]
    aid = re.search(r"/album/(?:[^/?]+/)?(\d+)", url)
    if not aid:
        return None
    try:
        req = urllib.request.Request(
            f"https://itunes.apple.com/lookup?id={aid.group(1)}&entity=song&limit=200&country={cc}",
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            res = json.loads(r.read().decode("utf-8", "replace")).get("results", [])
    except Exception:
        return None
    songs = sorted((x for x in res if x.get("wrapperType") == "track" and x.get("kind") == "song"
                    and x.get("trackViewUrl")),
                   key=lambda x: (x.get("discNumber", 1), x.get("trackNumber", 0)))
    col = next((x for x in res if x.get("wrapperType") == "collection"), {})
    if not songs:
        return None
    artist = col.get("artistName") or songs[0].get("artistName") or "Artista sconosciuto"
    album = col.get("collectionName") or songs[0].get("collectionName") or "Album"
    return {"title": f"{artist} - {album}", "artist": artist, "album": album, "official": True,
            "year": (col.get("releaseDate") or songs[0].get("releaseDate") or "")[:4],
            "discs": max(x.get("discCount", 1) for x in songs),
            "tracks": [{"name": x.get("trackName", ""), "artist": x.get("artistName", ""),
                        "album": album, "number": x.get("trackNumber", 0),
                        "disc": x.get("discNumber", 1), "url": x["trackViewUrl"], "payload": None}
                       for x in songs]}


def track_meta_from_song(sg, cc):
    """Dati ufficiali di un brano iTunes (con artista dell'album dalla collezione)."""
    col = {}
    try:
        if sg.get("collectionId"):
            col = next((x for x in itunes_json(f"lookup?id={sg['collectionId']}&country={cc}")
                        if x.get("wrapperType") == "collection"), {})
    except Exception:
        pass
    discs = sg.get("discCount", 1)
    return {"name": sg.get("trackName", ""), "artist": sg.get("artistName", ""),
            "album": sg.get("collectionName") or col.get("collectionName") or "",
            "album_artist": col.get("artistName") or sg.get("collectionArtistName")
            or sg.get("artistName", ""),
            "number": sg.get("trackNumber", 0), "disc": sg.get("discNumber", 1), "discs": discs,
            "total": sg.get("trackCount", 0) if discs == 1 else 0,
            "year": (sg.get("releaseDate") or "")[:4]}


def apple_track_meta(url):
    """Brano singolo Apple Music (link con ?i=): dati ufficiali da iTunes. None se non disponibili."""
    cc = (re.search(r"music\.apple\.com/([a-z]{2})/", url) or [0, "it"])[1]
    tid = re.search(r"[?&]i=(\d+)", url)
    if not tid:
        return None
    try:
        sg = next((x for x in itunes_json(f"lookup?id={tid.group(1)}&country={cc}")
                   if x.get("wrapperType") == "track"), None)
    except Exception:
        return None
    return track_meta_from_song(sg, cc) if sg else None


def itunes_json(path_qs):
    req = urllib.request.Request("https://itunes.apple.com/" + path_qs, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace")).get("results", [])


def apply_track_meta(info, meta):
    """Applica i dati ufficiali (iTunes) di un brano singolo a info."""
    t0 = info["tracks"][0]
    t0.update(name=meta["name"] or t0["name"], artist=meta["artist"], album=meta["album"],
              number=meta["number"], disc=meta["disc"], total=meta["total"])
    info.update(artist=meta["album_artist"], album=meta["album"] or info["album"],
                year=meta["year"] or info["year"], discs=meta["discs"], official=True,
                title=f"{meta['artist']} - {t0['name']}")


def spotify_official(info, url):
    """Spotify: cerca su iTunes il brano/album corrispondente e, se lo trova con sicurezza,
    usa nomi e numerazione ufficiali. Le playlist restano come sono."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())
    cl = lambda x: norm(clean_title(x))
    tracks = info["tracks"]
    first = main_artist(info["artist"])
    try:
        if len(tracks) == 1:
            t = tracks[0]
            term = urllib.parse.quote(f"{first} {t['name']}")
            res = [r for r in itunes_json(f"search?term={term}&entity=song&limit=25&country=it")
                   if r.get("trackName") and norm(first) in norm(r.get("artistName", ""))]
            c = [r for r in res if norm(r["trackName"]) == norm(t["name"])] or \
                [r for r in res if cl(r["trackName"]) == cl(t["name"])]
            if info["album"] != "Singoli":
                same = [r for r in c if cl(info["album"]) in cl(r.get("collectionName", ""))]
                c = same or c
            if c:
                apply_track_meta(info, track_meta_from_song(c[0], "it"))
        elif "/playlist/" not in url:
            term = urllib.parse.quote(f"{first} {info['album']}")
            albs = [r for r in itunes_json(f"search?term={term}&entity=album&limit=15&country=it")
                    if (norm(r.get("collectionName", "")) == norm(info["album"])
                        or cl(r.get("collectionName", "")) == cl(info["album"]))
                    and norm(first) in norm(r.get("artistName", ""))]
            albs.sort(key=lambda r: abs(r.get("trackCount", 0) - len(tracks)))
            if not albs:
                return info
            res = itunes_json(f"lookup?id={albs[0]['collectionId']}&entity=song&limit=200&country=it")
            songs = sorted((x for x in res if x.get("wrapperType") == "track" and x.get("kind") == "song"),
                           key=lambda x: (x.get("discNumber", 1), x.get("trackNumber", 0)))
            col = next((x for x in res if x.get("wrapperType") == "collection"), albs[0])
            pool, pairs = list(songs), []
            for t in tracks:
                sg = next((x for x in pool if norm(x.get("trackName", "")) == norm(t["name"])), None) \
                    or next((x for x in pool if cl(x.get("trackName", "")) == cl(t["name"])), None)
                if sg:
                    pool.remove(sg)
                    pairs.append((t, sg))
            if len(pairs) < 0.8 * len(tracks):  # edizione diversa: non rischio
                return info
            for t, sg in pairs:
                t.update(name=sg["trackName"], artist=sg.get("artistName", t["artist"]),
                         album=col.get("collectionName", ""), number=sg.get("trackNumber", 0),
                         disc=sg.get("discNumber", 1))
            info.update(artist=col.get("artistName") or info["artist"],
                        album=col.get("collectionName") or info["album"],
                        year=(col.get("releaseDate") or "")[:4] or info["year"],
                        discs=max(x.get("discCount", 1) for x in songs), official=True)
    except Exception:
        pass
    return info


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|]+', "_", s).strip() or "track"


# ---------------------------------------------------------------- Spotify
class SpotiDown:
    def __init__(self):
        self.h = Http("https://spotidown.app")

    def analyze(self, url):
        if re.search(r"spotify\.com/s/", url, re.I):  # link corto
            with self.h.open(url, headers={"User-Agent": "WhatsApp/2.21.19.21 A"}) as r:
                body = r.read().decode("utf-8", "replace")
                m = re.search(r'<meta property="og:url" content="([^"]+)"', body)
                url = m.group(1) if m else r.geturl()

        home = Page(self.h.text(self.h.base + "/"))
        base_data = {}
        for f in home.forms:
            if f["name"] == "spotifyurl":
                base_data = {k: v for k, v in f["inputs"].items() if k != "url"}

        res = self.h.json(self.h.base + "/action",
                          {**base_data, "url": url, "g-recaptcha-response": "dummy_token"})
        if res.get("error"):
            raise RuntimeError(res.get("message") or "Errore Spotify")

        page = Page(res.get("data") or res.get("html"))
        forms = [f for f in page.forms if f["name"] == "submitspurl"]
        if not forms:
            raise RuntimeError("Nessuna traccia trovata.")

        title = page.h3 or "Spotify Track"
        display = f"{page.p} - {title}" if page.p else title
        return build_info(url, title, page.p, forms, display)

    def resolve(self, payload, want_cover=False):
        last_err = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt > 1:
                log(f"  retry {attempt}/{MAX_ATTEMPTS}...")
                time.sleep(1.5 * attempt)
                try:  # rinfresca i cookie
                    self.h.text(self.h.base + "/action",
                                {"url": payload.get("base", "https://open.spotify.com"),
                                 "g-recaptcha-response": "dummy_token"})
                except Exception:
                    pass
            try:
                res = self.h.json(self.h.base + "/action/track", payload)
                if res.get("error") and res.get("message"):
                    last_err = RuntimeError(res["message"])
                    continue
                for a in Page(res.get("data") or res.get("html")).links:
                    href, text = a["href"], a["text"]
                    if (href.startswith("http") and "premium.html" not in href
                            and "ko-fi.com" not in href
                            and text != "Download Another Song"):
                        if is_cover(href, text) and not want_cover:
                            continue
                        return href
            except Exception as e:
                last_err = e
                if rate_limited(e):
                    time.sleep(6)
        raise last_err or RuntimeError("Impossibile risolvere il link SpotiDown")


# ---------------------------------------------------------------- Apple Music
class Aplmate:
    def __init__(self):
        self.h = Http("https://aplmate.com",
                      {"Accept": "application/json, text/javascript, */*; q=0.01"})

    def analyze(self, url):
        self.h.text(self.h.base + "/", headers={"Accept": "text/html"})
        ver = self.h.json(self.h.base + "/action/userverify", {"url": url})
        token = ver.get("token") if ver.get("success") else None
        if not token:
            raise RuntimeError(ver.get("message") or "Verifica fallita.")

        res = self.h.json(self.h.base + "/action",
                          {"url": url, "cf-turnstile-response": token})
        if res.get("error"):
            raise RuntimeError(res.get("message") or "Azione fallita.")

        page = Page(res.get("html"))
        forms = [f for f in page.forms if f["name"] == "submitapurl"]
        if not forms:
            raise RuntimeError("Nessuna traccia trovata.")

        title = page.hover or page.h3 or "Apple Music Content"
        display = f"{page.p} - {title}" if page.p else title
        return build_info(url, title, page.p, forms, display)

    def resolve(self, payload, want_cover=False):
        last_err = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt > 1:
                log(f"  retry {attempt}/{MAX_ATTEMPTS}...")
                time.sleep(1.5 * attempt)
            try:
                res = self.h.json(self.h.base + "/action/track", payload)
                html = res.get("data") if isinstance(res, dict) else res
                for a in Page(html if isinstance(html, str) else json.dumps(html)).links:
                    href, text = a["href"], a["text"]
                    if not ("/dl?token=" in href or "/mp3?token=" in href
                            or "abutton" in a["cls"].split()):
                        continue
                    if "ko-fi.com" in href or "premium.html" in href:
                        continue
                    if "another song" in text.lower():
                        continue
                    if is_cover(href, text) and not want_cover:
                        continue
                    return urllib.parse.urljoin(self.h.base, href)
            except Exception as e:
                last_err = e
                if rate_limited(e):
                    time.sleep(6)
        raise last_err or RuntimeError("Impossibile risolvere il link Apple Music")


# ---------------------------------------------------------------- download
def download(h, url, dest):
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with h.open(url) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    tmp.rename(dest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("-o", "--out", default=".", help="cartella base (default: corrente)")
    ap.add_argument("--cover", action="store_true", help="scarica anche la cover")
    ap.add_argument("--list", action="store_true", help="solo elenco tracce")
    ap.add_argument("--events", action="store_true", help="output JSON per il gestore web (app.py)")
    args = ap.parse_args()
    ev = args.events

    if "spotify.com" in args.url:
        svc = SpotiDown()
    elif "music.apple.com" in args.url:
        svc = Aplmate()
    else:
        if ev:
            emit(error="URL non supportato (solo Spotify e Apple Music).")
            sys.exit(1)
        sys.exit("URL non supportato (solo Spotify e Apple Music).")

    info = None
    if isinstance(svc, Aplmate) and "/album/" in args.url and "?i=" not in args.url:
        info = apple_album_tracks(args.url)  # album -> link delle singole tracce
    info = info or svc.analyze(args.url)
    if isinstance(svc, Aplmate) and "?i=" in args.url and len(info["tracks"]) == 1:
        meta = apple_track_meta(args.url)  # brano singolo -> dati ufficiali iTunes
        if meta:
            apply_track_meta(info, meta)
    elif isinstance(svc, SpotiDown):
        info = spotify_official(info, args.url)  # nomi ufficiali iTunes, se trovati
    discs = info.get("discs", 1)

    def label(i, t):  # "[CD 2] 03. Titolo" (numero relativo al disco)
        pre = f"[CD {t['disc']}] " if discs > 1 else ""
        return f"{pre}{(t['number'] or i) if discs > 1 else i:02d}. {t['name']}"

    # In un terminale l'elenco si aggiorna sul posto: ✔ scaricata, ✗ fallita
    size = shutil.get_terminal_size((100, 30))
    live = (sys.stdout.isatty() and not args.list and not ev and len(info["tracks"]) + 3 < size.lines)
    global QUIET
    QUIET = live or ev
    marks, errs = {}, []
    ui = {"drawn": 0, "cur": 0, "frame": 0}
    lock = threading.Lock()
    stop = threading.Event()
    SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"  # animazione sulla traccia in corso

    def draw(final=False):
        with lock:
            rows = []
            for i, t in enumerate(info["tracks"], 1):
                base = label(i, t)
                mk = (" " + marks[i]) if i in marks else \
                    (" " + SPIN[ui["frame"] % len(SPIN)]) if i == ui["cur"] else ""
                if len(base) + len(mk) > size.columns - 1:
                    base = base[:size.columns - len(mk) - 2] + "…"
                rows.append(base + mk)
            out = (f"\033[{ui['drawn']}F" if ui["drawn"] else "") \
                + "".join("\033[2K" + r + "\n" for r in rows) + ("\033[J" if final else "")
            sys.stdout.write(out)
            sys.stdout.flush()
            ui["drawn"] = len(rows)

    def spin():
        while not stop.is_set():
            ui["frame"] += 1
            draw()
            stop.wait(0.1)

    if ev:
        emit(name=info["title"])
    for i, t in enumerate(info["tracks"], 1):
        if not live and not ev:
            print(label(i, t))
    if args.list:
        return

    # Struttura: <out>/<Artista>/<Album>[/CD n]/01-Nome canzone.mp3
    folder = Path(args.out) / safe_name(cap_case(info["artist"])) / safe_name(info["album"])
    folder.mkdir(parents=True, exist_ok=True)
    year = info["year"]
    if len(info["tracks"]) == 1 and not info.get("official"):
        t0 = info["tracks"][0]
        alb = "" if info["album"] == "Singoli" else info["album"]
        num, yr = itunes_meta(args.url, t0["name"], info["artist"], alb)
        t0["number"] = t0["number"] or num
        year = year or yr
    elif year == "" and "/playlist/" not in args.url:
        year = itunes_album_year(info["artist"], info["album"])
    width = max(2, len(str(len(info["tracks"]))))
    if live:
        sys.stdout.write("\033[?25l")  # nascondo il cursore durante l'animazione
        threading.Thread(target=spin, daemon=True).start()
    try:
        for i, t in enumerate(info["tracks"], 1):
            if live:
                ui["cur"] = i
                draw()
            elif ev:
                emit(progress=(i - 1) / len(info["tracks"]) * 100,
                     info=f"traccia {i}/{len(info['tracks'])}: {t['name']}")
            else:
                print(f"[{i}/{len(info['tracks'])}] {t['name']}")
            try:
                if t.get("url"):  # traccia di un album Apple: analizzo il suo link singolo
                    if i > 1:
                        time.sleep(6)  # il sito accetta una richiesta ogni ~5 secondi
                    t["payload"] = analyze_retry(svc, t["url"])["tracks"][0]["payload"]
                link = svc.resolve(t["payload"], args.cover)
                disc = t.get("disc", 0) if discs > 1 else 0
                num = t["number"] or i
                sub = folder / f"CD {disc}" if disc else folder  # una cartella per disco
                sub.mkdir(parents=True, exist_ok=True)
                dest = sub / f"{num:0{width}d}-{safe_name(t['name'])}.mp3"
                total = t.get("total") or (sum(1 for x in info["tracks"] if x.get("disc", 0) == disc)
                                           if disc else len(info["tracks"]))
                download(svc.h, link, dest)
                lyr = fetch_lyrics(t["artist"] or info["artist"], t["name"], t["album"] or info["album"])
                full = t["artist"] or info["artist"]
                ref = info["artist"] if (len(info["tracks"]) > 1 and "/playlist/" not in args.url
                                         or info.get("official")) else ""
                main = main_artist(full, ref)
                tag_mp3(dest, num, total, year, lyr, disc, discs,
                        main if main != full else "", full if main != full else "",
                        *((t["name"], info["album"], info["artist"]) if info.get("official") else ()))
                marks[i] = "✔"
            except Exception as e:
                marks[i] = "✗"
                errs.append(f"errore: {label(i, t)}: {e}")
                if not live and not ev:
                    print(f"  errore: {e}")
            if live:
                ui["cur"] = 0
                draw()  # aggiorna subito il segno ✔/✗
            elif ev:
                emit(progress=i / len(info["tracks"]) * 100)
            else:
                print(f"{label(i, t)} {marks[i]}")
    finally:
        if live:
            stop.set()
            time.sleep(0.15)
            sys.stdout.write("\033[?25h")
            ui["cur"] = 0
            draw(final=True)
    if ev:
        n_ok = sum(1 for m in marks.values() if m == "✔")
        if errs:
            note = f"{len(errs)} tracce non scaricate: {errs[-1].split(': ', 2)[-1]}"
            if n_ok:
                emit(path=str(folder), note=note)
            else:
                emit(error=note)
                sys.exit(1)
        else:
            emit(path=str(folder))
        return
    for e in errs if live else ():
        print(e)
    print(f"Salvato in: {folder}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        if "--events" in sys.argv:
            emit(error=str(e) or e.__class__.__name__)
            sys.exit(1)
        raise
