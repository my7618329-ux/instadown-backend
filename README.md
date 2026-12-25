# InstaDown Backend

Small Flask API that powers the [InstaDown website](https://my7618329-ux.github.io/instadown/).
It processes supported **public** Instagram links (Reels, video/photo posts and
profile pictures) and returns the media file. Private content and access
restrictions are never bypassed.

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| GET | `/` | Plain-text status message |
| GET | `/health` | JSON health check: `{"status": "ok"}` |
| POST | `/instagram/download` | Body `{"url": "<public Instagram URL>"}`. Returns the media file (MP4/JPG) or a ZIP for multi-item posts. |

Error responses are JSON: `{"success": false, "message": "..."}` with a
400 (invalid link), 404 (no media), 429 (rate limit) or 500 status.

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

Optional environment variables `IG_USERNAME` / `IG_PASSWORD` can be set in the
Render dashboard if Instagram requires a logged-in session for public media
access. Never commit credentials to this repository.

Note: the free Render plan sleeps when idle, so the first request after a
quiet period can take 30–60 seconds while the service wakes up. The website
shows a "server waking up" message during this time.
