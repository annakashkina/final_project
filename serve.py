#!/usr/bin/env python3
import hashlib
import http.server
import hmac
import json
import glob
import html
import re
import secrets
import threading
import os
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import unquote

import records

try:
    from validator import fix_line_refs, extract_code_from_messages
    VALIDATOR_ENABLED = True
except ImportError:
    VALIDATOR_ENABLED = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Load .env file if present
env_path = os.path.join(BASE_DIR, ".env")
if not os.environ.get("CODEPROBE_NO_DOTENV") and os.path.exists(env_path):
    for line in open(env_path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ[k.strip()] = v.strip()

LLM_API_KEY = os.environ.get("LLM_API_KEY") or os.environ.get("GROQ_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL") or os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
LLM_API_URL = os.environ.get("LLM_API_URL") or os.environ.get("GROQ_URL", "https://api.groq.com/openai/v1/chat/completions")
DASHBOARD_SECRET = os.environ.get("DASHBOARD_SECRET") or secrets.token_urlsafe(32)
_DASHBOARD_SECRET_AUTOGEN = not os.environ.get("DASHBOARD_SECRET")

FEEDBACK_KEY = None
if os.environ.get("FEEDBACK_PUBLIC_KEY"):
    try:
        FEEDBACK_KEY = records.public_key(os.environ["FEEDBACK_PUBLIC_KEY"])
    except ValueError:
        print("Invalid FEEDBACK_PUBLIC_KEY. Feedback disabled.", file=sys.stderr)

# Unsloth Studio: if UNSLOTH_PASSWORD is set, authenticate at startup to get a JWT,
# then use it as the bearer token for the /v1/chat/completions endpoint.
UNSLOTH_PASSWORD = os.environ.get("UNSLOTH_PASSWORD", "")
UNSLOTH_USER = os.environ.get("UNSLOTH_USER", "unsloth")

def _unsloth_auth():
    """Authenticate with Unsloth Studio and return a JWT access token."""
    base = LLM_API_URL.rsplit("/v1", 1)[0]
    payload = json.dumps({"username": UNSLOTH_USER, "password": UNSLOTH_PASSWORD}).encode()
    req = urllib.request.Request(base + "/api/auth/login", data=payload,
                                headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read())
    return data.get("access_token") or data.get("token", "")

if UNSLOTH_PASSWORD:
    try:
        LLM_API_KEY = _unsloth_auth()
        LLM_MODEL = "active-model"
        print(f"Unsloth: authenticated, model={LLM_MODEL}", file=sys.stderr)
    except Exception as e:
        print(f"Unsloth auth failed: {e}", file=sys.stderr)

LLM_HEADERS = {"Content-Type": "application/json", "User-Agent": "CodeProbe/1.0"}
if LLM_API_KEY:
    LLM_HEADERS["Authorization"] = f"Bearer {LLM_API_KEY}"

# Fallback LLM (used when primary returns 429). URL/MODEL default to primary's
# so a different key on the same provider just works.
LLM_FALLBACK_API_KEY = os.environ.get("LLM_FALLBACK_API_KEY", "")
LLM_FALLBACK_API_URL = os.environ.get("LLM_FALLBACK_API_URL") or LLM_API_URL
LLM_FALLBACK_MODEL = os.environ.get("LLM_FALLBACK_MODEL") or LLM_MODEL
LLM_FALLBACK_HEADERS = {"Content-Type": "application/json", "User-Agent": "CodeProbe/1.0"}
if LLM_FALLBACK_API_KEY:
    LLM_FALLBACK_HEADERS["Authorization"] = f"Bearer {LLM_FALLBACK_API_KEY}"


def _llm_call(messages, llm_extra, use_fallback=False):
    """Call the LLM once. Returns (reply, error_info, model_used)."""
    if use_fallback:
        api_url, headers, model, label = LLM_FALLBACK_API_URL, LLM_FALLBACK_HEADERS, LLM_FALLBACK_MODEL, "fallback"
    else:
        api_url, headers, model, label = LLM_API_URL, LLM_HEADERS, LLM_MODEL, "primary"
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.7,
        "stream": False,
        **llm_extra,
    }).encode()
    req = urllib.request.Request(api_url, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            return result["choices"][0]["message"]["content"], None, model
    except urllib.error.HTTPError as e:
        # Upstream errors can contain copies of the learner's messages.
        print(f"LLM API ({label}) error status={e.code}", file=sys.stderr)
        return None, (e.code, "upstream error"), model
    except Exception as e:
        print(f"LLM API ({label}) error: {type(e).__name__}", file=sys.stderr)
        return None, (500, "upstream error"), model

DATA_DIR = os.path.join(BASE_DIR, "data")
USERS_FILE = os.path.join(DATA_DIR, "_users.json")

# Bot protection
BOT_UA_RE = re.compile(
    r"bot|crawl|spider|slurp|bingpreview|mediapartners|facebookexternalhit"
    r"|semrush|ahref|mj12|dotbot|bytespider|gptbot|claudebot|ccbot",
    re.IGNORECASE,
)
_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{32,64}$')
_INVITE_PATH_RE = re.compile(r'^/invite/[A-Za-z0-9_-]{1,64}$')
MAX_BODY = 256 * 1024  # 256KB
MAX_FEEDBACK_LEN = 5000
TRUSTED_PROXIES = {"127.0.0.1", "::1"}

# Thread lock for shared file/state access
_lock = threading.Lock()

# Rate limiting per bucket: {(bucket, ip): [timestamp, ...]}
_rate_hits = {}
RATE_LIMITS = {
    "chat":     (60,  3600),   # 60/hour — LLM spend
    "event":    (600, 3600),   # 600/hour — analytics
    "register": (20,  3600),   # 20/hour — token mint
    "key":      (300, 3600),   # verified once per page load
    "mutate":   (30,  3600),   # 30/hour — delete/export/feedback
}
RETENTION_DAYS = 90        # auto-delete inactive data after this many days

STATIC_ALLOWED_EXT = {
    ".html", ".css", ".js", ".mjs", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp",
    ".woff", ".woff2", ".ttf", ".otf",
}
STATIC_DIRS = {"lessons", "vendor"}

_TRACK_RE = re.compile(r'/\*\s*@codeprobe-track\s*\n(.*?)\*/', re.DOTALL)


def _template_page(filename, title):
    path = os.path.join(BASE_DIR, filename)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        tpl = f.read()
    return tpl.replace("{{TITLE}}", title).encode()


def _template_pages(specs):
    pages = {}
    for route, filename, title in specs:
        page = _template_page(filename, title)
        if page:
            pages[route] = page
    return pages


def _discover_tracks():
    """Scan lessons*.js for @codeprobe-track metadata, generate pages in memory."""
    track_tpl = os.path.join(BASE_DIR, "_track.html")
    landing_tpl = os.path.join(BASE_DIR, "_landing.html")
    with open(track_tpl) as f:
        track_html = f.read().replace("{{FEEDBACK_HIDDEN}}", "" if FEEDBACK_KEY else "hidden")
    with open(landing_tpl) as f:
        landing_html = f.read()

    pages = {}
    tracks = []

    for path in sorted(glob.glob(os.path.join(BASE_DIR, "lessons*.js"))):
        fname = os.path.basename(path)
        # lessons.js → "default", lessons_foo.js → "foo"
        if fname == "lessons.js":
            route = "default"
        else:
            route = fname.removeprefix("lessons_").removesuffix(".js")

        with open(path) as f:
            content = f.read()

        meta = {}
        m = _TRACK_RE.search(content)
        if m:
            try:
                meta = json.loads(m.group(1).strip())
            except json.JSONDecodeError:
                print(f"WARNING: bad @codeprobe-track JSON in {fname}", file=sys.stderr)

        title = meta.get("title", "codeprobe")
        page = track_html.replace("{{LESSONS_SRC}}", f"./{fname}").replace("{{TITLE}}", html.escape(title))
        pages[f"/{route}"] = page.encode()

        if "section" in meta:
            tracks.append({"route": route, **meta})

    tracks.sort(key=lambda t: t.get("order", 999))

    # Group by section, preserving first-seen order
    sections = {}
    for t in tracks:
        sections.setdefault(t["section"], []).append(t)

    cards_html = []
    for section, items in sections.items():
        cards_html.append(f'    <div class="section-label">{html.escape(section)}</div>')
        cards_html.append('    <div class="track-grid">')
        for t in items:
            icon = html.escape(t.get("icon", ""))
            name = html.escape(t.get("name", t["route"]))
            desc = html.escape(t.get("description", ""))
            meta_spans = "".join(f"<span>{html.escape(m)}</span>" for m in t.get("meta", []))
            cards_html.append(
                f'      <a class="track-card" href="/{html.escape(t["route"])}">\n'
                f'        <div class="track-card-head">\n'
                f'          <span class="track-icon">{icon}</span>\n'
                f'          <span class="track-name">{name}</span>\n'
                f'        </div>\n'
                f'        <div class="track-desc">{desc}</div>\n'
                f'        <div class="track-meta">{meta_spans}</div>\n'
                f'      </a>'
            )
        cards_html.append('    </div>')

    pages["/"] = landing_html.replace("{{TRACKS}}", "\n".join(cards_html)).encode()
    return pages

_PAGES = _discover_tracks()
_PAGES.update(_template_pages((
    ("/assessment", "_assessment.html", "C Comprehension Test"),
    ("/daily", "_daily.html", "Daily Quiz"),
)))
_INVITE_PAGE = _template_page("_invite.html", "CodeProbe Invite")


def valid_uid(uid):
    return bool(_UUID_RE.match(uid))


def is_bot(ua):
    return bool(BOT_UA_RE.search(ua or ""))


def valid_token(tok):
    return bool(tok) and bool(_TOKEN_RE.match(tok))


def valid_invite_path(path):
    return bool(_INVITE_PATH_RE.match(path))


def mint_token():
    return secrets.token_urlsafe(32)


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _authorized(meta, token):
    if not meta or not valid_token(token):
        return False
    # Legacy accounts are upgraded on the next registry write.
    if "token" in meta:
        return hmac.compare_digest(meta["token"], token)
    return hmac.compare_digest(meta.get("token_hash", ""), _token_hash(token))


def verify_token(uid, presented):
    if not valid_uid(uid) or not valid_token(presented):
        return False
    with _lock:
        return _authorized(load_users().get(uid), presented)


def register_uid(uid):
    """Trust-on-first-use: mint a token for a new uid. Returns token, or None
    if uid already has a token (prevents hijacking a registered account)."""
    if not valid_uid(uid):
        return None
    with _lock:
        users = load_users()
        if uid in users or any(path.exists() for path in user_files(uid)):
            return None
        token = mint_token()
        users[uid] = {"first_seen": int(time.time() * 1000), "token_hash": _token_hash(token)}
        save_users(users)
        return token


def check_rate(bucket, ip):
    """Returns True if under limit for (bucket, ip)."""
    limit, window = RATE_LIMITS.get(bucket, (60, 3600))
    with _lock:
        now = time.time()
        key = (bucket, ip)
        hits = _rate_hits.get(key, [])
        hits = [t for t in hits if now - t < window]
        if len(hits) >= limit:
            _rate_hits[key] = hits
            return False
        hits.append(now)
        _rate_hits[key] = hits
        return True


def validate_messages(messages):
    """Validate chat messages array. Returns error string or None."""
    if not isinstance(messages, list) or len(messages) == 0:
        return "messages must be a non-empty array"
    if len(messages) > 60:
        return "too many messages"
    allowed_roles = {"system", "user", "assistant"}
    system_count = 0
    total_chars = 0
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or "role" not in m or "content" not in m:
            return "invalid message format"
        if not isinstance(m["role"], str) or not isinstance(m["content"], str):
            return "message role and content must be strings"
        if m["role"] not in allowed_roles:
            return f"invalid role: {m['role']}"
        if m["role"] == "system":
            system_count += 1
            if i != 0:
                return "system message must be first"
        total_chars += len(m.get("content", ""))
    if system_count > 1:
        return "only one system message allowed"
    if total_chars > 60000:
        return "messages too large"
    return None


def get_real_ip(handler):
    """Client IP. Trust X-Forwarded-For only when direct peer is a trusted proxy
    (Caddy on localhost). Otherwise the peer IP wins — prevents XFF spoofing."""
    peer = handler.client_address[0]
    if peer in TRUSTED_PROXIES:
        forwarded = handler.headers.get("X-Forwarded-For", "")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if re.match(r"^[0-9a-fA-F:.]{2,45}$", first):
                return first
    return peer


def ensure_data_dir():
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)


