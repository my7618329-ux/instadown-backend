
import os
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

@app.route("/")
def home():
    return "InstaDown Backend Running!"

@app.route("/health")
def health():
    return jsonify({"status": "ok"})

@app.route("/instagram/media")
def instagram_media():
    token = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
    user_id = os.environ.get("INSTAGRAM_USER_ID")

    if not token or not user_id:
        return jsonify({
            "success": False,
            "message": "Instagram API credentials are not configured"
        }), 503

    url = f"https://graph.instagram.com/{user_id}/media"
    response = requests.get(
        url,
        params={
            "fields": "id,caption,media_type,media_url,permalink",
            "access_token": token
        },
        timeout=20
    )

    return jsonify(response.json()), response.status_code

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
    
