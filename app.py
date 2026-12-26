import os
import re
import io
import time
import logging
import threading
import zipfile
from collections import defaultdict, deque

from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
import instaloader
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("instadown-backend")

app = Flask(__name__)

# Only the InstaDown website (and local development) may call this API
# from a browser. CORS is not authentication, but it stops other sites
# from using visitors' browsers against this backend.
CORS(app, resources={r"/*": {"origins": [
    "https://my7618329-ux.github.io",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]}})

# Simple in-memory per-IP rate limit for the download endpoint.
# The free Render instance runs a single process, so in-memory state is
# enough; limits reset whenever the service restarts.
RATE_LIMIT_REQUESTS = 20
RATE_LIMIT_WINDOW_SECONDS = 600  # 10 minutes
_request_log = defaultdict(deque)
_request_log_lock = threading.Lock()


def rate_limited(client_ip):
    """Record a request and return True if the client is over the limit."""
    now = time.monotonic()
    with _request_log_lock:
        log = _request_log[client_ip]
        while log and now - log[0] > RATE_LIMIT_WINDOW_SECONDS:
            log.popleft()
        if len(log) >= RATE_LIMIT_REQUESTS:
            return True
        log.append(now)
        return False


def client_ip():
    # Render sits behind a proxy; the first X-Forwarded-For entry is the
    # original client. Fall back to the direct peer address locally.
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


@app.route("/")
def home():
    return "InstaDown Backend Running!"


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": "2026-12-26-fix1"})


BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

MAX_MEDIA_BYTES = 100 * 1024 * 1024


def create_loader():
    loader = instaloader.Instaloader(
        download_pictures=True,
        download_videos=True,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
        max_connection_attempts=2,
        request_timeout=30,
    )
    # Optional login session for a SECONDARY Instagram account, set by
    # the site owner in Render environment variables (never in code or
    # chat). Without it only public content available anonymously is
    # processed; private content is never bypassed either way.
    session_id = os.getenv("IG_SESSIONID", "").strip()
    if session_id:
        loader.context._session.cookies.set(
            "sessionid", session_id, domain=".instagram.com", path="/"
        )
    return loader


def fetch_media(url, filename):
    """Download one media URL; return (BytesIO, filename, mime) or None."""
    with requests.get(
        url, headers=BROWSER_HEADERS, timeout=60, stream=True
    ) as response:
        if response.status_code != 200:
            return None
        content = io.BytesIO()
        for chunk in response.iter_content(chunk_size=262144):
            content.write(chunk)
            if content.tell() > MAX_MEDIA_BYTES:
                return None
        mime = response.headers.get("Content-Type", "").split(";")[0]
    if content.tell() == 0:
        return None
    content.seek(0)
    if not mime:
        mime = "video/mp4" if filename.endswith(".mp4") else "image/jpeg"
    return content, filename, mime


def send_media_items(items):
    """items: list of (BytesIO, filename, mime). Single file or ZIP."""
    if not items:
        return None
    if len(items) == 1:
        content, filename, mime = items[0]
        return send_file(
            content, as_attachment=True,
            download_name=filename, mimetype=mime,
        )
    memory_file = io.BytesIO()
    with zipfile.ZipFile(
        memory_file, "w", zipfile.ZIP_DEFLATED
    ) as archive:
        for content, filename, _mime in items:
            archive.writestr(filename, content.getvalue())
    memory_file.seek(0)
    return send_file(
        memory_file, as_attachment=True,
        download_name="instadown_media.zip",
        mimetype="application/zip",
    )


def download_via_instaloader(shortcode):
    """Primary method: instaloader (public posts; optional session)."""
    loader = create_loader()
    post = instaloader.Post.from_shortcode(loader.context, shortcode)
    if post.owner_profile.is_private and not os.getenv("IG_SESSIONID"):
        raise PermissionError("private account")
    urls = []
    if post.typename == "GraphSidecar":
        for node in post.get_sidecar_nodes():
            urls.append(
                (node.video_url, ".mp4") if node.is_video
                else (node.display_url, ".jpg")
            )
    elif post.is_video:
        urls.append((post.video_url, ".mp4"))
    else:
        urls.append((post.url, ".jpg"))
    items = []
    for index, (url, extension) in enumerate(urls, start=1):
        if not url:
            continue
        item = fetch_media(
            url, "instadown_%s_%d%s" % (shortcode, index, extension)
        )
        if item:
            items.append(item)
    return items