def user_paths(uid, kind):
    stem = uid if kind == "events" else uid + "_chat"
    return Path(DATA_DIR, stem + ".jsonl"), Path(DATA_DIR, stem + ".enc.jsonl")


def user_files(uid):
    return [path for kind in ("events", "chats") for path in user_paths(uid, kind)]


def bind_key(uid, token, encoded, key):
    """Pin the first authenticated key before migrating any legacy data."""
    with _lock:
        users = load_users()
        meta = users.get(uid)
        if not _authorized(meta, token):
            return 403
        if "public_key" in meta:
            if meta["public_key"] != encoded:
                return 409
        else:
            meta["public_key"] = encoded
            save_users(users)
        for kind in ("events", "chats"):
            records.migrate(*user_paths(uid, kind), key, uid, kind)
    return 200


def saving_key(users, uid, token):
    """Caller holds _lock. Never mix old plaintext and new encrypted logs."""
    meta = users.get(uid)
    if not _authorized(meta, token) or not meta.get("public_key"):
        return None
    if any(user_paths(uid, kind)[0].exists() for kind in ("events", "chats")):
        return None
    return records.public_key(meta["public_key"])


def save_record(uid, token, kind, record):
    # An LLM call may finish after deletion. Recheck ownership under the write lock.
    with _lock:
        users = load_users()
        key = saving_key(users, uid, token)
        if key is None:
            return False
        if "consent_ts" not in users[uid]:
            users[uid]["consent_ts"] = int(time.time() * 1000)
            save_users(users)
        records.append(user_paths(uid, kind)[1], key, uid, kind, record)
        return True


