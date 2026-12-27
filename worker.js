// InstaDown Cloudflare Worker — production downloader backend.
// Public Instagram Reels / Videos / Photos only. No Instagram login, no
// credentials, no Render, no paid download credits.
//
// Frontend contract (GitHub Pages site):
//   POST /instagram/download  { "url": "<instagram link>", "type": "video"|"reels"|"photo" }
//   -> 200 media blob (mp4/jpg, or ZIP for multi-item posts)
//      with Content-Disposition filename; errors are JSON {success:false,message}.
// Extra endpoints: GET /health, GET /resolve?url=..., GET /download?url=...

const ALLOWED_ORIGIN = "https://my7618329-ux.github.io";
const MAX_SINGLE_BYTES = 150 * 1024 * 1024;
const MAX_ZIP_BYTES = 100 * 1024 * 1024;
const MAX_ITEMS = 20;
const RATE_LIMIT = 30; // requests per minute per IP (best effort, per isolate)
const RESOLVE_CACHE_TTL_MS = 5 * 60 * 1000;

const IG_HEADERS = {
  "User-Agent":
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
  Accept: "text/html",
  "Accept-Language": "en-US,en;q=0.8",
  "Sec-Fetch-Dest": "document",
  "Sec-Fetch-Mode": "navigate",
  "Sec-Fetch-Site": "none",
};

// ---------- CORS: only the GitHub Pages site + localhost ----------
function allowedOrigin(request) {
  const origin = request.headers.get("Origin") || "";
  if (origin === ALLOWED_ORIGIN) return origin;
  if (/^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin)) return origin;
  return null;
}

function corsHeaders(request) {
  const origin = allowedOrigin(request);
  if (!origin) return { Vary: "Origin" };
  return {
    "Access-Control-Allow-Origin": origin,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Access-Control-Expose-Headers": "Content-Disposition, Content-Length, Content-Type",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

function json(request, obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": "no-store",
      ...corsHeaders(request),
    },
  });
}

function fail(request, status, message, error) {
  return json(request, { success: false, ...(error ? { error } : {}), message }, status);
}

// ---------- Rate limit (best effort; no paid services, no credits) ----------
const rateBuckets = new Map();
function rateLimited(request) {
  const ip =
    request.headers.get("CF-Connecting-IP") ||
    (request.headers.get("X-Forwarded-For") || "").split(",")[0].trim() ||
    "unknown";
  const now = Date.now();
  const bucket = (rateBuckets.get(ip) || []).filter((t) => now - t < 60000);
  bucket.push(now);
  rateBuckets.set(ip, bucket);
  if (rateBuckets.size > 5000) rateBuckets.clear();
  return bucket.length > RATE_LIMIT;
}

// ---------- Input parsing ----------
export function parseInstagramLink(input) {
  if (!input || typeof input !== "string") return null;
  let u;
  try {
    u = new URL(input.trim());
  } catch {
    return null;
  }
  const hosts = ["instagram.com", "www.instagram.com", "m.instagram.com"];
  if (u.protocol !== "https:" || !hosts.includes(u.hostname.toLowerCase())) return null;
  const parts = u.pathname.split("/").filter(Boolean);
  // /p/CODE/, /reel/CODE/, /reels/CODE/, /tv/CODE/, /username/reel/CODE/
  for (let i = 0; i < parts.length - 1; i++) {
    const kind = parts[i].toLowerCase();
    if (["p", "reel", "reels", "tv"].includes(kind)) {
      const code = parts[i + 1];
      if (/^[A-Za-z0-9_-]{5,30}$/.test(code)) {
        return { shortcode: code, kind: kind === "p" || kind === "tv" ? "post" : "reel" };
      }
      return null;
    }
  }
  return null;
}

export function parseShortcode(input) {
  const parsed = parseInstagramLink(input);
  return parsed ? parsed.shortcode : null;
}

