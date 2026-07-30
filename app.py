from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, unquote, parse_qs
import io
import zipfile
import time
import re
import os
import struct
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Optional

app = FastAPI(title="サイト画像一括ダウンローダー")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".avif", ".bmp"}
MAX_PAGES = 10
MAX_IMAGES = 200
RAW_LIMIT = MAX_IMAGES * 5          # 重複サイズを畳む前に集めておく上限
CRAWL_TIMEOUT = 6

# サイズ指定が一切ないURL＝原本とみなすときの仮の幅（実測できなかったときの控え）
ORIGINAL_WIDTH = 100000
# 同じ画像が複数サイズ見つかったとき、実際の縦横を測って一番大きいものを選ぶ
PROBE_BYTES = 131072      # ヘッダーだけ読めば縦横は分かるので先頭128KBで足りる
PROBE_LIMIT = 400         # 1回のクロールで測る枚数の上限
PROBE_BUDGET = 20         # 実測にかけてよい合計秒数（超えたら名前からの推測に戻す）
PROBE_WORKERS = 12
PROBE_TIMEOUT = 8

IMAGE_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"

# ファイル名の末尾につくサイズ語 → おおよその幅
NAMED_SIZES = {
    "pico": 16, "icon": 32, "thumb": 150, "thumbnail": 150, "tiny": 100,
    "mini": 100, "xs": 150, "sm": 300, "small": 300, "compact": 160,
    "medium": 600, "md": 600, "grande": 600, "large": 1024, "lg": 1024,
    "xl": 1600, "xxl": 2000, "scaled": 2560,
    "full": ORIGINAL_WIDTH, "master": ORIGINAL_WIDTH, "original": ORIGINAL_WIDTH,
    "orig": ORIGINAL_WIDTH, "big": ORIGINAL_WIDTH, "huge": ORIGINAL_WIDTH,
    "max": ORIGINAL_WIDTH,
}

_WH_RE = re.compile(r"[-_](\d{2,5})x(\d{2,5})$")
_W_ONLY_RE = re.compile(r"[-_](\d{2,5})x$")
_SCALE_RE = re.compile(r"@(\d+(?:[.,]\d+)?)x$", re.I)
_NAMED_RE = re.compile(
    r"[-_](" + "|".join(sorted(NAMED_SIZES, key=len, reverse=True)) + r")$", re.I
)
_SRCSET_W_RE = re.compile(r"^(\d{2,5})w$")
_LEADING_NUM_RE = re.compile(r"^(\d{2,5})")


class CrawlRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    urls: List[str]
    site_name: str = "images"


class _DSU:
    """同一画像とみなすキー同士をまとめる Union-Find"""

    def __init__(self):
        self.parent: Dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _query_width(qs: dict) -> int:
    """?w=800 / ?width=800 / ?resize=800,600 などから幅を拾う"""
    best = 0
    for key in ("w", "width", "wid", "maxwidth", "sw", "size", "resize", "fit", "s"):
        for value in qs.get(key, []):
            m = _LEADING_NUM_RE.match(value)
            if m:
                best = max(best, int(m.group(1)))
    return best


def unwrap_proxy(url: str, base_url: str) -> str:
    """/_next/image?url=... のような画像プロキシを実体URLに戻す"""
    for _ in range(3):
        parsed = urlparse(url)
        if not parsed.query:
            break
        qs = parse_qs(parsed.query)
        inner = (qs.get("url") or qs.get("src") or qs.get("image") or [""])[0]
        if not inner:
            break
        inner = urljoin(base_url, inner)
        if not inner.startswith(("http://", "https://")):
            break
        if os.path.splitext(urlparse(inner).path.lower())[1] not in IMAGE_EXTENSIONS:
            break
        url = inner
    return url


def analyze_url(url: str) -> dict:
    """URLからサイズ指定を剥がして、同一画像を束ねるキーと幅・高さを求める"""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    width = _query_width(qs)
    height = 0
    scale = 1.0
    named: Optional[str] = None
    is_original = width == 0

    base, ext = os.path.splitext(parsed.path)
    changed = True
    while changed:
        changed = False

        m = _SCALE_RE.search(base)
        if m:
            scale = max(scale, float(m.group(1).replace(",", ".")))
            base, is_original, changed = base[:m.start()], False, True
            continue

        m = _WH_RE.search(base)
        if m:
            width = max(width, int(m.group(1)))
            height = max(height, int(m.group(2)))
            base, is_original, changed = base[:m.start()], False, True
            continue

        m = _W_ONLY_RE.search(base)
        if m:
            width = max(width, int(m.group(1)))
            base, is_original, changed = base[:m.start()], False, True
            continue

        m = _NAMED_RE.search(base)
        if m:
            token = m.group(1).lower()
            width = max(width, NAMED_SIZES[token])
            named = token
            base, is_original, changed = base[:m.start()], False, True
            continue

    return {
        "key": f"{parsed.netloc}{base}{ext.lower()}",
        "width": width,
        "height": height,
        "scale": scale,
        "named": named,
        "is_original": is_original,
    }