def migrate_feedback():
    legacy_feedback = Path(DATA_DIR, "_feedback.jsonl")
    if legacy_feedback.exists():
        if FEEDBACK_KEY:
            records.migrate(legacy_feedback, Path(DATA_DIR, "_feedback.enc.jsonl"),
                            FEEDBACK_KEY, "owner", "feedback")
        else:
            print("Legacy plaintext feedback remains. Configure FEEDBACK_PUBLIC_KEY to migrate it.",
                  file=sys.stderr)


def cleanup_expired_data():
    """Delete both encrypted and unmigrated logs after inactivity."""
    if not os.path.exists(DATA_DIR):
        return
    cutoff = time.time() - (RETENTION_DAYS * 86400)
    with _lock:
        users = load_users()
        expired = []
        for uid, meta in users.items():
            if not valid_uid(uid):
                continue
            paths = [path for path in user_files(uid) if path.exists()]
            # Keep a newly bound identity even if no first event arrived yet.
            default = meta.get("first_seen", 0) / 1000 if meta.get("public_key") else 0
            if max((path.stat().st_mtime for path in paths), default=default) < cutoff:
                expired.append(uid)
                for path in paths:
                    path.unlink()
        for uid in expired:
            del users[uid]
        if expired:
            save_users(users)
            print(f"Retention cleanup: removed {len(expired)} inactive users", file=sys.stderr)


