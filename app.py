#!/usr/bin/env python3
"""
hianime relay — Flask.
supports sub/dub, server selection, clean quality labels, subtitle proxy.
run: python app.py
"""
import base64, re, time, json, os, hashlib, html, threading
from urllib.parse import urljoin, quote, urlparse, unquote
from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
from curl_cffi import requests as creq
from bs4 import BeautifulSoup

BASE = "https://hianime.fm"
REST = BASE + "/api/theme/"
OBF_KEY = "otaku-embed-v1"

app = Flask(__name__)
CORS(app)

def fresh_session():
    s = creq.Session(impersonate="chrome124")
    s.headers.update({
        "Referer": BASE + "/",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
    })
    return s

_cache = {}
def cget(k):
    v = _cache.get(k)
    if v and v["exp"] > time.time():
        return v["val"]
    return None
def cset(k, val, ttl=600):
    _cache[k] = {"val": val, "exp": time.time() + ttl}

def b64(s):   return base64.b64encode(s.encode("utf-8")).decode()
def unb64(s):
    pad = "=" * (-len(s) % 4)
    return base64.b64decode(s + pad).decode("utf-8", errors="ignore")

EDGE_HOSTS_CACHE = []

def robust_get(url, referer=None, timeout=12, retries=3, stream=False):
    backoffs = [0.5, 1.5, 3.0]
    headers = {"Referer": referer or (BASE + "/")}
    last_err = None
    for attempt in range(retries):
        try:
            s = fresh_session()
            r = s.get(url, headers=headers, timeout=timeout, stream=stream)
            if r.status_code == 200:
                return r
            last_err = f"status {r.status_code}"
        except Exception as e:
            last_err = str(e)
        if attempt < retries - 1:
            time.sleep(backoffs[min(attempt, len(backoffs) - 1)])
    raise RuntimeError(f"robust_get failed for {url[:80]}: {last_err}")

def xor_key(s, key=OBF_KEY):
    out = []
    klen = len(key)
    for i, ch in enumerate(s):
        out.append(chr(ord(ch) ^ ord(key[i % klen])))
    return "".join(out)

def deobfuscate(blob):
    raw = base64.b64decode(blob + "=" * (-len(blob) % 4)).decode("latin-1")
    xored = xor_key(raw)
    escaped = "".join(c if ord(c) < 0x80 else f"%{ord(c):02X}" for c in xored)
    text = unquote(escaped, encoding="utf-8")
    return json.loads(text)

def search(q):
    r = robust_get(f"{BASE}/search?keyword={quote(q)}")
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for card in soup.select("div.film_list-wrap .flw-item, div.flw-item"):
        a = card.select_one("a.film-poster") or card.select_one("a[href*='watch']")
        name = card.select_one("h3.film-name a") or card.select_one(".film-name a")
        if a and name:
            img = card.select_one("img")
            poster = (img.get("data-src") or img.get("src")) if img else None
            out.append({"title": name.get_text(strip=True), "href": a.get("href"),
                        "poster": poster})
    if not out:
        for a in soup.select("a[href*='watch']"):
            t = a.get_text(strip=True)
            if t:
                out.append({"title": t, "href": a.get("href")})
    return out

def episodes(anime_id):
    key = "eps:" + anime_id
    hit = cget(key)
    if hit:
        return hit
    r = robust_get(f"{REST}episode/list/{anime_id}")
    soup = BeautifulSoup(r.json().get("html", ""), "html.parser")
    eps = []
    for a in soup.select("a.ep-item, .ep-item, [data-number], a[href*='?ep=']"):
        n = a.get("data-number"); eid = a.get("data-id"); href = a.get("href")
        if not n and href:
            m = re.search(r'[?&]ep=(\d+)', href)
            if m: n = m.group(1); eid = eid or m.group(1)
        if n and str(n).isdigit():
            eps.append({"num": str(n), "id": eid, "href": href})
    eps.sort(key=lambda e: int(e["num"]))
    cset(key, eps)
    return eps

def servers(ep_id):
    key = "srv:" + str(ep_id)
    hit = cget(key)
    if hit:
        return hit
    r = robust_get(f"{REST}episode/servers?episodeId={ep_id}")
    soup = BeautifulSoup(r.json().get("html", ""), "html.parser")
    out = []
    for el in soup.select(".server-item"):
        h = el.get("data-hash")
        embed = None
        if h:
            try:
                embed = base64.b64decode(h + "=" * (-len(h) % 4)).decode("utf-8")
            except Exception:
                pass
        out.append({
            "name": el.get("data-server-name"),
            "type": el.get("data-type"),
            "embed": embed,
        })
    cset(key, out)
    return out