// ---------- Media extraction from the public post page ----------
// Instagram embeds the post data as xig_polaris_media in the logged-out page.
// Regex/balanced-scan extraction (no full-page JSON.parse) keeps CPU low.
function unescapeUrl(u) {
  return u.replace(/\\\//g, "/").replace(/\\u0026/g, "&").replace(/&amp;/g, "&");
}

function firstUrlIn(block) {
  const m = block.match(/"url":"([^"]+)"/);
  return m ? unescapeUrl(m[1]) : null;
}

// Extract a balanced [...] JSON array starting at index of '['.
function balancedArray(text, start) {
  let depth = 0;
  let inString = false;
  let escaped = false;
  for (let i = start; i < text.length; i++) {
    const c = text[i];
    if (inString) {
      if (escaped) escaped = false;
      else if (c === "\\") escaped = true;
      else if (c === '"') inString = false;
      continue;
    }
    if (c === '"') inString = true;
    else if (c === "[") depth++;
    else if (c === "]") {
      depth--;
      if (depth === 0) return text.slice(start, i + 1);
    }
  }
  return null;
}

function itemFromObject(obj) {
  const video = obj && obj.video_versions && obj.video_versions[0] && obj.video_versions[0].url;
  if (video) return { type: "video", url: video };
  const candidates =
    obj && obj.image_versions2 && obj.image_versions2.candidates;
  const image = candidates && candidates[0] && candidates[0].url;
  if (image) return { type: "image", url: image };
  return null;
}

export function extractMedia(html) {
  const idx = html.indexOf("xig_polaris_media");
  if (idx === -1) return null;
  const seg = html.slice(idx, idx + 600000);
  if (!seg.includes("if_not_gated_logged_out")) return null;
  if (/"if_not_gated_logged_out":null/.test(seg.slice(0, 500))) {
    return { private: true };
  }
  const typeMatch = seg.slice(0, 300).match(/"__typename":"XIGPolaris(\w+)Media"/);
  const mediaKind = typeMatch ? typeMatch[1] : null;

  const privateMatch = seg.match(/"is_private":(true|false)/);
  if (privateMatch && privateMatch[1] === "true") return { private: true };

  // Carousel: parse the real carousel_media array so item order is kept and
  // video poster images are not returned as separate photos.
  const carouselAt = seg.indexOf('"carousel_media":[');
  if (carouselAt !== -1) {
    const arrayText = balancedArray(seg, carouselAt + '"carousel_media":'.length);
    if (arrayText) {
      try {
        const items = JSON.parse(arrayText)
          .map(itemFromObject)
          .filter(Boolean)
          .slice(0, MAX_ITEMS);
        if (items.length) return { items };
      } catch {
        /* fall through to regex extraction */
      }
    }
  }

  if (mediaKind === "Video") {
    const block = seg.match(/"video_versions":\[([\s\S]*?)\]/);
    const url = block && firstUrlIn(block[1]);
    return url ? { items: [{ type: "video", url }] } : null;
  }

  // Single photo (also the fallback for unknown kinds).
  const imageBlocks = [
    ...seg.matchAll(/"image_versions2":\{"candidates":\[([\s\S]*?)\]\}/g),
  ];
  const seen = new Set();
  const items = [];
  for (const b of imageBlocks) {
    const url = firstUrlIn(b[1]);
    if (url && !seen.has(url.split("?")[0])) {
      seen.add(url.split("?")[0]);
      items.push({ type: "image", url });
    }
  }
  if (mediaKind === "Image" && items.length) return { items: [items[0]] };
  if (items.length) return { items: items.slice(0, MAX_ITEMS) };

  const videoBlock = seg.match(/"video_versions":\[([\s\S]*?)\]/);
  const videoUrl = videoBlock && firstUrlIn(videoBlock[1]);
  return videoUrl ? { items: [{ type: "video", url: videoUrl }] } : null;
}

