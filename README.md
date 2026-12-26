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

Downloads use instaloader (kept updated — old versions break when
Instagram changes its API) with the public embed page as a fallback.
No login is required for public posts, but Instagram sometimes blocks
anonymous requests from datacenter IPs (such as Render's). If that
happens, the site owner can optionally configure a login for a
**secondary** Instagram account (never the main personal account —
automated login can trigger a checkpoint or restriction) using
environment variables in Render. Two options; `IG_SESSIONID` takes
precedence if both are set:

**Option A — username/password (easiest on a phone)**

1. Open the Render Dashboard and select the **instadown-backend**
   service.
2. Go to **Environment** → **Add Environment Variable**.
3. Add key `IG_USERNAME` with the secondary account's username
   (without `@`).
4. Add another variable: key `IG_PASSWORD` with that account's
   password.
5. Click **Save Changes** and wait for the service to redeploy.
6. Open `/health`: it should show `"auth": "username"`. After the
   first download attempt, `"login": "ok"` means the login worked;
   `"login": "failed"` means wrong password, a checkpoint, or a
   two-factor check on that account (open Instagram with that account
   and clear any security prompt, then try again — failed logins are
   not retried for 10 minutes to protect the account).

**Option B — session cookie**

Set key `IG_SESSIONID` to the `sessionid` cookie value of the
secondary account (from a desktop browser's cookie storage while
logged in as that account), then Save Changes and wait for redeploy.
`/health` should show `"auth": "sessionid"`.

Credential values must only be entered in Render — never in chat or
code, and they are never logged. The login session is cached in
memory, so the backend does not log in again for every request.
Private content is refused with or without a login.

Note: the free Render plan sleeps when idle, so the first request after a
quiet period can take 30–60 seconds while the service wakes up. The website
shows a "server waking up" message during this time.
