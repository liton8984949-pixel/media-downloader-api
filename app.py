import os
import re
import tempfile
import time
import uuid
from urllib.parse import urljoin, urlparse
import requests
import yt_dlp
from flask import Flask, Response, jsonify, request, stream_with_context
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

DIRECT_EXTENSIONS = (
    ".mp4", ".webm", ".mov", ".m4v",
    ".mp3", ".m4a", ".wav", ".ogg",
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
    ".pdf", ".zip"
)

EXTERNAL_PROVIDERS = [
    "https://ssstik.io/",
    "https://www.savethevideo.com/",
    "https://www.vocalingo.app/en/tools/video-downloader",
    "https://en1.savefrom.net/1-youtube-video-downloader-22wW/",
]

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

ALLOWED_FORWARD_HEADERS = {"user-agent", "referer", "cookie", "range"}

STREAM_STORE: dict[str, dict] = {}
STREAM_TTL_SECONDS = 1800
MAX_STORE_ITEMS = 200


def cleanup_store():
    now = time.time()
    expired = [k for k, v in STREAM_STORE.items() if now - v.get("created_at", 0) > STREAM_TTL_SECONDS]
    for k in expired:
        STREAM_STORE.pop(k, None)
    if len(STREAM_STORE) > MAX_STORE_ITEMS:
        oldest = sorted(STREAM_STORE.items(), key=lambda item: item[1].get("created_at", 0))
        for k, _ in oldest[: len(STREAM_STORE) - MAX_STORE_ITEMS]:
            STREAM_STORE.pop(k, None)


