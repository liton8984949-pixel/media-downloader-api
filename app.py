import os
import re
from urllib.parse import urljoin, urlparse
import requests
import yt_dlp
from flask import Flask, jsonify, request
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
        "Mozilla/5.0 (Linux; Android 13; Mobile) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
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


def find_media_url_in_html(html_text: str, base_url: str) -> str | None:
    # og:video বা <video src="..."> বা সরাসরি .mp4 লিংক খোঁজার প্রাথমিক চেষ্টা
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
                attempts.append(f"{host}: পেজ সাড়া দিয়েছে কিন্তু সরাসরি ভিডিও লিংক মেলেনি (JS/Token প্রয়োজন হতে পারে)")
            else:
                attempts.append(f"{host}: HTTP {resp.status_code} রেসপন্স")
        except requests.RequestException as exc:
            attempts.append(f"{host}: সংযোগ ব্যর্থ ({str(exc)[:60]})")
    return None


def try_yt_dlp(target_url: str, attempts: list[str]) -> tuple[str | None, str | None]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            title = info.get("title") if isinstance(info, dict) else None
            direct_url = None
            if isinstance(info, dict):
                direct_url = info.get("url")
                if not direct_url and isinstance(info.get("formats"), list):
                    for fmt in reversed(info["formats"]):
                        if fmt.get("url"):
                            direct_url = fmt["url"]
                            break
            if direct_url and is_valid_url(direct_url):
                attempts.append("yt-dlp: সরাসরি ভিডিও স্ট্রিম/ডাউনলোড লিংক তৈরি হয়েছে")
                return direct_url, title
            attempts.append("yt-dlp: তথ্য পাওয়া গেছে কিন্তু সরাসরি ডাউনলোড লিংক পাওয়া যায়নি")
            return None, title
    except Exception as exc:
        attempts.append(f"yt-dlp: এক্সট্র্যাক্ট করা যায়নি ({str(exc)[:90]})")
        return None, None


@app.get("/")
def home():
    return jsonify({
        "ok": True,
        "service": "media-downloader-backend",
        "status": "running"
    })


@app.get("/health")
def health():
    return jsonify({"ok": True, "status": "healthy"})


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

    # ১. সরাসরি ফাইল হলে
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
            "message": "ডিরেক্ট ডাউনলোড লিংক প্রস্তুত।"
        })

    # ২. দেওয়া ওয়েবসাইটগুলো সার্ভার থেকে চেক করা
    provider_url = try_external_providers(target_url, attempts)
    if provider_url:
        return jsonify({
            "ok": True,
            "type": "video",
            "methodUsed": "external_provider",
            "title": "Resolved Video",
            "inputUrl": target_url,
            "downloadUrl": provider_url,
            "attempts": attempts,
            "message": "এক্সটার্নাল সাইট থেকে ডাউনলোড লিংক পাওয়া গেছে।"
        })

    # ৩. ব্যাকএন্ড কোডের yt-dlp fallback
    yt_url, yt_title = try_yt_dlp(target_url, attempts)
    if yt_url:
        return jsonify({
            "ok": True,
            "type": "video",
            "methodUsed": "yt_dlp",
            "title": yt_title or "Resolved Video",
            "inputUrl": target_url,
            "downloadUrl": yt_url,
            "attempts": attempts,
            "message": "কোডের yt-dlp ইঞ্জিন দিয়ে ডাউনলোড লিংক তৈরি হয়েছে।"
        })

    # ৪. কোনো ডাউনলোড লিংক না মিললে পেজের তথ্য ও বিস্তারিত কারণ ফেরত দেওয়া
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
        "message": "এক্সটার্নাল সাইট ও yt-dlp—কোনোটি থেকেই সরাসরি ডাউনলোড লিংক পাওয়া যায়নি (সাইটগুলো সুরক্ষিত/ব্লকড হতে পারে)।"
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