def resolve_stream(embed_url):
    key = "res:" + embed_url
    hit = cget(key)
    if hit:
        return hit
    r = robust_get(embed_url, referer=BASE + "/", timeout=12, retries=3)
    m = re.search(r'window\.__P\s*=\s*"([^"]+)"', r.text)
    if not m:
        return None
    obj = deobfuscate(m.group(1))
    m3u8 = obj.get("src") or None
    edges = [h.get("base") for h in ((obj.get("edges") or {}).get("hosts") or []) if h.get("base")]
    payload = {
        "m3u8": m3u8,
        "edges": edges,
        "referer": embed_url,
        "subtitles": obj.get("subtitles") or [],
    }
    cset(key, payload, ttl=600)
    return payload

def fetch_abs(url, referer):
    if url.startswith("http"):
        try:
            r = robust_get(url, referer=referer, timeout=12, retries=2)
            return r, url
        except Exception:
            return None, None
    for host in EDGE_HOSTS_CACHE:
        absu = host.rstrip("/") + "/" + url.lstrip("/")
        try:
            r = robust_get(absu, referer=referer, timeout=12, retries=2)
            return r, absu
        except Exception:
            continue
    return None, None

def fetch_seg_with_fallback(url, ref, stream=False):
    try:
        r = robust_get(url, referer=ref, timeout=20, retries=2, stream=stream)
        return r, url
    except Exception:
        pass
    parsed = urlparse(url)
    path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    for host in EDGE_HOSTS_CACHE:
        alt = host.rstrip("/") + "/" + path.lstrip("/")
        try:
            r = robust_get(alt, referer=ref, timeout=20, retries=2, stream=stream)
            return r, alt
        except Exception:
            continue
    return None, None

def rewrite_manifest(txt, base_url, ref, path_prefix="/api/proxy/seg"):
    base_dir = base_url.rsplit("/", 1)[0] + "/"
    def rewrite(u):
        absu = u if u.startswith("http") else urljoin(base_dir, u)
        return f"{path_prefix}?u={quote(b64(absu))}&ref={quote(b64(ref))}"
    txt = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{rewrite(m.group(1))}"', txt)
    out_lines = []
    for line in txt.splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            out_lines.append(line)
        else:
            out_lines.append(rewrite(t))
    return "\n".join(out_lines)

def clean_qualities(master_text):
    lines = master_text.splitlines()
    out = []
    for line in lines:
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        m_res = re.search(r'RESOLUTION=(\d+)x(\d+)', line)
        m_bw  = re.search(r'BANDWIDTH=(\d+)', line)
        if m_res:
            h = int(m_res.group(2))
            if h >= 2160: label = "2160p"
            elif h >= 1440: label = "1440p"
            elif h >= 1080: label = "1080p"
            elif h >= 720:  label = "720p"
            elif h >= 480:  label = "480p"
            elif h >= 360:  label = "360p"
            else:           label = f"{h}p"
        elif m_bw:
            bw = int(m_bw.group(1))
            if bw >= 6_000_000:   label = "1080p"
            elif bw >= 2_500_000: label = "720p"
            elif bw >= 1_000_000: label = "480p"
            else:                 label = f"{bw//1000}k"
        else:
            label = "auto"
        out.append(label)
    return out

# upstream tags every subtitle track as "en"; derive the real code from its label
LANG_CODES = {
    "english": "en", "spanish": "es", "español": "es", "espanol": "es",
    "portuguese": "pt", "português": "pt", "french": "fr", "german": "de",
    "italian": "it", "arabic": "ar", "russian": "ru", "indonesian": "id",
    "thai": "th", "vietnamese": "vi", "turkish": "tr", "japanese": "ja",
    "chinese": "zh", "korean": "ko", "malay": "ms",
}

def lang_from_label(label):
    low = (label or "").lower()
    for name, code in LANG_CODES.items():
        if name in low:
            return code
    return None

# ---------- homepage ----------
def _anime_id(href):
    m = re.search(r"-(\d+)(?:[/?#]|$)", urlparse(href or "").path + "")
    return m.group(1) if m else None

def _text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""

