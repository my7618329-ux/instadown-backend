import os
import re
import io
import time
import logging
import tempfile
import threading
import zipfile
import urllib.request
from collections import defaultdict, deque

from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
import instaloader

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
    return jsonify({"status": "ok"})


def create_loader():
    loader = instaloader.Instaloader(
        download_pictures=True,
        download_videos=True,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True
    )

    # No Instagram login is used. Only public content that is
    # available without an account session can be processed.
    return loader


RESERVED_USERNAMES = [
    "p", "reel", "reels", "tv", "stories",
    "explore", "accounts", "direct",
]



def collect_and_send(temp, base_name):
    """Send the single downloaded file, or a ZIP if there are several."""
    files = []
    for root, dirs, filenames in os.walk(temp):
        for filename in filenames:
            if filename.lower().endswith(
                (".mp4", ".jpg", ".jpeg", ".png", ".webp")
            ):
                files.append(os.path.join(root, filename))
    files.sort()

    if not files:
        return None

    if len(files) == 1:
        path = files[0]
        with open(path, "rb") as f:
            content = io.BytesIO(f.read())
        content.seek(0)
        extension = os.path.splitext(path)[1].lower()
        mime = "video/mp4" if extension == ".mp4" else "image/jpeg"
        return send_file(
            content,
            as_attachment=True,
            download_name=os.path.basename(path),
            mimetype=mime
        )

    memory_file = io.BytesIO()
    with zipfile.ZipFile(
        memory_file, "w", zipfile.ZIP_DEFLATED
    ) as archive:
        for path in files:
            archive.write(path, os.path.basename(path))
    memory_file.seek(0)
    return send_file(
        memory_file,
        as_attachment=True,
        download_name=base_name + ".zip",
        mimetype="application/zip"
    )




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
    if tool in ("story", "highlights"):
        return jsonify({
            "success": False,
            "message": "Stories and Highlights are not supported. Please use the Video, Reels, Photo or DP tools."
        }), 400
    if tool not in ("video", "reels", "photo", "dp"):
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
            "message": "Story and highlight links are not supported. Please use a public post, Reel or profile link."
        }), 400

    # Reject obviously invalid input before doing any expensive work.
    if not post_match and not profile_match:
        return jsonify({
            "success": False,
            "message": "Please enter a valid public Instagram URL"
        }), 400

    try:
        loader = create_loader()

        # PUBLIC PROFILE DP DOWNLOAD
        if profile_match and not post_match:
            username = profile_match.group(1)

            if username.lower() in RESERVED_USERNAMES:
                return jsonify({
                    "success": False,
                    "message": "Please enter a valid public profile URL"
                }), 400

            profile = instaloader.Profile.from_username(
                loader.context, username
            )

            req = urllib.request.Request(
                str(profile.profile_pic_url),
                headers={"User-Agent": "Mozilla/5.0"}
            )

            with urllib.request.urlopen(req, timeout=30) as response:
                image_data = io.BytesIO(response.read())

            image_data.seek(0)

            return send_file(
                image_data,
                as_attachment=True,
                download_name=username + "_DP.jpg",
                mimetype="image/jpeg"
            )

        # REEL, VIDEO AND PHOTO DOWNLOAD
        shortcode = post_match.group(1)

        with tempfile.TemporaryDirectory() as temp:
            loader.dirname_pattern = temp

            post = instaloader.Post.from_shortcode(
                loader.context, shortcode
            )

            loader.download_post(post, target=temp)

            result = collect_and_send(temp, "instadown_media")
            if result is None:
                return jsonify({
                    "success": False,
                    "message": "No media found. The post may be private, deleted or temporarily unavailable."
                }), 404
            return result

    except (Exception, SystemExit):
        # Log the real error server-side only; never leak internals
        # (exception text can contain paths, usernames or session data).
        logger.exception("Download failed")
        return jsonify({
            "success": False,
            "message": "Download failed. The post may be private, deleted, restricted or temporarily unavailable. Please check the link and try again."
        }), 500


if __name__ == "__main__":
    # Render provides the port through the PORT environment variable.
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