// ---------- Resolve with a short in-memory cache ----------
const resolveCache = new Map();

const MOBILE_HEADERS = {
  ...IG_HEADERS,
  "User-Agent":
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Mobile Safari/537.36",
};

async function fetchPostPage(shortcode, kind) {
  const primary = kind === "reel" ? `/reel/${shortcode}/` : `/p/${shortcode}/`;
  const alternate = kind === "reel" ? `/p/${shortcode}/` : `/reel/${shortcode}/`;
  // Instagram intermittently answers logged-out requests with a login
  // redirect / login wall even for public posts (same post can pass on the
  // next try). Retry the same public page with alternate URL forms and
  // browser header sets — still no Instagram login or credentials.
  const attempts = [
    { path: primary, headers: IG_HEADERS },
    { path: `${primary}?hl=en`, headers: IG_HEADERS },
    { path: primary, headers: MOBILE_HEADERS },
    {
      path: primary,
      headers: {
        ...IG_HEADERS,
        "Sec-Fetch-Site": "same-origin",
        Referer: "https://www.instagram.com/",
      },
    },
    { path: alternate, headers: IG_HEADERS },
    { path: `${primary}?hl=en`, headers: MOBILE_HEADERS },
  ];
  let lastError = { error: "no_media_or_login_wall", status: 502 };
  let sawNotFound = false;
  for (let i = 0; i < attempts.length; i++) {
    const { path, headers } = attempts[i];
    if (i > 0) await new Promise((r) => setTimeout(r, 350 * i));
    let resp;
    try {
      resp = await fetch(`https://www.instagram.com${path}`, {
        headers,
        redirect: "manual",
        signal: AbortSignal.timeout(20000),
      });
    } catch {
      lastError = { error: "upstream_timeout", status: 502 };
      continue;
    }
    if (resp.status === 404) {
      sawNotFound = true;
      lastError = { error: "not_found", status: 404 };
      continue;
    }
    if (resp.status >= 300 && resp.status < 400) {
      lastError = { error: "login_required", status: 502 };
      continue;
    }
    if (!resp.ok) {
      lastError = { error: "upstream_" + resp.status, status: 502 };
      continue;
    }
    const media = extractMedia(await resp.text());
    if (media && media.private) return { error: "private", status: 403 };
    if (media && media.items && media.items.length) return { items: media.items };
    lastError = { error: "no_media_or_login_wall", status: 502 };
  }
  // A 404 on one URL form is not proof the post is gone if other forms were
  // login-walled; only report not_found when nothing else went wrong.
  if (sawNotFound && lastError.error === "not_found") return lastError;
  return lastError;
}

async function resolveMedia(shortcode, kind) {
  const cached = resolveCache.get(shortcode);
  if (cached && Date.now() - cached.at < RESOLVE_CACHE_TTL_MS) return cached.result;
  const result = await fetchPostPage(shortcode, kind);
  if (result.items) {
    resolveCache.set(shortcode, { at: Date.now(), result });
    if (resolveCache.size > 200) resolveCache.clear();
  }
  return result;
}

// ---------- Media download / ZIP ----------
function isSafeMediaUrl(url) {
  try {
    const u = new URL(url);
    return (
      u.protocol === "https:" &&
      (u.hostname.endsWith(".cdninstagram.com") || u.hostname.endsWith(".fbcdn.net"))
    );
  } catch {
    return false;
  }
}

async function fetchMedia(item) {
  if (!isSafeMediaUrl(item.url)) return null;
  const resp = await fetch(item.url, {
    headers: { "User-Agent": IG_HEADERS["User-Agent"] },
    signal: AbortSignal.timeout(60000),
  });
  return resp.ok ? resp : null;
}

const CRC_TABLE = (() => {
  const table = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c;
  }
  return table;
})();