def download_via_embed(shortcode):
    """Fallback: parse the public embed page for media URLs."""
    response = requests.get(
        "https://www.instagram.com/p/%s/embed/captioned/" % shortcode,
        headers=BROWSER_HEADERS, timeout=30,
    )
    if response.status_code != 200:
        return []
    text = response.text.replace("\\u0026", "&").replace("\\/", "/")
    video = re.search(r'"video_url":"([^"]+)"', text)
    image = re.search(r'"display_url":"([^"]+)"', text)
    if not image:
        image = re.search(
            r'<meta property="og:image" content="([^"]+)"', text
        )
    items = []
    if video:
        item = fetch_media(
            video.group(1), "instadown_%s.mp4" % shortcode
        )
        if item:
            items.append(item)
    elif image:
        item = fetch_media(
            image.group(1).replace("&amp;", "&"),
            "instadown_%s.jpg" % shortcode,
        )
        if item:
            items.append(item)
    return items


RESERVED_USERNAMES = [
    "p", "reel", "reels", "tv", "stories",
    "explore", "accounts", "direct",
]



@app.route("/instagram/download", methods=["POST"])
def instagram_download():
    if rate_limited(client_ip()):
        return jsonify({
            "success": False,
            "message": "Too many requests. Please wait a few minutes and try again."
        }), 429

    data = request.get_json(silent=True) or {}
    url = data.get("url", "")
    if not isinstance(url, str):
        url = ""
    url = url.strip()

    tool = data.get("type", "")
    if tool in ("story", "highlights", "dp", "profile"):
        return jsonify({
            "success": False,
            "message": "Stories, Highlights and profile pictures (DP) are not supported. Please use the Video, Reels or Photo tools."
        }), 400
    if tool not in ("video", "reels", "photo"):
        tool = ""

    post_match = re.search(
        r"(?:www\.)?instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)",
        url,
        re.I
    )

    profile_match = re.search(
        r"(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?$",
        url.split("?")[0],
        re.I
    )

    if re.search(r"(?:www\.)?instagram\.com/stories/", url, re.I):
        return jsonify({
            "success": False,
            "message": "Story and highlight links are not supported. Please use a public post or Reel link."
        }), 400

    # Profile links were only used by the removed DP tool.
    if profile_match and not post_match:
        return jsonify({
            "success": False,
            "message": "Profile pictures (DP) are not supported. Please paste a public post or Reel link."
        }), 400

    # Reject obviously invalid input before doing any expensive work.
    if not post_match:
        return jsonify({
            "success": False,
            "message": "Please enter a valid public Instagram URL"
        }), 400

    shortcode = post_match.group(1)
    last_error = None
    # Fallback chain: instaloader first (twice, Instagram rate-limits
    # in bursts), then the public embed page.
    for attempt, method in enumerate((
        download_via_instaloader,
        download_via_instaloader,
        download_via_embed,
    )):
        try:
            items = method(shortcode)
            result = send_media_items(items)
            if result is not None:
                return result
        except PermissionError:
            return jsonify({
                "success": False,
                "message": "This account is private. Only public posts and Reels can be downloaded."
            }), 403
        except Exception as error:  # noqa: BLE001 - logged, not leaked
            last_error = error
            logger.warning(
                "Download method %s failed: %s",
                method.__name__, type(error).__name__,
            )
            if attempt == 0:
                time.sleep(2)
    if last_error is not None:
        logger.error(
            "All download methods failed for %s: %s",
            shortcode, type(last_error).__name__,
        )
    return jsonify({
        "success": False,
        "message": "Download failed. The post may be private, deleted, restricted or temporarily unavailable. Please check the link and try again."
    }), 500

if __name__ == "__main__":
    # Render provides the port through the PORT environment variable.
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