def save_stream_entry(
    media_url: str,
    title: str | None,
    source_url: str | None,
    extra_headers: dict | None,
) -> str:
    cleanup_store()
    sid = uuid.uuid4().hex[:16]
    clean_hdrs = {}
    if isinstance(extra_headers, dict):
        for k, v in extra_headers.items():
            if k and v is not None and str(k).lower() in ALLOWED_FORWARD_HEADERS:
                val = re.sub(r"[\r\n]+", "", str(v)).strip()
                if val and len(val) <= 1500:
                    clean_hdrs[str(k)] = val

    STREAM_STORE[sid] = {
        "media_url": media_url,
        "title": sanitize_filename(title or "video"),
        "source_url": source_url or "",
        "headers": clean_hdrs,
        "created_at": time.time(),
    }
    return sid


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse((url or "").strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def is_direct_media_url(url: str) -> bool:
    clean_path = url.split("?")[0].split("#")[0].lower()
    return clean_path.endswith(DIRECT_EXTENSIONS)


def extract_page_title(html_text: str) -> str | None:
    match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    title = re.sub(r"\s+", " ", match.group(1)).strip()
    return title[:120] if title else None


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\r\n\\/*?:"<>|]+', "_", (name or "video")).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned[:70] or "media_file") + ".mp4"


def cleanup_dir(tmp_dir: str):
    try:
        if os.path.exists(tmp_dir):
            for fn in os.listdir(tmp_dir):
                fp = os.path.join(tmp_dir, fn)
                if os.path.isfile(fp):
                    os.remove(fp)
            os.rmdir(tmp_dir)
    except Exception:
        pass


def find_media_url_in_html(html_text: str, base_url: str) -> str | None:
    patterns = [
        r'<meta[^>]+property=["\']og:video(?::url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<video[^>]+src=["\']([^"\']+)["\']',
        r'(https?://[^\s"\'<>]+\.mp4(?:\?[^\s"\'<>]*)?)',
    ]
    for pat in patterns:
        m = re.search(pat, html_text, re.IGNORECASE)
        if m:
            candidate = m.group(1).replace("&amp;", "&").strip()
            full_url = urljoin(base_url, candidate)
            if is_valid_url(full_url):
                return full_url
    return None


def try_external_providers(target_url: str, attempts: list[str]) -> str | None:
    for provider in EXTERNAL_PROVIDERS:
        host = urlparse(provider).netloc
        try:
            resp = requests.get(
                provider,
                params={"url": target_url},
                headers={**BROWSER_HEADERS, "Referer": provider},
                timeout=8,
                allow_redirects=True,
            )
            if resp.status_code == 200 and resp.text:
                found = find_media_url_in_html(resp.text, resp.url)
                if found:
                    attempts.append(f"{host}: সরাসরি মিডিয়া লিংক পাওয়া গেছে")
                    return found
                attempts.append(f"{host}: সরাসরি ভিডিও লিংক মেলেনি")
            else:
                attempts.append(f"{host}: HTTP {resp.status_code}")
        except requests.RequestException as exc:
            attempts.append(f"{host}: সংযোগ ব্যর্থ ({str(exc)[:50]})")
    return None


def build_ydl_opts(base_opts: dict, target_url: str) -> dict:
    opts = dict(base_opts)
    host = urlparse(target_url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["android_vr", "android", "web"],
            }
        }
    return opts


def try_yt_dlp(target_url: str, attempts: list[str]) -> tuple[str | None, str | None, dict | None]:
    ydl_opts = build_ydl_opts(
        {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "format": "best[ext=mp4]/best",
            "noplaylist": True,
        },
        target_url,
    )
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            if not isinstance(info, dict):
                attempts.append("yt-dlp: তথ্য পাওয়া যায়নি")
                return None, None, None

            title = info.get("title")
            chosen_fmt = None
            direct_url = info.get("url")

            if not direct_url and isinstance(info.get("formats"), list):
                for fmt in reversed(info["formats"]):
                    if fmt.get("url"):
                        direct_url = fmt["url"]
                        chosen_fmt = fmt
                        break

            hdrs = None
            if isinstance(chosen_fmt, dict) and isinstance(chosen_fmt.get("http_headers"), dict):
                hdrs = chosen_fmt["http_headers"]
            elif isinstance(info.get("http_headers"), dict):
                hdrs = info["http_headers"]

            if direct_url and is_valid_url(direct_url):
                attempts.append("yt-dlp: স্ট্রিম তথ্য প্রস্তুত")
                return direct_url, title, hdrs

            attempts.append("yt-dlp: স্ট্রিম লিংক পাওয়া যায়নি")
            return None, title, None
    except Exception as exc:
        attempts.append(f"yt-dlp ব্যর্থ ({str(exc)[:90]})")
        return None, None, None


def stream_via_yt_dlp_file(source_url: str, filename: str, cdn_code: int | None = None):
    tmp_dir = tempfile.mkdtemp(prefix="dl_")
    out_template = os.path.join(tmp_dir, "video.%(ext)s")
    ydl_opts = build_ydl_opts(
        {
            "quiet": True,
            "no_warnings": True,
            "outtmpl": out_template,
            "format": "best[ext=mp4]/best",
            "noplaylist": True,
            "max_filesize": 95 * 1024 * 1024,
        },
        source_url,
    )
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([source_url])

        files = [f for f in os.listdir(tmp_dir) if os.path.isfile(os.path.join(tmp_dir, f))]
        if not files:
            cleanup_dir(tmp_dir)
            code_txt = f" (CDN HTTP {cdn_code})" if cdn_code else ""
            return jsonify({
                "ok": False,
                "error": f"মিডিয়া CDN সরাসরি স্ট্রিম দেয়নি{code_txt} এবং সার্ভার ফাইল ডাউনলোড করতে পারেনি।"
            }), 502

        file_path = os.path.join(tmp_dir, files[0])
        file_size = os.path.getsize(file_path)

        def generate():
            try:
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        yield chunk
            finally:
                cleanup_dir(tmp_dir)

        resp_headers = {
            "Content-Type": "video/mp4",
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        if file_size > 0:
            resp_headers["Content-Length"] = str(file_size)

        return Response(stream_with_context(generate()), status=200, headers=resp_headers)
    except Exception as exc:
        cleanup_dir(tmp_dir)
        code_txt = f" (CDN HTTP {cdn_code})" if cdn_code else ""
        return jsonify({
            "ok": False,
            "error": f"সরাসরি CDN স্ট্রিম আটকে গেছে{code_txt}। সার্ভার ডাউনলোডও ব্যর্থ: {str(exc)[:110]}"
        }), 502


def build_proxy_download_url(
    media_url: str,
    title: str | None,
    source_url: str | None = None,
    extra_headers: dict | None = None,
) -> str:
    base_public = (os.environ.get("PUBLIC_BASE_URL") or request.host_url).rstrip("/")
    sid = save_stream_entry(media_url, title, source_url, extra_headers)
    return f"{base_public}/api/stream?sid={sid}"


@app.get("/")
def home():
    return jsonify({
        "ok": True,
        "service": "media-downloader-backend",
        "status": "running",
    })


@app.get("/health")
def health():
    return jsonify({"ok": True, "status": "healthy"})


@app.get("/api/stream")
def stream_media():
    cleanup_store()
    sid = (request.args.get("sid") or "").strip()
    entry = STREAM_STORE.get(sid)

    if not entry:
        return jsonify({
            "ok": False,
            "error": "স্ট্রিম সেশন পাওয়া যায়নি বা মেয়াদ শেষ হয়েছে। অনুগ্রহ করে আবার Resolve & Save করুন।"
        }), 404

    media_url = entry["media_url"]
    source_url = entry.get("source_url") or ""
    filename = entry["title"]
    yt_headers = entry.get("headers") or {}

    parsed = urlparse(media_url)
    default_referer = (
        "https://www.tiktok.com/"
        if "tiktok" in parsed.netloc.lower()
        else f"{parsed.scheme}://{parsed.netloc}/"
    )
    headers = {
        **BROWSER_HEADERS,
        "Referer": default_referer,
        **yt_headers,
    }

    upstream = None
    try:
        upstream = requests.get(media_url, headers=headers, stream=True, timeout=25)
        if upstream.status_code in (200, 206):
            content_type = upstream.headers.get("Content-Type") or "video/mp4"

            def generate():
                try:
                    for chunk in upstream.iter_content(chunk_size=65536):
                        if chunk:
                            yield chunk
                finally:
                    try:
                        upstream.close()
                    except Exception:
                        pass

            resp_headers = {
                "Content-Type": content_type,
                "Content-Disposition": f'attachment; filename="{filename}"',
            }
            content_length = upstream.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                resp_headers["Content-Length"] = content_length

            return Response(stream_with_context(generate()), status=200, headers=resp_headers)

        code = upstream.status_code
        try:
            upstream.close()
        except Exception:
            pass

        if is_valid_url(source_url):
            return stream_via_yt_dlp_file(source_url, filename, cdn_code=code)

        return jsonify({
            "ok": False,
            "error": f"মিডিয়া CDN HTTP {code} দিয়েছে এবং সোর্স URL অনুপস্থিত।"
        }), 502

    except requests.RequestException:
        if upstream is not None:
            try:
                upstream.close()
            except Exception:
                pass
        if is_valid_url(source_url):
            return stream_via_yt_dlp_file(source_url, filename)
        return jsonify({"ok": False, "error": "স্ট্রিম সংযোগ ব্যর্থ হয়েছে।"}), 502


@app.post("/api/resolve")
def resolve_media():
    data = request.get_json(silent=True) or {}
    target_url = (data.get("url") or "").strip()

    if not is_valid_url(target_url):
        return jsonify({
            "ok": False,
            "error": "অনুগ্রহ করে একটি সঠিক http:// বা https:// লিংক দিন।"
        }), 400

    attempts: list[str] = []

    if is_direct_media_url(target_url):
        filename = target_url.split("?")[0].split("#")[0].split("/")[-1] or "media_file"
        return jsonify({
            "ok": True,
            "type": "direct",
            "methodUsed": "direct_file",
            "title": filename,
            "inputUrl": target_url,
            "downloadUrl": target_url,
            "attempts": ["ডিরেক্ট মিডিয়া ফাইল লিংক শনাক্ত হয়েছে"],
            "message": "ডিরেক্ট ডাউনলোড লিংক প্রস্তুত।",
        })

    provider_url = try_external_providers(target_url, attempts)
    if provider_url:
        return jsonify({
            "ok": True,
            "type": "video",
            "methodUsed": "external_provider",
            "title": "Resolved Video",
            "inputUrl": target_url,
            "downloadUrl": build_proxy_download_url(provider_url, "Resolved_Video", target_url),
            "attempts": attempts,
            "message": "এক্সটার্নাল সাইট থেকে প্রক্সি ডাউনলোড লিংক তৈরি হয়েছে।",
        })

    yt_url, yt_title, yt_hdrs = try_yt_dlp(target_url, attempts)
    if yt_url:
        title_text = yt_title or "Resolved Video"
        return jsonify({
            "ok": True,
            "type": "video",
            "methodUsed": "yt_dlp",
            "title": title_text,
            "inputUrl": target_url,
            "downloadUrl": build_proxy_download_url(yt_url, title_text, target_url, yt_hdrs),
            "attempts": attempts,
            "message": "ব্যাকএন্ড প্রক্সির মাধ্যমে ডাউনলোড লিংক তৈরি হয়েছে।",
        })

    page_title = yt_title
    try:
        resp = requests.get(target_url, headers=BROWSER_HEADERS, timeout=8, allow_redirects=True)
        if not page_title and "text/html" in (resp.headers.get("Content-Type") or "").lower():
            page_title = extract_page_title(resp.text)
    except requests.RequestException:
        pass

    return jsonify({
        "ok": True,
        "type": "webpage",
        "methodUsed": "none",
        "title": page_title or urlparse(target_url).netloc,
        "inputUrl": target_url,
        "downloadUrl": None,
        "attempts": attempts,
        "message": "সরাসরি ডাউনলোড লিংক পাওয়া যায়নি (প্ল্যাটফর্মের bot/auth সীমাবদ্ধতা থাকতে পারে)।",
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