function crc32(bytes) {
  let crc = -1;
  for (let i = 0; i < bytes.length; i++) {
    crc = (crc >>> 8) ^ CRC_TABLE[(crc ^ bytes[i]) & 0xff];
  }
  return (crc ^ -1) >>> 0;
}

// Minimal stored (uncompressed) ZIP — media files do not compress further.
function buildZip(files) {
  const encoder = new TextEncoder();
  const chunks = [];
  const central = [];
  let offset = 0;
  for (const file of files) {
    const name = encoder.encode(file.name);
    const crc = crc32(file.bytes);
    const local = new DataView(new ArrayBuffer(30));
    local.setUint32(0, 0x04034b50, true);
    local.setUint16(4, 20, true);
    local.setUint16(8, 0, true); // stored
    local.setUint32(14, crc, true);
    local.setUint32(18, file.bytes.length, true);
    local.setUint32(22, file.bytes.length, true);
    local.setUint16(26, name.length, true);
    chunks.push(new Uint8Array(local.buffer), name, file.bytes);

    const entry = new DataView(new ArrayBuffer(46));
    entry.setUint32(0, 0x02014b50, true);
    entry.setUint16(4, 20, true);
    entry.setUint16(6, 20, true);
    entry.setUint32(16, crc, true);
    entry.setUint32(20, file.bytes.length, true);
    entry.setUint32(24, file.bytes.length, true);
    entry.setUint16(28, name.length, true);
    entry.setUint32(42, offset, true);
    central.push(new Uint8Array(entry.buffer), name);
    offset += 30 + name.length + file.bytes.length;
  }
  const centralSize = central.reduce((sum, c) => sum + c.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, files.length, true);
  end.setUint16(10, files.length, true);
  end.setUint32(12, centralSize, true);
  end.setUint32(16, offset, true);
  return new Blob([...chunks, ...central, new Uint8Array(end.buffer)], {
    type: "application/zip",
  });
}

function extensionFor(item, contentType) {
  if (item.type === "video") return "mp4";
  if (contentType && contentType.includes("png")) return "png";
  if (contentType && contentType.includes("webp")) return "webp";
  return "jpg";
}

async function downloadResponse(request, shortcode, items) {
  if (items.length === 1) {
    const item = items[0];
    const mediaResp = await fetchMedia(item);
    if (!mediaResp) return fail(request, 502, "Media download failed. Please try again.", "media_fetch_failed");
    const length = Number(mediaResp.headers.get("Content-Length") || 0);
    if (length > MAX_SINGLE_BYTES) {
      return fail(request, 413, "This file is too large to download here.", "too_large");
    }
    const contentType =
      mediaResp.headers.get("Content-Type") ||
      (item.type === "video" ? "video/mp4" : "image/jpeg");
    const headers = {
      "Content-Type": contentType,
      "Content-Disposition": `attachment; filename="instadown-${shortcode}.${extensionFor(item, contentType)}"`,
      "Cache-Control": "no-store",
      ...corsHeaders(request),
    };
    if (length) headers["Content-Length"] = String(length);
    return new Response(mediaResp.body, { headers });
  }

  // Multi-item post -> one ZIP with every selected item, in post order.
  const files = [];
  let total = 0;
  for (let i = 0; i < items.length; i++) {
    const mediaResp = await fetchMedia(items[i]);
    if (!mediaResp) return fail(request, 502, "Media download failed. Please try again.", "media_fetch_failed");
    const bytes = new Uint8Array(await mediaResp.arrayBuffer());
    total += bytes.length;
    if (total > MAX_ZIP_BYTES) {
      return fail(request, 413, "These files are too large to download together.", "too_large");
    }
    const ext = extensionFor(items[i], mediaResp.headers.get("Content-Type"));
    files.push({ name: `instadown-${shortcode}-${i + 1}.${ext}`, bytes });
  }
  const zip = buildZip(files);
  return new Response(zip, {
    headers: {
      "Content-Type": "application/zip",
      "Content-Length": String(zip.size),
      "Content-Disposition": `attachment; filename="instadown-${shortcode}.zip"`,
      "Cache-Control": "no-store",
      ...corsHeaders(request),
    },
  });
}