def schedule_cleanup():
    """Run cleanup on startup and every 24 hours."""
    try:
        cleanup_expired_data()
    except Exception as e:
        print(f"Retention cleanup error: {e}", file=sys.stderr)
    timer = threading.Timer(86400, schedule_cleanup)
    timer.daemon = True
    timer.start()


def load_users():
    if os.path.exists(USERS_FILE):
        with open(USERS_FILE) as f:
            return json.load(f)
    return {}


def save_users(users):
    ensure_data_dir()
    for meta in users.values():
        if "token" in meta:
            meta["token_hash"] = _token_hash(meta.pop("token"))
    with records.atomic_write(USERS_FILE) as f:
        json.dump(users, f, indent=2)


def _is_static_safe(rel_path):
    # Apply the same URL decoding as SimpleHTTPRequestHandler before filtering.
    rel_path = unquote(rel_path)
    if not rel_path:
        return True
    if "\x00" in rel_path or "\\" in rel_path or "%" in rel_path:
        return False
    parts = rel_path.split("/")
    if any(not part or part.startswith(".") for part in parts):
        return False
    if len(parts) > 1 and parts[0] not in STATIC_DIRS:
        return False
    if parts[-1].startswith("_") or "#" in rel_path:
        return False
    return os.path.splitext(parts[-1])[1].lower() in STATIC_ALLOWED_EXT


