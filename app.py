
import os
import re
import io
import tempfile
import zipfile
import urllib.request

from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
import instaloader

app = Flask(__name__)
CORS(app)


@app.route("/")
def home():
    return "InstaDown Backend Running!"


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/instagram/download", methods=["POST"])
def instagram_download():
    data = request.get_json(silent=True) or {}
    url = data.get("url", "").strip()

    # Instagram Reel, Video and Photo
    post_match = re.search(
        r"(?:www\.)?instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)",
        url,
        re.I
    )

    # Instagram public profile
    profile_match = re.search(
        r"(?:www\.)?instagram\.com/([A-Za-z0-9._]+)/?$",
        url.split("?")[0],
        re.I
    )

    try:
        loader = instaloader.Instaloader(
            download_pictures=True,
            download_videos=True,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            quiet=False
        )

        # DP DOWNLOAD
        if profile_match and not post_match:
            username = profile_match.group(1)

            if username.lower() in [
                "p", "reel", "tv", "stories",
                "explore", "accounts", "direct"
            ]:
                return jsonify({
                    "success": False,
                    "message": "Please enter a valid public profile URL"
                }), 400

            profile = instaloader.Profile.from_username(
                loader.context, username
            )

            image_url = profile.profile_pic_url

            req = urllib.request.Request(
                str(image_url),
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
        if not post_match:
            return jsonify({
                "success": False,
                "message": "Please enter a valid public Instagram URL"
            }), 400

        shortcode = post_match.group(1)

        with tempfile.TemporaryDirectory() as temp:
            loader.dirname_pattern = temp

            post = instaloader.Post.from_shortcode(
                loader.context, shortcode
            )

            loader.download_post(post, target=temp)

            files = []

            for root, dirs, filenames in os.walk(temp):
                for filename in filenames:
                    if filename.lower().endswith(
                        (".mp4", ".jpg", ".jpeg", ".png", ".webp")
                    ):
                        files.append(os.path.join(root, filename))

            if not files:
                return jsonify({
                    "success": False,
                    "message": "No media found. Instagram may be blocking access."
                }), 404

            if len(files) == 1:
                path = files[0]

                with open(path, "rb") as f:
                    content = io.BytesIO(f.read())

                content.seek(0)

                extension = os.path.splitext(path)[1].lower()
                mime = (
                    "video/mp4" if extension == ".mp4"
                    else "image/jpeg"
                )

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
                download_name="instadown_media.zip",
                mimetype="application/zip"
            )

    except Exception as e:
        print("DOWNLOAD ERROR:", repr(e))

        return jsonify({
            "success": False,
            "message": "Download failed. Instagram may be blocking access.",
            "error": str(e)[:300]
        }), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
    