// ---------- Request handling ----------
const ERROR_MESSAGES = {
  not_found: "Post not found. Please check the link.",
  private: "This account is private. Only public posts can be downloaded.",
  login_required:
    "Instagram is asking for login for this post right now. Please try again later.",
  no_media_or_login_wall:
    "Download failed. The post may be private, deleted or temporarily unavailable.",
  upstream_timeout: "Instagram took too long to respond. Please try again.",
};

async function handleResolveOrDownload(request, input, type, wantDownload) {
  const parsed = parseInstagramLink(input);
  if (!parsed) {
    return fail(
      request,
      400,
      "Please enter a valid public Instagram post or Reel link.",
      "invalid_url"
    );
  }
  if (type && !["video", "reels", "photo"].includes(type)) {
    return fail(request, 400, "Please select Video, Reels or Photo.", "invalid_type");
  }
  if (rateLimited(request)) {
    return fail(request, 429, "Too many requests. Please wait a minute and try again.", "rate_limited");
  }

  const result = await resolveMedia(parsed.shortcode, parsed.kind);
  if (result.error) {
    return fail(
      request,
      result.status,
      ERROR_MESSAGES[result.error] || "Download failed. Please try again later.",
      result.error
    );
  }

  if (!wantDownload) {
    return json(request, {
      success: true,
      shortcode: parsed.shortcode,
      count: result.items.length,
      items: result.items,
    });
  }

  let selected = result.items;
  if (type === "photo") selected = result.items.filter((i) => i.type === "image");
  if (type === "video" || type === "reels") {
    selected = result.items.filter((i) => i.type === "video");
  }
  if (!selected.length) {
    return fail(
      request,
      422,
      type === "photo"
        ? "This link does not contain a photo. Please check the selected tab."
        : "This link does not contain a video. Please check the selected tab.",
      "type_mismatch"
    );
  }
  return downloadResponse(request, parsed.shortcode, selected);
}

export default {
  async fetch(request) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      if (!allowedOrigin(request)) return new Response(null, { status: 403 });
      return new Response(null, { status: 204, headers: corsHeaders(request) });
    }

    if (url.pathname === "/" || url.pathname === "/health") {
      if (request.method !== "GET" && request.method !== "HEAD") {
        return fail(request, 405, "Method not allowed.", "method_not_allowed");
      }
      return json(request, {
        success: true,
        status: "ok",
        service: "instadown-worker",
        message: "InstaDown API is working!",
      });
    }

    if (url.pathname === "/resolve") {
      if (request.method !== "GET" && request.method !== "POST") {
        return fail(request, 405, "Method not allowed.", "method_not_allowed");
      }
      let input = url.searchParams.get("url") || "";
      let type = url.searchParams.get("type") || "";
      if (request.method === "POST") {
        const body = await request.json().catch(() => null);
        if (!body) return fail(request, 400, "Invalid request.", "invalid_json");
        input = body.url || input;
        type = body.type || type;
      }
      return handleResolveOrDownload(request, input, type, false);
    }

    if (url.pathname === "/download" || url.pathname === "/instagram/download") {
      if (request.method === "GET") {
        return handleResolveOrDownload(
          request,
          url.searchParams.get("url") || "",
          url.searchParams.get("type") || "",
          true
        );
      }
      if (request.method === "POST") {
        const body = await request.json().catch(() => null);
        if (!body) return fail(request, 400, "Invalid request.", "invalid_json");
        return handleResolveOrDownload(request, body.url || "", body.type || "", true);
      }
      return fail(request, 405, "Method not allowed.", "method_not_allowed");
    }

    return fail(request, 404, "Not found.", "not_found");
  },
};