def _ticks(el):
    def num(sel):
        t = el.select_one(sel)
        m = re.search(r"\d+", _text(t)) if t else None
        return int(m.group()) if m else None
    return num(".tick-sub"), num(".tick-dub")

def _card(el):
    """A poster card (.flw-item or sidebar <li>) -> dict, or None."""
    name = el.select_one(".film-name a") or el.select_one("a[title]")
    link = name or el.select_one("a[href]")
    img = el.select_one("img")
    aid = _anime_id(link.get("href") if link else None)
    if not (name and aid):
        return None
    sub, dub = _ticks(el)
    kind = el.select_one(".fdi-item")
    return {
        "id": aid,
        "title": name.get("title") or _text(name),
        "poster": (img.get("data-src") or img.get("src")) if img else None,
        "sub": sub, "dub": dub,
        "type": _text(kind) or None,
    }

def home():
    hit = cget("home")
    if hit:
        return hit
    soup = BeautifulSoup(robust_get(f"{BASE}/home").text, "html.parser")

    spotlight = []
    for el in soup.select(".deslide-item"):
        btn = el.select_one(".desi-buttons a[href]")
        aid = _anime_id(btn.get("href") if btn else None)
        if not aid:
            continue
        img = el.select_one(".deslide-cover img")
        details = [_text(d) for d in el.select(".sc-detail .scd-item") if _text(d) and not d.select(".tick")]
        sub, dub = _ticks(el)
        spotlight.append({
            "id": aid,
            "title": _text(el.select_one(".desi-head-title")),
            "description": _text(el.select_one(".desi-description")),
            "banner": (img.get("data-src") or img.get("src")) if img else None,
            "rank": _text(el.select_one(".desi-sub-text")),
            "details": details, "sub": sub, "dub": dub,
        })

    trending = []
    for el in soup.select("#trending-home .swiper-slide .item"):
        a = el.select_one("a.film-poster")
        img = el.select_one("img")
        aid = _anime_id(a.get("href") if a else None)
        if aid:
            trending.append({
                "id": aid,
                "title": (a.get("title") or _text(el.select_one(".film-title"))),
                "poster": (img.get("data-src") or img.get("src")) if img else None,
                "rank": _text(el.select_one(".number span")),
            })

    sections = []
    for h in soup.select("h2.cat-heading"):
        sec = h.find_parent("section") or h.find_parent(class_="block_area")
        items = [c for c in (_card(x) for x in (sec.select(".flw-item") if sec else [])) if c]
        if items:
            sections.append({"name": _text(h), "items": items})
    for h in soup.select(".anif-block-header"):
        blk = h.find_parent(class_=lambda c: c and "anif-block" in c)
        items = [c for c in (_card(x) for x in (blk.select("li") if blk else [])) if c]
        if items:
            sections.append({"name": _text(h), "items": items})

    data = {"spotlight": spotlight, "trending": trending, "sections": sections}
    cset("home", data, ttl=600)
    return data

@app.get("/api/home")
def api_home():
    try:
        return jsonify(home())
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.get("/api/anime/search")
def api_search():
    return jsonify({"results": search(request.args.get("q", ""))})

@app.get("/api/anime/<anime_id>/episodes")
def api_episodes(anime_id):
    return jsonify({"episodes": episodes(anime_id)})