def _rank(rec: dict) -> tuple:
    """大きいものほど前に来る並び順"""
    width = max(rec["width"], ORIGINAL_WIDTH if rec["is_original"] else 0)
    # logo@2x.png のような高解像度版は、素の logo.png より必ず大きい
    if rec["scale"] > 1 and rec["width"] == 0:
        width = max(width, int(ORIGINAL_WIDTH * rec["scale"]))
    return (width, rec["scale"], 1 if rec["is_original"] else 0, -len(rec["url"]))


def extract_images(html: str, base_url: str) -> tuple:
    """(url -> 幅ヒント, 同一画像とわかっているURLの組) を返す"""
    soup = BeautifulSoup(html, "html.parser")
    found: Dict[str, int] = {}
    families: List[List[str]] = []

    def add(raw: str, width: int = 0) -> Optional[str]:
        raw = (raw or "").strip()
        if not raw or raw.startswith("data:"):
            return None
        url = unwrap_proxy(urljoin(base_url, raw), base_url)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        if os.path.splitext(parsed.path.lower())[1] not in IMAGE_EXTENSIONS:
            return None
        url = parsed._replace(fragment="").geturl()
        found[url] = max(found.get(url, 0), width)
        return url

    def add_srcset(value: str) -> None:
        # srcset に並ぶURLは仕様上すべて同じ画像の別サイズ＝まとめてよい
        family = []
        for part in (value or "").split(","):
            bits = part.strip().split()
            if not bits:
                continue
            width = 0
            for descriptor in bits[1:]:
                m = _SRCSET_W_RE.match(descriptor)
                if m:
                    width = int(m.group(1))
            url = add(bits[0], width)
            if url:
                family.append(url)
        if len(family) > 1:
            families.append(family)

    for img in soup.find_all("img"):
        for attr in ("src", "data-src", "data-lazy-src", "data-original", "data-lazy"):
            add(img.get(attr, ""))
        for attr in ("srcset", "data-srcset", "data-lazy-srcset"):
            add_srcset(img.get(attr, ""))

    for source in soup.find_all("source"):
        for attr in ("srcset", "data-srcset"):
            add_srcset(source.get(attr, ""))

    for meta in soup.find_all("meta", property="og:image"):
        add(meta.get("content", ""))

    # インライン style の background-image
    for tag in soup.find_all(style=True):
        for m in re.findall(r'url\([\'"]?([^\'")]+)[\'"]?\)', tag.get("style", "")):
            add(m)

    # <style> タグ内の background-image
    for style_tag in soup.find_all("style"):
        for m in re.findall(r'url\([\'"]?([^\'")]+)[\'"]?\)', style_tag.string or ""):
            if not m.startswith("#"):
                add(m)

    return found, families


