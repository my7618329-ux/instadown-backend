
import os
import re
import io
import tempfile
import zipfile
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

    match = re.search(
        r"(?:www\.)?instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)",
        url,
        re.I
    )

    if not match:
        return jsonify({
            "success": False,
            "message": "Please enter a valid public Instagram URL"
        }), 400

    shortcode = match.group(1)

    try:
        with tempfile.TemporaryDirectory() as temp:
            loader = instaloader.Instaloader(
                dirname_pattern=temp,
                download_pictures=True,
                download_videos=True,
                download_video_thumbnails=False,
                download_geotags=False,
                download_comments=False,
                save_metadata=False,
                compress_json=False,
                quiet=False
            )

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
                return send_file(
                    content,
                    as_attachment=True,
                    download_name=os.path.basename(path),
                    mimetype="application/octet-stream"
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
    