@app.get("/api/anime/<anime_id>/stream")
def api_stream(anime_id):
    ep_num = request.args.get("ep", "1")
    want_type = request.args.get("type")
    want_server = request.args.get("server")

    eps = episodes(anime_id)
    ep = next((e for e in eps if e["num"] == str(ep_num)), None)
    if not ep:
        return jsonify({"error": "ep not found"}), 404

    svs = servers(ep.get("id") or ep["num"])
    if not svs:
        return jsonify({"error": "no servers"}), 404

    if want_type in ("sub", "dub"):
        filtered = [s for s in svs if s["type"] == want_type]
        if filtered:
            svs = filtered

    if want_server:
        chosen = next((s for s in svs if s["name"] == want_server), None)
    else:
        chosen = None
    if not chosen:
        chosen = svs[0]

    try:
        res = resolve_stream(chosen["embed"])
    except Exception as e:
        return jsonify({"error": f"resolve failed: {e}",
                        "embed": chosen["embed"],
                        "servers": svs}), 504

    if not res or not res["m3u8"]:
        return jsonify({"error": "no m3u8", "embed": chosen["embed"], "servers": svs}), 502

    global EDGE_HOSTS_CACHE
    EDGE_HOSTS_CACHE = res["edges"] or []

    qualities = []
    try:
        mr, _ = fetch_abs(res["m3u8"], chosen["embed"])
        if mr:
            qualities = clean_qualities(mr.text)
    except Exception:
        pass

    subs_out = []
    for s in (res.get("subtitles") or []):
        surl = s.get("url") or s.get("src") or s.get("file")
        if not surl:
            continue
        if not surl.startswith("http"):
            surl = urljoin(chosen["embed"], surl)
        label = s.get("label") or s.get("language") or s.get("lang") or "Sub"
        subs_out.append({
            "label": label,
            "lang":  lang_from_label(label) or s.get("lang") or s.get("language") or "en",
            "proxy": f"/api/proxy/sub?u={quote(b64(surl))}&ref={quote(b64(chosen['embed']))}",
            "_src":  surl,
        })

    # no real Spanish track? offer one machine-translated from English
    if not any(s["lang"] == "es" for s in subs_out):
        en = next((s for s in subs_out if s["lang"] == "en"), None)
        if en:
            subs_out.append({
                "label": "Spanish (auto)",
                "lang":  "es",
                "proxy": f"/api/proxy/sub-translate?u={quote(b64(en['_src']))}"
                         f"&ref={quote(b64(chosen['embed']))}&to=es",
            })
    for s in subs_out:
        s.pop("_src", None)

    manifest_proxy = f"/api/proxy/manifest?u={quote(b64(res['m3u8']))}&ref={quote(b64(chosen['embed']))}"
    return jsonify({
        "episode": ep_num,
        "type": chosen["type"],
        "server": chosen["name"],
        "embed": chosen["embed"],
        "m3u8_raw": res["m3u8"],
        "edges": res["edges"],
        "manifest": manifest_proxy,
        "qualities": qualities,
        "subtitles": subs_out,
        "servers": [
            {"name": s["name"], "type": s["type"]}
            for s in svs
        ],
    })

@app.get("/api/proxy/manifest")
def proxy_manifest():
    url = unb64(request.args.get("u", ""))
    ref = unb64(request.args.get("ref", "")) or (BASE + "/")
    if not url:
        return jsonify({"error": "missing u"}), 400
    r, final_url = fetch_abs(url, ref)
    if not r:
        return jsonify({"error": "manifest fetch failed", "url": url}), 502
    txt = rewrite_manifest(r.text, final_url, ref, path_prefix="/api/proxy/seg")
    return Response(txt, mimetype="application/vnd.apple.mpegurl")

@app.get("/api/proxy/seg")
def proxy_seg():
    url = unb64(request.args.get("u", ""))
    ref = unb64(request.args.get("ref", "")) or (BASE + "/")
    if not url:
        return jsonify({"error": "missing u"}), 400

    is_m3u8 = url.split("?")[0].lower().endswith(".m3u8")

    if is_m3u8:
        r, final_url = fetch_seg_with_fallback(url, ref, stream=False)
        if not r:
            return jsonify({"error": "playlist fetch failed", "url": url}), 502
        rewritten = rewrite_manifest(r.text, final_url, ref, path_prefix="/api/proxy/seg")
        return Response(rewritten, mimetype="application/vnd.apple.mpegurl")

    r, final_url = fetch_seg_with_fallback(url, ref, stream=True)
    if not r:
        return jsonify({"error": "segment fetch failed", "url": url}), 502

    ctype_out = r.headers.get("Content-Type") or "video/mp2t"
    def gen():
        for chunk in r.iter_content(chunk_size=64 * 1024):
            if chunk:
                yield chunk
    return Response(stream_with_context(gen()), mimetype=ctype_out)

@app.get("/api/proxy/sub")
def proxy_sub():
    url = unb64(request.args.get("u", ""))
    ref = unb64(request.args.get("ref", "")) or (BASE + "/")
    if not url:
        return jsonify({"error": "missing u"}), 400
    r, final_url = fetch_abs(url, ref)
    if not r:
        return jsonify({"error": "subtitle fetch failed"}), 502
    return Response(r.text, mimetype="text/vtt")

# ---------- machine-translated subtitles ----------
SUB_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "subs_cache")
TAG_RE = re.compile(r"<[^>]+>")
CHUNK_CHARS = 4000  # Google's free endpoint caps a request at ~5000 chars

