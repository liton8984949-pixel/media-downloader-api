import os
import re
from urllib.parse import urlparse
import requests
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

    # ১. সরাসরি ফাইল বা মিডিয়া লিংক হলে
    if is_direct_media_url(target_url):
        filename = target_url.split("?")[0].split("#")[0].split("/")[-1] or "media_file"
        return jsonify({
            "ok": True,
            "type": "direct",
            "title": filename,
            "inputUrl": target_url,
            "downloadUrl": target_url,
            "message": "ডিরেক্ট মিডিয়া লিংক শনাক্ত হয়েছে।"
        })

    # ২. সাধারণ ওয়েবপেজ/ভিডিও লিংকের জন্য প্রাথমিক হেডার ও টাইটেল চেক
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
        }
        resp = requests.get(target_url, headers=headers, timeout=10, allow_redirects=True)
        content_type = (resp.headers.get("Content-Type") or "").lower()
        page_title = extract_page_title(resp.text) if "text/html" in content_type else None

        return jsonify({
            "ok": True,
            "type": "webpage",
            "title": page_title or urlparse(resp.url).netloc,
            "inputUrl": target_url,
            "resolvedUrl": resp.url,
            "statusCode": resp.status_code,
            "downloadUrl": None,
            "message": "লিংক সার্ভারে প্রসেস হয়েছে। নির্দিষ্ট ভিডিও/API এক্সট্র্যাকশন লজিক এখানে যুক্ত করতে হবে।"
        })
    except requests.RequestException as exc:
        return jsonify({
            "ok": False,
            "error": f"সার্ভার থেকে লিংক অ্যাক্সেস করা যায়নি: {str(exc)[:140]}"
        }), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
