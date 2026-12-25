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

    username = os.getenv("IG_USERNAME")
    password = os.getenv("IG_PASSWORD")

    logged_in = False
    if username and password:
        loader.login(username, password)
        logged_in = True

    return loader, logged_in


RESERVED_USERNAMES = [
    "p", "reel", "reels", "tv", "stories",
    "explore", "accounts", "direct",
]

MAX_STORY_ITEMS = 50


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


def download_story_items(loader, items, temp, base_name, empty_message):
    """Download StoryItems (stories/highlights) into temp and send them."""
    count = 0
    for item in items:
        if count >= MAX_STORY_ITEMS:
            break
        loader.download_storyitem(item, target=temp)
        count += 1
    if count == 0:
        return jsonify({"success": False, "message": empty_message}), 404
    result = collect_and_send(temp, base_name)
    if result is None:
        return jsonify({"success": False, "message": empty_message}), 404
    return result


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
    if tool not in ("video", "reels", "photo", "dp", "story", "highlights"):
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

    story_match = re.search(
        r"(?:www\.)?instagram\.com/stories/([A-Za-z0-9._]+)",
        url,
        re.I
    )
    if story_match and story_match.group(1).lower() == "highlights":
        story_match = None

    highlight_match = re.search(
        r"(?:www\.)?instagram\.com/stories/highlights/([0-9]+)",
        url,
        re.I
    )

    # Reject obviously invalid input before doing any expensive work.
    if not post_match and not profile_match and not story_match \
            and not highlight_match:
        return jsonify({
            "success": False,
            "message": "Please enter a valid public Instagram URL"
        }), 400

    try:
        loader, logged_in = create_loader()

        # STORIES AND HIGHLIGHTS (public accounts only)
        if tool in ("story", "highlights") or story_match or highlight_match:
            # Instagram requires a logged-in session for story/highlight
            # access. We only use the server's own configured session;
            # private and Close Friends content is never fetched.
            if not logged_in:
                return jsonify({
                    "success": False,
                    "message": "Stories and Highlights need a logged-in Instagram session on the server, which is not available right now. Please try the Video, Reels, Photo or DP tools instead."
                }), 503

            if highlight_match and not profile_match and not story_match:
                highlight_id = highlight_match.group(1)
                # A bare highlight link has no username; highlights are
                # fetched per profile, so ask for the profile instead.
                return jsonify({
                    "success": False,
                    "message": "Please enter the public username or profile link whose highlights you want, instead of a highlight link alone."
                }), 400

            username = None
            if story_match:
                username = story_match.group(1)
            elif profile_match:
                username = profile_match.group(1)
            if not username or username.lower() in RESERVED_USERNAMES:
                return jsonify({
                    "success": False,
                    "message": "Please enter a valid public username or profile URL"
                }), 400

            profile = instaloader.Profile.from_username(
                loader.context, username
            )
            if profile.is_private:
                return jsonify({
                    "success": False,
                    "message": "This account is private. Only public accounts are supported."
                }), 403

            with tempfile.TemporaryDirectory() as temp:
                loader.dirname_pattern = temp
                if tool == "highlights" or highlight_match:
                    wanted_id = highlight_match.group(1) if highlight_match else None
                    def highlight_items():
                        for highlight in loader.get_highlights(profile):
                            if wanted_id and str(highlight.unique_id) != wanted_id:
                                continue
                            yield from highlight.get_items()
                    return download_story_items(
                        loader, highlight_items(), temp,
                        username + "_highlights",
                        "No highlights found for this public account."
                    )
                def story_items():
                    for story in loader.get_stories(
                        userids=[profile.userid]
                    ):
                        yield from story.get_items()
                return download_story_items(
                    loader, story_items(), temp,
                    username + "_stories",
                    "No live story found. Stories expire after 24 hours, so this account may not have one right now."
                )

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

    except Exception:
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
