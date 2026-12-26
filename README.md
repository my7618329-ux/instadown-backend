# InstaDown Backend

Small Flask API that powers the [InstaDown website](https://my7618329-ux.github.io/instadown/).
It processes supported **public** Instagram links (video/Reels/photo posts)
and returns the media file. Private content and access
restrictions are never bypassed.

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| GET | `/` | Plain-text status message |
| GET | `/health` | JSON health check: `{"status": "ok"}` |
| POST | `/instagram/download` | Body `{"url": "<public Instagram URL>", "type": "video\|reels\|photo"}`. Returns the media file (MP4/JPG) or a ZIP for multi-item content. Story/highlight and profile-picture (DP) links and types are not supported and return 400. Private accounts are refused. |

Error responses are JSON: `{"success": false, "message": "..."}` with a
400 (invalid link), 403 (private account), 404 (no media), 429 (rate limit),
500 status.

## Safety and limits

- CORS is restricted to `https://my7618329-ux.github.io` (plus localhost for development).
- Download requests are rate-limited per IP (20 requests per 10 minutes).
- Error details are logged server-side only and never returned to clients.
- Only download content you own or have permission to use.

## Run locally

```bash
pip install -r requirements.txt
python app.py          # listens on $PORT, default 5000
```

## Deploy on Render

This repo includes `render.yaml` (free web service, gunicorn). Connect the
repo in Render as a Blueprint, or create a Web Service manually with:

- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app --bind 0.0.0.0:$PORT --timeout 180`
- Health check path: `/health`

No Instagram login or credentials are used or required. Only public content available without an account session can be processed.

Note: the free Render plan sleeps when idle, so the first request after a
quiet period can take 30–60 seconds while the service wakes up. The website
shows a "server waking up" message during this time.
