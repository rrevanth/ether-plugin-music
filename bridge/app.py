"""music-bridge: JioSaavn + YouTube Music (yt-dlp) audio for our Ether Music plugin.

LAN-only HTTP service. The plugin asks /resolve for one track (artist, album, title, number, duration); the bridge finds a
verified album on JioSaavn, then YouTube Music, picks the matching track and returns a stable stream URL on this service.
/stream/* proxies the audio with Range support, so Ether never needs the upstream CDN URL (which expires).
"""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import subprocess
import threading
import time
import unicodedata
import urllib.parse
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

PUBLIC_BASE = os.environ.get("BRIDGE_PUBLIC_BASE", "http://192.168.1.151:8765").rstrip("/")
ORDER = [s.strip() for s in os.environ.get("BRIDGE_ORDER", "saavn,yt").split(",") if s.strip()]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
SAAVN_API = "https://www.jiosaavn.com/api.php"

app = FastAPI(title="music-bridge")
http = httpx.Client(timeout=20, headers={"User-Agent": UA}, follow_redirects=True)
stream_http = httpx.Client(timeout=httpx.Timeout(30, read=60), headers={"User-Agent": UA}, follow_redirects=True)


# ---------------------------------------------------------------- small TTL cache
class TTL:
    def __init__(self, ttl: float, size: int = 4000):
        self.ttl, self.size, self.d, self.lock = ttl, size, {}, threading.Lock()

    def get(self, k):
        with self.lock:
            v = self.d.get(k)
            if v and v[0] > time.time():
                return v[1]
            self.d.pop(k, None)
            return None

    def put(self, k, v, ttl: float | None = None):
        with self.lock:
            if len(self.d) >= self.size:
                for key in list(self.d)[: self.size // 10]:
                    self.d.pop(key, None)
            self.d[k] = (time.time() + (ttl or self.ttl), v)
        return v


albums = TTL(6 * 3600)
streams = TTL(3 * 3600)


# ---------------------------------------------------------------- matching
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\((?:from|feat|ft|original motion picture|ost|telugu|hindi|tamil)[^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def sim(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b or (len(a) >= 4 and a in b) or (len(b) >= 4 and b in a):
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def artist_ok(want: str, got: str) -> bool:
    if not want or norm(want) in ("various artists", "various"):
        return True
    w = norm(want)
    g = norm(got)
    if not g:
        return False
    if w in g or g in w:
        return True
    toks = [t for t in w.split() if len(t) > 1]
    gtoks = g.split()
    # Spelling variants count ("Keeravani" vs "Keeravaani").
    def close(t):
        return t in g or any(difflib.SequenceMatcher(None, t, x).ratio() >= 0.8 for x in gtoks)
    return bool(toks) and sum(close(t) for t in toks) / len(toks) >= 0.6 or sim(w, g) >= 0.75


def pick_track(tracks: list[dict], title: str, number: int, duration: int) -> dict | None:
    best, best_score = None, 0.0
    for t in tracks:
        s = sim(title, t["title"])
        if number and t.get("number") == number:
            s += 0.35
        if duration and t.get("duration"):
            gap = abs(int(t["duration"]) - duration)
            s += 0.15 if gap <= 5 else (0 if gap <= 20 else -0.5)
        if s > best_score:
            best, best_score = t, s
    return best if best_score >= 0.75 else None


# ---------------------------------------------------------------- JioSaavn
def saavn_call(params: dict) -> Any:
    q = {"_format": "json", "_marker": "0", "ctx": "web6dot0", "api_version": "4", **params}
    r = http.get(SAAVN_API, params=q)
    r.raise_for_status()
    txt = r.text
    return json.loads(txt[txt.find("{"):] if "{" in txt and not txt.lstrip().startswith("[") else txt)


def saavn_decrypt(enc: str) -> str:
    """JioSaavn's media links are DES-ECB-obfuscated with the key every open-source client uses."""
    raw = base64.b64decode(enc)
    for extra in (["-provider", "legacy", "-provider", "default"], []):
        p = subprocess.run(["openssl", "enc", "-d", "-des-ecb", "-K", "3338333436353931", "-nosalt", *extra], input=raw, capture_output=True)
        if p.returncode == 0:
            return p.stdout.decode(errors="replace").strip()
    raise RuntimeError("could not decode the JioSaavn media link")


def saavn_album(artist: str, title: str, year: int) -> dict | None:
    key = f"saavn|{norm(artist)}|{norm(title)}|{year}"
    hit = albums.get(key)
    if hit is not None:
        return hit or None
    res = saavn_call({"__call": "search.getAlbumResults", "q": f"{title} {artist}".strip(), "p": "1", "n": "10"}).get("results") or []
    if not res and artist:
        res = saavn_call({"__call": "search.getAlbumResults", "q": title, "p": "1", "n": "10"}).get("results") or []
    best, best_score = None, 0.0
    for a in res:
        mi = a.get("more_info") or {}
        got_artist = " ".join(filter(None, [mi.get("music"), a.get("subtitle"), json.dumps(mi.get("artistMap") or {})[:400]]))
        if not artist_ok(artist, got_artist):
            continue
        s = sim(title, a.get("title") or "")
        if year and str(a.get("year") or "") == str(year):
            s += 0.1
        if s > best_score:
            best, best_score = a, s
    if not best or best_score < 0.8:
        albums.put(key, {}, 1800)
        return None
    full = saavn_call({"__call": "webapi.get", "token": best["perma_url"].rstrip("/").split("/")[-1], "type": "album"})
    tracks = []
    for i, s in enumerate(full.get("list") or [], 1):
        mi = s.get("more_info") or {}
        tracks.append({"id": s.get("id"), "title": s.get("title") or "", "number": i, "duration": int(mi.get("duration") or 0),
                       "hq": str(mi.get("320kbps")) == "true"})
    out = {"source": "saavn", "album": full.get("title"), "year": full.get("year"), "tracks": tracks}
    return albums.put(key, out)


def saavn_stream_url(song_id: str) -> tuple[str, str]:
    cached = streams.get(f"saavn|{song_id}")
    if cached:
        return cached
    d = saavn_call({"__call": "song.getDetails", "pids": song_id})
    song = d.get(song_id) or (d.get("songs") or [{}])[0] or {}
    enc = (song.get("more_info") or {}).get("encrypted_media_url") or song.get("encrypted_media_url")
    if not enc:
        raise HTTPException(404, "no media link")
    base = saavn_decrypt(enc)
    for br in ("_320", "_160", "_96"):
        u = base.replace("_96", br)
        try:
            if stream_http.head(u).status_code < 400:
                return streams.put(f"saavn|{song_id}", (u, "audio/mp4"))
        except httpx.HTTPError:
            continue
    raise HTTPException(502, "JioSaavn stream unavailable")


# ---------------------------------------------------------------- YouTube Music
_ytm = None


def ytm():
    global _ytm
    if _ytm is None:
        from ytmusicapi import YTMusic

        _ytm = YTMusic()
    return _ytm


def yt_album(artist: str, title: str, year: int) -> dict | None:
    key = f"yt|{norm(artist)}|{norm(title)}"
    hit = albums.get(key)
    if hit is not None:
        return hit or None
    best, best_score = None, 0.0
    for a in ytm().search(f"{artist} {title}".strip(), filter="albums", limit=10):
        got_artist = " ".join(x.get("name", "") for x in (a.get("artists") or []))
        if not artist_ok(artist, got_artist):
            continue
        s = sim(title, a.get("title") or "")
        if year and str(a.get("year") or "") == str(year):
            s += 0.1
        if s > best_score:
            best, best_score = a, s
    if not best or best_score < 0.8:
        albums.put(key, {}, 1800)
        return None
    full = ytm().get_album(best["browseId"])
    tracks = []
    for i, t in enumerate(full.get("tracks") or [], 1):
        if not t.get("videoId"):
            continue
        tracks.append({"id": t["videoId"], "title": t.get("title") or "", "number": int(t.get("trackNumber") or i),
                       "duration": int(t.get("duration_seconds") or 0)})
    out = {"source": "yt", "album": full.get("title"), "year": full.get("year"), "tracks": tracks}
    return albums.put(key, out)


def yt_stream_url(video_id: str) -> tuple[str, str, dict]:
    cached = streams.get(f"yt|{video_id}")
    if cached:
        return cached
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "format": "bestaudio[ext=m4a]/bestaudio", "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
    url = info.get("url")
    if not url:
        raise HTTPException(502, "yt-dlp found no audio")
    mime = "audio/mp4" if (info.get("ext") == "m4a") else "audio/webm"
    expire = re.search(r"[?&]expire=(\d+)", url)
    ttl = max(60, int(expire.group(1)) - int(time.time()) - 300) if expire else 3600
    return streams.put(f"yt|{video_id}", (url, mime, dict(info.get("http_headers") or {})), ttl)


# ---------------------------------------------------------------- routes
@app.get("/health")
def health():
    import yt_dlp

    return {"ok": True, "order": ORDER, "yt_dlp": yt_dlp.version.__version__}


@app.get("/resolve")
def resolve(artist: str = "", album: str = "", title: str = "", number: int = 0, duration: int = 0, year: int = 0,
            only: str = Query("", description="limit to one source: saavn or yt")):
    if not album or not title:
        raise HTTPException(400, "album and title are required")
    tried = []
    for src in ([only] if only else ORDER):
        try:
            alb = saavn_album(artist, album, year) if src == "saavn" else yt_album(artist, album, year) if src == "yt" else None
        except Exception as e:  # a source failing must not stop the next one
            tried.append(f"{src}: {type(e).__name__}")
            continue
        if not alb:
            tried.append(f"{src}: no verified album")
            continue
        t = pick_track(alb["tracks"], title, number, duration)
        if not t:
            tried.append(f"{src}: album found, no matching track")
            continue
        label = "JioSaavn · AAC 320" if src == "saavn" else "YouTube Music"
        mime = "audio/mp4" if src == "saavn" else "audio/mp4"
        return {"source": src, "label": label, "mime": mime, "durationSec": t.get("duration") or None,
                "url": f"{PUBLIC_BASE}/stream/{src}/{urllib.parse.quote(t['id'])}", "album": alb.get("album"), "track": t["title"]}
    return JSONResponse({"error": "not found", "tried": tried}, status_code=404)


def proxy(url: str, mime: str, request: Request, headers: dict | None = None):
    h = {k: v for k, v in (headers or {}).items() if k.lower() in ("user-agent", "accept-language", "referer", "origin")}
    if request.headers.get("range"):
        h["Range"] = request.headers["range"]
    req = stream_http.build_request(request.method if request.method == "HEAD" else "GET", url, headers=h)
    up = stream_http.send(req, stream=True)
    if up.status_code >= 400:
        up.close()
        raise HTTPException(502, f"upstream {up.status_code}")
    out_h = {"Content-Type": mime, "Accept-Ranges": "bytes"}
    for k in ("content-length", "content-range"):
        if k in up.headers:
            out_h[k.title()] = up.headers[k]
    if request.method == "HEAD":
        up.close()
        return Response(status_code=up.status_code, headers=out_h)

    def body():
        try:
            yield from up.iter_bytes(64 * 1024)
        finally:
            up.close()

    return StreamingResponse(body(), status_code=up.status_code, headers=out_h)


@app.api_route("/stream/saavn/{song_id}", methods=["GET", "HEAD"])
def stream_saavn(song_id: str, request: Request):
    url, mime = saavn_stream_url(song_id)
    return proxy(url, mime, request)


@app.api_route("/stream/yt/{video_id}", methods=["GET", "HEAD"])
def stream_yt(video_id: str, request: Request):
    url, mime, headers = yt_stream_url(video_id)
    return proxy(url, mime, request, headers)
