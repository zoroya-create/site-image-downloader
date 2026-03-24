from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, unquote
import io
import zipfile
import time
import re
import os
from typing import List

app = FastAPI(title="サイト画像一括ダウンローダー")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico"}
MAX_PAGES = 10
MAX_IMAGES = 200
CRAWL_TIMEOUT = 6


class CrawlRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    urls: List[str]
    site_name: str = "images"


def extract_images(html: str, base_url: str) -> set:
    soup = BeautifulSoup(html, "html.parser")
    images = set()

    # img タグ: src / data-src / data-lazy-src / data-original
    for img in soup.find_all("img"):
        for attr in ["src", "data-src", "data-lazy-src", "data-original", "data-lazy"]:
            src = img.get(attr, "").strip()
            if src and not src.startswith("data:"):
                images.add(urljoin(base_url, src))
        # srcset
        for part in img.get("srcset", "").split(","):
            u = part.strip().split()[0] if part.strip() else ""
            if u and not u.startswith("data:"):
                images.add(urljoin(base_url, u))

    # picture > source srcset
    for source in soup.find_all("source"):
        for part in source.get("srcset", "").split(","):
            u = part.strip().split()[0] if part.strip() else ""
            if u and not u.startswith("data:"):
                images.add(urljoin(base_url, u))

    # og:image meta
    for meta in soup.find_all("meta", property="og:image"):
        content = meta.get("content", "").strip()
        if content:
            images.add(urljoin(base_url, content))

    # インライン style の background-image
    for tag in soup.find_all(style=True):
        for m in re.findall(r'url\([\'"]?([^\'")]+)[\'"]?\)', tag.get("style", "")):
            if not m.startswith("data:"):
                images.add(urljoin(base_url, m))

    # <style> タグ内の background-image
    for style_tag in soup.find_all("style"):
        text = style_tag.string or ""
        for m in re.findall(r'url\([\'"]?([^\'")]+)[\'"]?\)', text):
            if not m.startswith("data:") and not m.startswith("#"):
                images.add(urljoin(base_url, m))

    # 画像拡張子でフィルタ
    result = set()
    for url in images:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            continue
        ext = os.path.splitext(parsed.path.lower())[1]
        if ext in IMAGE_EXTENSIONS:
            result.add(url)
    return result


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

    visited: set = set()
    to_visit: list = [url]
    all_images: set = set()
    pages_crawled = 0

    while to_visit and pages_crawled < MAX_PAGES and len(all_images) < MAX_IMAGES:
        current = to_visit.pop(0)
        if current in visited:
            continue
        visited.add(current)

        try:
            resp = session.get(current, timeout=CRAWL_TIMEOUT)
            resp.raise_for_status()
            if "text/html" not in resp.headers.get("Content-Type", ""):
                continue

            all_images.update(extract_images(resp.text, current))

            for link in extract_links(resp.text, current, base_domain):
                if link not in visited and link not in to_visit:
                    to_visit.append(link)

            pages_crawled += 1
            time.sleep(0.25)
        except Exception:
            pass

    sorted_images = sorted(all_images)[:MAX_IMAGES]
    return {
        "images": sorted_images,
        "count": len(sorted_images),
        "pages_crawled": pages_crawled,
    }


@app.post("/download")
async def download_zip(req: DownloadRequest):
    if not req.urls:
        raise HTTPException(status_code=400, detail="URLが選択されていません")
    if len(req.urls) > 200:
        raise HTTPException(status_code=400, detail="一度に200枚までダウンロードできます")

    session = requests.Session()
    session.headers.update(HEADERS)

    zip_buffer = io.BytesIO()
    used_names: dict = {}

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for img_url in req.urls:
            try:
                resp = session.get(img_url, timeout=20, stream=True)
                resp.raise_for_status()
                if "text/html" in resp.headers.get("Content-Type", ""):
                    continue

                filename = unquote(urlparse(img_url).path).split("/")[-1] or "image.jpg"
                base, ext = os.path.splitext(filename)
                count = used_names.get(filename, 0)
                if count:
                    filename = f"{base}_{count}{ext}"
                used_names[filename] = used_names.get(filename, 0) + 1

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