class Handler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _dashboard_ok(self):
        """Constant-time check that the path carries the dashboard secret."""
        # Path form: /dashboard/<secret> OR ?key=<secret>
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        supplied = params.get("key", "")
        if not supplied and self.path.startswith("/dashboard/"):
            supplied = self.path.split("/dashboard/", 1)[1].split("?", 1)[0]
        if not supplied:
            return False
        return hmac.compare_digest(supplied, DASHBOARD_SECRET)

    def do_GET(self):
        if self.path.startswith("/dashboard/"):
            if not self._dashboard_ok():
                self._json_response(403, {"error": "forbidden"})
                return
            dash_path = os.path.join(BASE_DIR, "dashboard.html")
            with open(dash_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        elif self.path.startswith("/api/users"):
            if not self._dashboard_ok():
                self._json_response(403, {"error": "forbidden"})
                return
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            try:
                min_events = int(params.get("min_events", 0))
            except ValueError:
                self._json_response(400, {"error": "invalid minimum"})
                return
            result = []
            with _lock:
                for uid, meta in load_users().items():
                    if not valid_uid(uid):
                        continue
                    count = last_ts = 0
                    for path in user_paths(uid, "events"):
                        if path.exists():
                            with path.open("rb") as events:
                                count += sum(1 for line in events if line.strip())
                            last_ts = max(last_ts, int(path.stat().st_mtime * 1000))
                    if count >= min_events:
                        result.append({
                            "uid": uid, "first_seen": meta.get("first_seen", 0),
                            "consent_ts": meta.get("consent_ts", 0),
                            "events": count, "last_ts": last_ts,
                        })
            result.sort(key=lambda u: u["last_ts"], reverse=True)
            self._json_response(200, result)

        elif self.path.startswith("/api/timeline"):
            # Retire this view for old clients too, including unmigrated accounts.
            self._json_response(410, {"error": "learner timelines are private"})

        elif self.path == "/api/export":
            uid = self.headers.get("X-UID", "")
            token = self.headers.get("X-Token", "")
            if not verify_token(uid, token):
                self._json_response(403, {"error": "forbidden"})
                return
            if not check_rate("mutate", get_real_ip(self)):
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            try:
                with _lock:
                    if not saving_key(load_users(), uid, token):
                        self._json_response(409, {"error": "encryption key required"})
                        return
                    result = {"uid": uid}
                    for kind in ("events", "chats"):
                        result[kind] = records.read(user_paths(uid, kind)[1])
            except (ValueError, OSError):
                self._json_response(500, {"error": "could not read encrypted records"})
                return
            self._json_response(200, result)

        elif self.path == "/privacy":
            priv_path = os.path.join(BASE_DIR, "privacy.html")
            if os.path.exists(priv_path):
                with open(priv_path, "rb") as f:
                    content = f.read()
            else:
                content = b"<html><body><h1>Privacy</h1><p>Privacy policy not found.</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        elif self.path == "/whoami":
            who_path = os.path.join(BASE_DIR, "whoami.html")
            with open(who_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        elif self.path.split("?")[0] in _PAGES:
            self._serve_page_route()

        elif valid_invite_path(self.path.split("?", 1)[0]):
            self._serve_html(_INVITE_PAGE)

        elif self._allow_static():
            super().do_GET()

    def _allow_static(self):
        rel = self.path.split("?", 1)[0][1:]
        if not rel or not _is_static_safe(rel):
            self.send_error(404)
            return False
        path = Path(self.translate_path(self.path))
        root = Path(self.directory).resolve()
        if not path.is_file() or path.resolve() != root / unquote(rel):
            self.send_error(404)
            return False
        return True

    def do_HEAD(self):
        if self._allow_static():
            super().do_HEAD()

    def do_POST(self):
        try:
            self._post()
        except (ValueError, OSError):
            self._json_response(500, {"error": "could not save encrypted data"})

    def _post(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0:
                raise ValueError
        except ValueError:
            self.close_connection = True
            self._json_response(400, {"error": "invalid content length"})
            return
        if length > MAX_BODY:
            self.close_connection = True
            self._json_response(413, {"error": "request too large"})
            return

        ua = self.headers.get("User-Agent", "")
        if is_bot(ua):
            if length:
                self.rfile.read(length)  # drain body for HTTP/1.1 keep-alive
            self._json_response(403, {"error": "forbidden"})
            return

        uid = self.headers.get("X-UID", "")
        token = self.headers.get("X-Token", "")

        # /api/register is unauth'd (TOFU) — handle before token check
        if self.path == "/api/register":
            if length:
                self.rfile.read(length)  # drain body
            if not check_rate("register", get_real_ip(self)):
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            if not valid_uid(uid):
                self._json_response(400, {"error": "invalid uid"})
                return
            new_tok = register_uid(uid)
            if not new_tok:
                self._json_response(409, {"error": "already registered"})
                return
            self._json_response(200, {"token": new_tok})
            return

        # All other /api/* endpoints require a valid token
        if self.path.startswith("/api/"):
            if not verify_token(uid, token):
                if length:
                    self.rfile.read(length)  # drain body for HTTP/1.1 keep-alive
                self._json_response(403, {"error": "invalid token"})
                return

        if self.path == "/api/key":
            body = self.rfile.read(length)
            if not check_rate("key", get_real_ip(self)):
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            try:
                request = json.loads(body)
                if not isinstance(request, dict) or request.keys() != {"public_key"}:
                    raise ValueError
                key = records.public_key(request["public_key"])
            except ValueError:
                self._json_response(400, {"error": "invalid public key"})
                return
            status = bind_key(uid, token, request["public_key"], key)
            if status == 200:
                self._json_response(200, {"ok": True})
            else:
                self._json_response(status, {"error": "key or account mismatch"})
            return

        if self.path == "/api/chat":
            if not check_rate("chat", get_real_ip(self)):
                if length:
                    self.rfile.read(length)
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            try:
                body = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, ValueError):
                self._json_response(400, {"error": "invalid json"})
                return
            if not isinstance(body, dict) or "messages" not in body:
                self._json_response(400, {"error": "messages required"})
                return
            msg_err = validate_messages(body["messages"])
            if msg_err:
                self._json_response(400, {"error": msg_err})
                return

            saving = self.headers.get("X-Mode", "") == "saving"

            if saving:
                with _lock:
                    ready = saving_key(load_users(), uid, token) is not None
                if not ready:
                    self._json_response(409, {"error": "encryption key required"})
                    return

            msgs = body["messages"]
            if UNSLOTH_PASSWORD and len(msgs) == 1 and msgs[0]["role"] == "system":
                msgs = msgs + [{"role": "user", "content": "Begin."}]

            llm_extra = {}
            if UNSLOTH_PASSWORD:
                llm_extra["enable_thinking"] = False

            # First attempt on primary
            reply, error_info, used_model = _llm_call(msgs, llm_extra, use_fallback=False)

            # On 429, switch to fallback for the rest of this request
            use_fallback = False
            if error_info and error_info[0] == 429 and LLM_FALLBACK_API_KEY:
                print("LLM API: primary rate-limited, switching to fallback", file=sys.stderr)
                use_fallback = True
                reply, error_info, used_model = _llm_call(msgs, llm_extra, use_fallback=True)

            # Retry once if error or too-short reply (~50 tokens ≈ 40 words)
            # Skip short-reply check when caller expects a short response (e.g. assessment grading)
            expect_short = body.get("expect_short", False)
            needs_retry = error_info is not None or (not expect_short and reply is not None and len(reply.split()) < 40)
            used_messages = body["messages"]

            if needs_retry:
                if saving:
                    failed_record = {
                        "ts": int(time.time() * 1000),
                        "model": used_model,
                        "messages": body["messages"],
                        "reply": reply,
                        "error": error_info[1] if error_info else None,
                        "failed": True,
                    }
                    if not save_record(uid, token, "chats", failed_record):
                        self._json_response(409, {"error": "saving unavailable"})
                        return
                    retry_evt = {
                        "type": "tutor_retry",
                        "ts": int(time.time() * 1000),
                        "reason": "error" if error_info else "too_short",
                        "original": reply,
                    }
                    if not save_record(uid, token, "events", retry_evt):
                        self._json_response(409, {"error": "saving unavailable"})
                        return

                # Retry after 1s with trailing space on last message to avoid caching
                time.sleep(1)
                retry_msgs = [dict(m) for m in body["messages"]]
                if UNSLOTH_PASSWORD and len(retry_msgs) == 1 and retry_msgs[0]["role"] == "system":
                    retry_msgs.append({"role": "user", "content": "Begin."})
                if retry_msgs:
                    retry_msgs[-1]["content"] += " "

                reply, error_info, used_model = _llm_call(retry_msgs, llm_extra, use_fallback=use_fallback)

                # If the retry hit 429 on primary, give fallback one shot
                if error_info and error_info[0] == 429 and not use_fallback and LLM_FALLBACK_API_KEY:
                    print("LLM API: retry rate-limited on primary, switching to fallback", file=sys.stderr)
                    use_fallback = True
                    reply, error_info, used_model = _llm_call(retry_msgs, llm_extra, use_fallback=True)

                if not error_info:
                    used_messages = retry_msgs

            # Return error if still failing after retry
            if error_info:
                self._json_response(error_info[0], {"error": error_info[1]})
                return

            # Validate and fix line references before sending to student
            if VALIDATOR_ENABLED:
                code = extract_code_from_messages(body["messages"])
                if code:
                    reply = fix_line_refs(reply, code)

            # Log final exchange to chat history (only in saving mode)
            if saving:
                chat_record = {
                    "ts": int(time.time() * 1000),
                    "model": used_model,
                    "messages": used_messages,
                    "reply": reply,
                }
                if not save_record(uid, token, "chats", chat_record):
                    self._json_response(409, {"error": "saving unavailable"})
                    return
            self._json_response(200, {"reply": reply})

        elif self.path == "/api/event":
            # Only log events when student is in saving mode
            if self.headers.get("X-Mode", "") != "saving":
                if length:
                    self.rfile.read(length)  # drain body for HTTP/1.1
                self._json_response(200, {"ok": True})
                return
            if not check_rate("event", get_real_ip(self)):
                if length:
                    self.rfile.read(length)
                self._json_response(429, {"error": "rate limit exceeded"})
                return

            body = self.rfile.read(length) if length else b"{}"
            try:
                evt_data = json.loads(body)
                if not isinstance(evt_data, dict):
                    raise ValueError
            except ValueError:
                self._json_response(400, {"error": "invalid json"})
                return
            if not save_record(uid, token, "events", evt_data):
                self._json_response(409, {"error": "encryption key required"})
                return
            self._json_response(200, {"ok": True})

        elif self.path == "/api/delete":
            if length:
                self.rfile.read(length)  # drain body for HTTP/1.1
            # Token already verified by the gate above; also rate-limit.
            if not check_rate("mutate", get_real_ip(self)):
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            ensure_data_dir()
            with _lock:
                users = load_users()
                if not _authorized(users.get(uid), token):
                    self._json_response(403, {"error": "forbidden"})
                    return
                for path in user_files(uid):
                    path.unlink(missing_ok=True)
                del users[uid]
                save_users(users)
            self._json_response(200, {"ok": True})

        elif self.path == "/api/feedback":
            if not check_rate("mutate", get_real_ip(self)):
                if length:
                    self.rfile.read(length)
                self._json_response(429, {"error": "rate limit exceeded"})
                return
            body = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(body)
            except (json.JSONDecodeError, ValueError):
                self._json_response(400, {"error": "invalid json"})
                return
            if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                self._json_response(400, {"error": "text required"})
                return
            text = data["text"].strip()
            if not text:
                self._json_response(400, {"error": "text required"})
                return
            if len(text) > MAX_FEEDBACK_LEN:
                self._json_response(413, {"error": "feedback too long"})
                return
            if FEEDBACK_KEY is None:
                self._json_response(503, {"error": "feedback is disabled"})
                return
            ensure_data_dir()
            record = {"ts": int(time.time() * 1000), "text": text, "lesson": data.get("lesson")}
            with _lock:
                records.append(Path(DATA_DIR, "_feedback.enc.jsonl"), FEEDBACK_KEY,
                               "owner", "feedback", record)
            self._json_response(200, {"ok": True})

        else:
            if length:
                self.rfile.read(length)  # drain body for HTTP/1.1 keep-alive
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def _serve_page_route(self):
        """Serve a generated HTML page from memory."""
        route = self.path.split("?")[0]
        self._serve_html(_PAGES.get(route))

    def _serve_html(self, content):
        if not content:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _json_response(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # Security headers on every response (safe on JSON + HTML + static)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        path_only = getattr(self, "path", "").split("?", 1)[0]
        if path_only.endswith(".html") or "." not in path_only.rsplit("/", 1)[-1] or path_only.startswith("/dashboard") or path_only == "/privacy":
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "font-src 'self' data:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'; "
                "base-uri 'self'",
            )
        super().end_headers()

    def do_OPTIONS(self):
        # Same-origin only — no CORS needed; respond minimal
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        # Never log IPs, dashboard keys or query strings.
        if getattr(self, "path", "").startswith("/api/") and len(args) >= 2:
            print(f"{self.command} API {args[1]}", file=sys.stderr)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
    os.chdir(BASE_DIR)
    print(f"codeprobe at http://localhost:{port}")
    if _DASHBOARD_SECRET_AUTOGEN:
        print(
            "WARNING: DASHBOARD_SECRET env var not set — generated an ephemeral "
            "random secret. Set DASHBOARD_SECRET to a persistent value in production.",
            file=sys.stderr,
        )
        print(f"Dashboard at http://localhost:{port}/dashboard/{DASHBOARD_SECRET}")
    else:
        preview = DASHBOARD_SECRET[:4] + "…" if len(DASHBOARD_SECRET) > 4 else "…"
        print(f"Dashboard at http://localhost:{port}/dashboard/<DASHBOARD_SECRET={preview}>")
    print(f"Using model: {LLM_MODEL}")
    print(f"API: {LLM_API_URL}")
    if LLM_FALLBACK_API_KEY:
        print(f"Fallback model: {LLM_FALLBACK_MODEL}")
        print(f"Fallback API: {LLM_FALLBACK_API_URL}")
    ensure_data_dir()
    migrate_feedback()
    schedule_cleanup()
    server = http.server.ThreadingHTTPServer(("", port), Handler)
    server.request_queue_size = 64
    server.socket.listen(64)
    server.serve_forever()