def parse_vtt(text):
    """Split a VTT file into (header, [(timing_lines, text_lines)])."""
    blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
    header, cues = blocks[0] if blocks else "WEBVTT", []
    for block in blocks[1:]:
        lines = block.splitlines()
        t = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if t is None:
            continue  # NOTE / STYLE blocks
        cues.append((lines[:t + 1], lines[t + 1:]))
    return header, cues

_gt_lock = threading.Lock()
_gt_last = [0.0]
GT_MIN_INTERVAL = 1.0  # stay well under Google's free-tier rate limit

def google_translate(text, target, retries=2):
    """One throttled request to Google Translate. Requests are serialized."""
    from deep_translator import GoogleTranslator
    from deep_translator.exceptions import TooManyRequests
    last = None
    for attempt in range(retries):
        with _gt_lock:
            wait = _gt_last[0] + GT_MIN_INTERVAL - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                return GoogleTranslator(source="en", target=target).translate(text) or ""
            except TooManyRequests:
                raise RuntimeError("Google Translate is rate-limiting requests; try again later")
            except Exception as e:
                last = e
            finally:
                _gt_last[0] = time.time()
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"translation failed: {last}")

def translate_lines(lines, target, depth=0):
    """Translate single-line strings, keeping order and count, in few requests."""
    chunks, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) + 1 > CHUNK_CHARS:
            chunks.append(cur); cur, size = [], 0
        cur.append(line); size += len(line) + 1
    if cur:
        chunks.append(cur)

    out = []
    for chunk in chunks:
        res = google_translate("\n".join(chunk), target).split("\n")
        if len(res) == len(chunk):
            out.extend(res)
        elif len(chunk) == 1:
            out.append(" ".join(res))
        elif depth >= 6:
            raise RuntimeError("translator kept merging subtitle lines")
        else:
            # line breaks got merged: retry the chunk in two halves
            mid = len(chunk) // 2
            out.extend(translate_lines(chunk[:mid], target, depth + 1))
            out.extend(translate_lines(chunk[mid:], target, depth + 1))
    return out

def translate_vtt(text, target):
    header, cues = parse_vtt(text)
    plain, italic = [], []
    for _, body in cues:
        joined = " ".join(l.strip() for l in body if l.strip())
        italic.append(joined.startswith("<i>"))
        plain.append(html.unescape(TAG_RE.sub("", joined)).strip())
    todo = [i for i, p in enumerate(plain) if p]
    done = translate_lines([plain[i] for i in todo], target)
    translated = list(plain)
    for i, tr in zip(todo, done):
        translated[i] = tr
    out = [header if header.startswith("WEBVTT") else "WEBVTT"]
    for (timing, _), tr, it in zip(cues, translated, italic):
        tr = html.escape(tr.strip(), quote=False)
        out.append("\n".join(timing) + "\n" + (f"<i>{tr}</i>" if it else tr))
    return "\n\n".join(out) + "\n"

@app.get("/api/proxy/sub-translate")
def proxy_sub_translate():
    url = unb64(request.args.get("u", ""))
    ref = unb64(request.args.get("ref", "")) or (BASE + "/")
    target = request.args.get("to", "es")
    if not url or not re.fullmatch(r"[a-z]{2}", target):
        return jsonify({"error": "bad request"}), 400

    key = hashlib.sha1(f"{url}|{target}".encode()).hexdigest()
    path = os.path.join(SUB_CACHE_DIR, f"{key}.{target}.vtt")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/vtt")

    r, _ = fetch_abs(url, ref)
    if not r:
        return jsonify({"error": "subtitle fetch failed"}), 502
    try:
        vtt = translate_vtt(r.text, target)
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    os.makedirs(SUB_CACHE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(vtt)
    return Response(vtt, mimetype="text/vtt")

@app.get("/api/debug/variant")
def debug_variant():
    url = unb64(request.args.get("u", ""))
    ref = unb64(request.args.get("ref", "")) or (BASE + "/")
    if not url:
        return jsonify({"error": "missing u"}), 400
    r, final_url = fetch_seg_with_fallback(url, ref, stream=False)
    if not r:
        return jsonify({"error": "fetch failed"}), 502
    return jsonify({
        "final_url": final_url,
        "status": r.status_code,
        "ctype": r.headers.get("Content-Type"),
        "encoding": r.headers.get("Content-Encoding"),
        "len": len(r.content),
        "head": r.text[:1500],
    })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, threaded=True)