def image_dimensions(data: bytes) -> Optional[tuple]:
    """画像ファイルの先頭バイトから縦横を読む（JPEG / PNG / GIF / WebP / BMP）"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])

        if data[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", data[6:10])

        if data[:2] == b"BM":
            w, h = struct.unpack("<ii", data[18:26])
            return abs(w), abs(h)

        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8X":
                w = int.from_bytes(data[24:27], "little") + 1
                h = int.from_bytes(data[27:30], "little") + 1
                return w, h
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if chunk == b"VP8 ":
                w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                return w, h

        if data[:2] == b"\xff\xd8":  # JPEG
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    except Exception:
        pass
    return None


def probe_dimensions(session: requests.Session, url: str,
                     deadline: float = 0.0) -> Optional[tuple]:
    """画像の先頭だけを取り寄せて実際の縦横を測る"""
    if deadline and time.monotonic() > deadline:
        return None
    parsed = urlparse(url)
    headers = {
        "Range": f"bytes=0-{PROBE_BYTES - 1}",
        "Accept": IMAGE_ACCEPT,
        "Referer": f"{parsed.scheme}://{parsed.netloc}/",
    }
    try:
        resp = session.get(url, headers=headers, timeout=PROBE_TIMEOUT, stream=True)
        if resp.status_code >= 400 or "text/html" in resp.headers.get("Content-Type", ""):
            return None
        data = next(resp.iter_content(PROBE_BYTES), b"")
        resp.close()
        return image_dimensions(data)
    except Exception:
        return None


def dedupe_by_size(found: Dict[str, int], families: List[List[str]],
                   session: requests.Session) -> List[dict]:
    """同じ画像の別サイズを1つに畳み、いちばん大きいものを代表にする"""
    records: Dict[str, dict] = {}
    for url, width_hint in found.items():
        rec = analyze_url(url)
        rec["url"] = url
        rec["width"] = max(rec["width"], width_hint)
        records[url] = rec

    dsu = _DSU()
    for rec in records.values():
        dsu.find(rec["key"])
    for family in families:
        keys = [records[u]["key"] for u in family if u in records]
        for key in keys[1:]:
            dsu.union(keys[0], key)

    groups: Dict[str, List[dict]] = {}
    for rec in records.values():
        groups.setdefault(dsu.find(rec["key"]), []).append(rec)

    # 複数サイズが見つかったものだけ、実際の縦横を測る（名前からの推測はあてにならない）
    contested = [rec for members in groups.values() if len(members) > 1 for rec in members]
    contested.sort(key=lambda r: r["key"])
    for rec in contested:
        rec["measured"] = None
    if contested:
        deadline = time.monotonic() + PROBE_BUDGET
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
            targets = contested[:PROBE_LIMIT]
            for rec, size in zip(targets, pool.map(
                    lambda r: probe_dimensions(session, r["url"], deadline), targets)):
                rec["measured"] = size

    results: List[dict] = []
    for members in groups.values():
        measured = [r for r in members if r.get("measured")]
        if measured:
            # 実測できたものが1つでもあれば、実ピクセル数がいちばん大きいものを採用する
            measured.sort(key=lambda r: (r["measured"][0] * r["measured"][1], _rank(r)),
                          reverse=True)
            winner = measured[0]
            rest = [r for r in members if r is not winner]
            rest.sort(key=_rank, reverse=True)
        else:
            members.sort(key=_rank, reverse=True)
            winner, rest = members[0], members[1:]

        size = winner.get("measured")
        results.append({
            "url": winner["url"],
            "width": size[0] if size else (0 if winner["width"] >= ORIGINAL_WIDTH else winner["width"]),
            "height": size[1] if size else winner["height"],
            "variants": [r["url"] for r in rest],
        })

    results.sort(key=lambda r: r["url"])
    return results


@app.get("/", response_class=HTMLResponse)
async def index():
    with open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8") as f:
        return f.read()


@app.post("/crawl")
async def crawl(req: CrawlRequest):
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    parsed = urlparse(url)
    base_domain = parsed.netloc
    if not base_domain:
        raise HTTPException(status_code=400, detail="無効なURLです")

    session = requests.Session()
    session.headers.update(HEADERS)
    session.max_redirects = 5
    # 縦横の実測を並列で行うぶん、接続プールを広げておく
    adapter = requests.adapters.HTTPAdapter(pool_connections=PROBE_WORKERS,
                                            pool_maxsize=PROBE_WORKERS)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    visited: set = set()
    to_visit: list = [url]
    found: Dict[str, int] = {}
    families: List[List[str]] = []
    pages_crawled = 0

    while to_visit and pages_crawled < MAX_PAGES and len(found) < RAW_LIMIT:
        current = to_visit.pop(0)
        if current in visited:
            continue
        visited.add(current)

        try:
            resp = session.get(current, timeout=CRAWL_TIMEOUT)
            resp.raise_for_status()
            if "text/html" not in resp.headers.get("Content-Type", ""):
                continue

            page_found, page_families = extract_images(resp.text, current)
            for img_url, width in page_found.items():
                found[img_url] = max(found.get(img_url, 0), width)
            families.extend(page_families)

            for link in extract_links(resp.text, current, base_domain):
                if link not in visited and link not in to_visit:
                    to_visit.append(link)

            pages_crawled += 1
            time.sleep(0.25)
        except Exception:
            pass

    images = dedupe_by_size(found, families, session)[:MAX_IMAGES]
    skipped = sum(len(img["variants"]) for img in images)

    return {
        "images": images,
        "count": len(images),
        "total_found": len(found),
        "skipped": skipped,
        "pages_crawled": pages_crawled,
    }


def extract_links(html: str, base_url: str, base_domain: str) -> list:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.netloc == base_domain and parsed.scheme in ("http", "https"):
            links.append(parsed._replace(fragment="").geturl())
    return links


@app.post("/download")
async def download_zip(req: DownloadRequest):
    if not req.urls:
        raise HTTPException(status_code=400, detail="URLが選択されていません")
    if len(req.urls) > MAX_IMAGES:
        raise HTTPException(status_code=400, detail=f"一度に{MAX_IMAGES}枚までダウンロードできます")

    session = requests.Session()
    session.headers.update(HEADERS)

    zip_buffer = io.BytesIO()
    used_names: set = set()

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for img_url in req.urls:
            try:
                # 画像の直リンク遮断を避けるため、そのサイト自身から見に来た形で取得する
                parsed_img = urlparse(img_url)
                resp = session.get(img_url, timeout=20, stream=True, headers={
                    "Accept": IMAGE_ACCEPT,
                    "Referer": f"{parsed_img.scheme}://{parsed_img.netloc}/",
                })
                resp.raise_for_status()
                if "text/html" in resp.headers.get("Content-Type", ""):
                    continue

                filename = unquote(parsed_img.path).split("/")[-1] or "image.jpg"
                base, ext = os.path.splitext(filename)
                serial = 1
                while filename in used_names:
                    filename = f"{base}_{serial}{ext}"
                    serial += 1
                used_names.add(filename)

                zf.writestr(filename, resp.content)
                time.sleep(0.1)
            except Exception:
                pass

    zip_buffer.seek(0)
    safe = re.sub(r"[^\w\-.]", "_", req.site_name)[:50]
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe}_images.zip"'},
    )
