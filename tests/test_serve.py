"""Tests for serve.py — codeprobe backend.

Covers: authentication (TOFU), rate limiting, input validation, static file
security, bot detection, API endpoints (register, chat, event, feedback,
export, delete, dashboard), data retention, and security headers.

Run:  python3 -m pytest test_serve.py -v
"""

import base64
import subprocess
from pathlib import Path
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Never use the developer's LLM or feedback settings.
os.environ["CODEPROBE_NO_DOTENV"] = "1"
os.environ["UNSLOTH_PASSWORD"] = ""
os.environ["FEEDBACK_PUBLIC_KEY"] = ""
os.environ["LLM_API_KEY"] = "test-key"
os.environ["LLM_API_URL"] = "http://localhost:19999/v1/chat/completions"
os.environ["LLM_MODEL"] = "test-model"
os.environ["DASHBOARD_SECRET"] = "test-dashboard-secret"

import serve
from tools.read_feedback import read_feedback


def spki(private):
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode()


def decrypt(private, row, uid, kind):
    secret = private.decrypt(base64.b64decode(row["key"]), padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return json.loads(AESGCM(secret).decrypt(
        base64.b64decode(row["iv"]), base64.b64decode(row["ciphertext"]),
        f"codeprobe:v1:{uid}:{kind}".encode()))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TEST_UID = "11111111-1111-1111-1111-111111111111"
TEST_UID_2 = "22222222-2222-2222-2222-222222222222"
INVALID_UID = "not-a-uuid"
DASHBOARD_SECRET = "test-dashboard-secret"


class _ClosingHTTPConnection(http.client.HTTPConnection):
    def request(self, method, url, body=None, headers=None, *, encode_chunked=False):
        headers = dict(headers or {})
        if not any(k.lower() == "connection" for k in headers):
            headers["Connection"] = "close"
        return super().request(method, url, body=body, headers=headers, encode_chunked=encode_chunked)


def _fresh_data_dir():
    """Create a fresh temp data dir and point serve at it."""
    d = tempfile.mkdtemp(prefix="codeprobe_test_")
    serve.DATA_DIR = d
    serve.USERS_FILE = os.path.join(d, "_users.json")
    return d


def _reset_rate_limits():
    serve._rate_hits.clear()


def _register(uid=TEST_UID):
    """Register a UID and return the token."""
    tok = serve.register_uid(uid)
    assert tok is not None, f"register_uid({uid}) returned None"
    return tok


# ---------------------------------------------------------------------------
# Unit tests — pure functions, no server needed
# ---------------------------------------------------------------------------

class TestValidUID(unittest.TestCase):
    def test_valid(self):
        assert serve.valid_uid(TEST_UID)
        assert serve.valid_uid("abcdef01-2345-6789-abcd-ef0123456789")

    def test_invalid(self):
        assert not serve.valid_uid("")
        assert not serve.valid_uid("not-a-uuid")
        assert not serve.valid_uid("11111111-1111-1111-1111-11111111111")  # too short
        assert not serve.valid_uid("11111111-1111-1111-1111-1111111111111")  # too long
        assert not serve.valid_uid("GGGGGGGG-1111-1111-1111-111111111111")  # bad hex


class TestIsBot(unittest.TestCase):
    def test_bots(self):
        assert serve.is_bot("Googlebot/2.1")
        assert serve.is_bot("Mozilla/5.0 (compatible; Bingbot/2.0)")
        assert serve.is_bot("GPTBot")
        assert serve.is_bot("ClaudeBot/1.0")
        assert serve.is_bot("CCBot/2.0")

    def test_normal_agents(self):
        assert not serve.is_bot("Mozilla/5.0 (Macintosh; Intel Mac OS X)")
        assert not serve.is_bot("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
        assert not serve.is_bot("")


class TestValidToken(unittest.TestCase):
    def test_valid(self):
        tok = serve.mint_token()
        assert serve.valid_token(tok)

    def test_invalid(self):
        assert not serve.valid_token("")
        assert not serve.valid_token(None)
        assert not serve.valid_token("short")
        assert not serve.valid_token("has spaces in the token value here!!")


class TestValidateMessages(unittest.TestCase):
    def test_valid_single_user(self):
        msgs = [{"role": "user", "content": "hello"}]
        assert serve.validate_messages(msgs) is None

    def test_valid_system_then_user(self):
        msgs = [
            {"role": "system", "content": "You are a tutor."},
            {"role": "user", "content": "Hi"},
        ]
        assert serve.validate_messages(msgs) is None

    def test_valid_full_conversation(self):
        msgs = [
            {"role": "system", "content": "prompt"},
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ]
        assert serve.validate_messages(msgs) is None

    def test_empty(self):
        assert serve.validate_messages([]) is not None

    def test_not_list(self):
        assert serve.validate_messages("hello") is not None

    def test_too_many(self):
        msgs = [{"role": "user", "content": f"msg {i}"} for i in range(61)]
        assert serve.validate_messages(msgs) is not None

    def test_missing_role(self):
        msgs = [{"content": "hello"}]
        assert serve.validate_messages(msgs) is not None

    def test_missing_content(self):
        msgs = [{"role": "user"}]
        assert serve.validate_messages(msgs) is not None

    def test_invalid_role(self):
        msgs = [{"role": "admin", "content": "hello"}]
        assert serve.validate_messages(msgs) is not None

    def test_system_not_first(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "prompt"},
        ]
        assert serve.validate_messages(msgs) is not None

    def test_multiple_system(self):
        msgs = [
            {"role": "system", "content": "p1"},
            {"role": "system", "content": "p2"},
        ]
        assert serve.validate_messages(msgs) is not None

    def test_too_large(self):
        msgs = [{"role": "user", "content": "x" * 61000}]
        assert serve.validate_messages(msgs) is not None


class TestStaticSafety(unittest.TestCase):
    def test_allowed(self):
        assert serve._is_static_safe("app.js")
        assert serve._is_static_safe("style.css")
        assert serve._is_static_safe("vendor/highlight.js")
        assert serve._is_static_safe("lessons/c.js")
        assert serve._is_static_safe("")  # index

    def test_denied_extensions(self):
        assert not serve._is_static_safe("serve.py")
        assert not serve._is_static_safe("validator.py")
        assert not serve._is_static_safe(".env")
        assert not serve._is_static_safe("validator_model.pkl")
        assert not serve._is_static_safe("data/user.jsonl")
        assert not serve._is_static_safe("deploy/setup.sh")
        assert not serve._is_static_safe("validator_model.pkl.sig")

    def test_path_traversal(self):
        assert not serve._is_static_safe("../etc/passwd")
        assert not serve._is_static_safe("foo/../../../etc/passwd")
        assert not serve._is_static_safe("/etc/passwd")

    def test_null_byte(self):
        assert not serve._is_static_safe("app.js\x00.html")

    def test_backslash(self):
        assert not serve._is_static_safe("foo\\bar.js")

    def test_dotfiles(self):
        assert not serve._is_static_safe(".git/config")
        assert not serve._is_static_safe(".env.example")

    def test_denied_data_prefix(self):
        assert not serve._is_static_safe("data/something.json")

    def test_denied_specific_files(self):
        assert not serve._is_static_safe("_users.json")


class TestInvitePath(unittest.TestCase):
    def test_valid_invite_path(self):
        assert serve.valid_invite_path("/invite/spring-2026_A")

    def test_invalid_invite_path(self):
        assert not serve.valid_invite_path("/invite/")
        assert not serve.valid_invite_path("/invite/code/extra")
        assert not serve.valid_invite_path("/invite/<script>")


# ---------------------------------------------------------------------------
# TOFU authentication
# ---------------------------------------------------------------------------

class TestTOFU(unittest.TestCase):
    def setUp(self):
        self._data_dir = _fresh_data_dir()
        _reset_rate_limits()

    def tearDown(self):
        shutil.rmtree(self._data_dir, ignore_errors=True)

    def test_register_and_verify(self):
        tok = _register()
        assert serve.verify_token(TEST_UID, tok)

    def test_verify_wrong_token(self):
        _register()
        assert not serve.verify_token(TEST_UID, "wrong-token-that-is-long-enough-here")

    def test_verify_unregistered_uid(self):
        assert not serve.verify_token(TEST_UID, "some-token-long-enough-for-regex")

    def test_double_register_returns_none(self):
        _register()
        second = serve.register_uid(TEST_UID)
        assert second is None

    def test_register_invalid_uid(self):
        assert serve.register_uid(INVALID_UID) is None

    def test_different_users_different_tokens(self):
        t1 = _register(TEST_UID)
        t2 = _register(TEST_UID_2)
        assert t1 != t2
        assert serve.verify_token(TEST_UID, t1)
        assert serve.verify_token(TEST_UID_2, t2)
        assert not serve.verify_token(TEST_UID, t2)
        assert not serve.verify_token(TEST_UID_2, t1)

    def test_verify_invalid_uid_format(self):
        assert not serve.verify_token(INVALID_UID, "some-token-long-enough-for-regex")

    def test_verify_empty_token(self):
        _register()
        assert not serve.verify_token(TEST_UID, "")

    def test_token_persists_across_loads(self):
        tok = _register()
        users = serve.load_users()
        assert TEST_UID in users
        assert "token_hash" in users[TEST_UID]
        assert tok not in Path(serve.USERS_FILE).read_text()
        assert serve.verify_token(TEST_UID, tok)
        assert "first_seen" in users[TEST_UID]


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

class TestRateLimiting(unittest.TestCase):
    def setUp(self):
        _reset_rate_limits()

    def test_under_limit(self):
        for _ in range(5):
            assert serve.check_rate("chat", "1.2.3.4")

    def test_hit_limit(self):
        limit, _ = serve.RATE_LIMITS["register"]
        for _ in range(limit):
            assert serve.check_rate("register", "1.2.3.4")
        assert not serve.check_rate("register", "1.2.3.4")

    def test_separate_ips(self):
        limit, _ = serve.RATE_LIMITS["register"]
        for _ in range(limit):
            serve.check_rate("register", "1.1.1.1")
        assert not serve.check_rate("register", "1.1.1.1")
        assert serve.check_rate("register", "2.2.2.2")

    def test_separate_buckets(self):
        limit, _ = serve.RATE_LIMITS["register"]
        for _ in range(limit):
            serve.check_rate("register", "1.1.1.1")
        assert not serve.check_rate("register", "1.1.1.1")
        assert serve.check_rate("chat", "1.1.1.1")


# ---------------------------------------------------------------------------
# Data retention
# ---------------------------------------------------------------------------

class TestRetention(unittest.TestCase):
    def setUp(self):
        self._data_dir = _fresh_data_dir()
        _reset_rate_limits()

    def tearDown(self):
        shutil.rmtree(self._data_dir, ignore_errors=True)

    def test_cleanup_expired(self):
        tok = _register()
        event_file = os.path.join(serve.DATA_DIR, f"{TEST_UID}.jsonl")
        with open(event_file, "w") as f:
            f.write('{"type":"test","ts":1}\n')
        old_time = time.time() - (serve.RETENTION_DAYS + 1) * 86400
        os.utime(event_file, (old_time, old_time))

        serve.cleanup_expired_data()

        assert not os.path.exists(event_file)
        users = serve.load_users()
        assert TEST_UID not in users

    def test_keep_recent(self):
        tok = _register()
        event_file = os.path.join(serve.DATA_DIR, f"{TEST_UID}.jsonl")
        with open(event_file, "w") as f:
            f.write('{"type":"test","ts":1}\n')

        serve.cleanup_expired_data()

        assert os.path.exists(event_file)
        users = serve.load_users()
        assert TEST_UID in users

    def test_cleanup_no_files(self):
        _register()
        serve.cleanup_expired_data()
        users = serve.load_users()
        assert TEST_UID not in users


# ---------------------------------------------------------------------------
# Integration tests — actual HTTP server
# ---------------------------------------------------------------------------

def _start_test_server():
    """Start a threaded HTTP server on a random port. Returns (server, port)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


class TestHTTPEndpoints(unittest.TestCase):
    """Integration tests using a real HTTP server."""

    @classmethod
    def setUpClass(cls):
        cls._data_dir = _fresh_data_dir()
        cls.server, cls.port = _start_test_server()
        cls.learner = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.owner = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls._data_dir, ignore_errors=True)

    def setUp(self):
        _reset_rate_limits()
        serve.FEEDBACK_KEY = self.owner.public_key()
        # Clean data dir between tests
        for f in os.listdir(serve.DATA_DIR):
            fp = os.path.join(serve.DATA_DIR, f)
            if os.path.isfile(fp):
                os.remove(fp)

    def _conn(self):
        return _ClosingHTTPConnection("127.0.0.1", self.port)

    def _register_via_http(self, uid=TEST_UID):
        conn = self._conn()
        conn.request("POST", "/api/register", headers={
            "Content-Type": "application/json",
            "X-UID": uid,
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        return resp.status, body

    def _request(self, path, token, data=None, uid=TEST_UID, mode="saving"):
        conn = self._conn()
        headers = {"X-UID": uid, "X-Token": token, "X-Mode": mode,
                   "Content-Type": "application/json"}
        body = json.dumps(data) if data is not None else None
        conn.request("GET" if data is None else "POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        result = json.loads(resp.read())
        conn.close()
        return resp.status, result

    def _bind(self, token, uid=TEST_UID, private=None):
        status, result = self._request("/api/key", token,
                                       {"public_key": spki(private or self.learner)}, uid)
        assert status == 200, result

    # --- /api/register ---

    def test_register_success(self):
        status, body = self._register_via_http()
        assert status == 200
        assert "token" in body
        assert len(body["token"]) >= 32

    def test_register_duplicate(self):
        self._register_via_http()
        status, body = self._register_via_http()
        assert status == 409
        assert "already" in body.get("error", "")

    def test_register_invalid_uid(self):
        status, body = self._register_via_http("bad-uid")
        assert status == 400

    def test_key_binding_requires_auth_and_cannot_be_replaced(self):
        token = _register()
        data = {"public_key": spki(self.learner)}
        assert self._request("/api/key", serve.mint_token(), data)[0] == 403
        private_bytes = self.learner.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        for value in (None, {}, "not base64", "YWJj", base64.b64encode(private_bytes).decode()):
            assert self._request("/api/key", token, {"public_key": value})[0] == 400
        assert self._request("/api/key", token, {**data, "private_key": "never"})[0] == 400
        assert "public_key" not in serve.load_users()[TEST_UID]
        self._bind(token)
        assert self._request("/api/key", token, {"public_key": spki(self.owner)})[0] == 409
        assert serve.load_users()[TEST_UID]["public_key"] == spki(self.learner)

    def test_no_plaintext_fallback_or_unnecessary_llm_call(self):
        token = _register()
        body = {"messages": [{"role": "user", "content": "sensitive"}]}
        with patch.object(serve, "_llm_call", return_value=("ok", None, "mock")) as llm:
            assert self._request("/api/event", token, {"text": "private"})[0] == 409
            assert self._request("/api/chat", token, body)[0] == 409
            llm.assert_not_called()
            body["expect_short"] = True
            assert self._request("/api/chat", token, body, mode="private")[0] == 200
        assert not list(Path(serve.DATA_DIR).glob("*.jsonl"))
        assert "sensitive" not in Path(serve.USERS_FILE).read_text()

    def test_chat_retry_every_record_encrypted(self):
        token = _register()
        self._bind(token)
        body = {"messages": [{"role": "user", "content": "secret lesson " * 3000}]}
        final = "secret reply " * 30
        replies = [("secret first", None, "a"), (final, None, "b")]
        with patch.object(serve, "_llm_call", side_effect=replies), patch.object(serve.time, "sleep"):
            assert self._request("/api/chat", token, body) == (200, {"reply": final})
        for path in Path(serve.DATA_DIR).iterdir():
            assert "secret" not in path.read_text()
        status, result = self._request("/api/export", token)
        assert status == 200 and "secret" not in str(result)
        first, second = [decrypt(self.learner, row, TEST_UID, "chats") for row in result["chats"]]
        assert first["failed"] and first["messages"] == body["messages"]
        assert second["reply"] == final
        event = decrypt(self.learner, result["events"][0], TEST_UID, "events")
        assert event["type"] == "tutor_retry" and event["original"] == "secret first"
        assert self._request("/api/delete", token, {})[0] == 200
        assert not serve.save_record(TEST_UID, token, "chats", first)
        assert not list(Path(serve.DATA_DIR).glob("*.jsonl"))

    def test_encrypted_retention(self):
        token = _register()
        self._bind(token)
        assert self._request("/api/event", token, {"text": "old"})[0] == 200
        path = serve.user_paths(TEST_UID, "events")[1]
        os.utime(path, (1, 1))
        serve.cleanup_expired_data()
        assert not path.exists()
        assert TEST_UID not in serve.load_users()

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_browser_export_authenticates_records(self):
        token = _register()
        self._bind(token)
        event = {"text": "private answer 🌿" * 1000}
        assert self._request("/api/event", token, event)[0] == 200
        status, result = self._request("/api/export", token)
        assert status == 200
        private = self.learner.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        fixture = {"data": result, "event": event, "testKey": base64.b64encode(private).decode()}
        script = Path(__file__).with_name("export.mjs")
        subprocess.run(["node", str(script)], input=json.dumps(fixture), text=True,
                       check=True, timeout=15)

    def test_static_only_serves_public_assets(self):
        for path in ("token", "data", "data/_users.json", "d%61ta/private.json",
                     "%2eenv", "analysis/assessment_metrics.json", "private.pem", ".git/config"):
            assert not serve._is_static_safe(path)
        for method in ("GET", "HEAD"):
            conn = self._conn()
            conn.request(method, "/%2eenv")
            response = conn.getresponse()
            assert response.status == 404
            response.read()
            conn.close()

    # --- /api/chat ---

    def test_chat_no_auth(self):
        conn = self._conn()
        payload = json.dumps({"messages": [{"role": "user", "content": "hi"}]})
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_chat_invalid_token(self):
        self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"messages": [{"role": "user", "content": "hi"}]})
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": "wrong-token-that-is-definitely-long-enough",
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_chat_missing_messages(self):
        status, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"foo": "bar"})
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400
        conn.close()

    def test_chat_invalid_json(self):
        status, reg = self._register_via_http()
        conn = self._conn()
        payload = "not json at all"
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400
        conn.close()

    def test_chat_invalid_messages(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"messages": [{"role": "admin", "content": "hi"}]})
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400
        conn.close()

    def test_chat_bot_blocked(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"messages": [{"role": "user", "content": "hi"}]})
        conn.request("POST", "/api/chat", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "User-Agent": "Googlebot/2.1",
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    # --- /api/event ---

    def test_event_saving_mode(self):
        token = _register()
        self._bind(token)
        event = {"type": "page_load", "ts": 12345, "answer": "very secret answer"}
        for _ in range(2):
            assert self._request("/api/event", token, event) == (200, {"ok": True})
        path = Path(serve.DATA_DIR, f"{TEST_UID}.enc.jsonl")
        assert "very secret answer" not in path.read_text()
        first, second = map(json.loads, path.read_text().splitlines())
        assert first["ciphertext"] != second["ciphertext"]
        assert first["key"] != second["key"]
        assert decrypt(self.learner, first, TEST_UID, "events") == event
        assert not Path(serve.DATA_DIR, f"{TEST_UID}.jsonl").exists()

    def test_event_ephemeral_mode(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"type": "page_load", "ts": 12345})
        conn.request("POST", "/api/event", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "X-Mode": "private",
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200
        event_file = os.path.join(serve.DATA_DIR, f"{TEST_UID}.jsonl")
        assert not os.path.exists(event_file)
        assert not list(Path(serve.DATA_DIR).glob("*.jsonl"))
        conn.close()

    # --- /api/feedback ---

    def test_feedback_success(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"text": "Great lesson!", "lesson": "c-pointers"})
        conn.request("POST", "/api/feedback", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200
        assert body.get("ok")
        path = Path(serve.DATA_DIR, "_feedback.enc.jsonl")
        assert "Great lesson!" not in path.read_text()
        assert TEST_UID not in path.read_text()
        row = json.loads(path.read_text())
        record = read_feedback(self.owner, row)
        assert record["text"] == "Great lesson!"
        assert record["lesson"] == "c-pointers"
        assert "ts" in record
        with self.assertRaises(ValueError):
            read_feedback(self.learner, row)
        conn.close()

    def test_feedback_disabled_without_owner_key(self):
        serve.FEEDBACK_KEY = None
        status, _ = self._request("/api/feedback", _register(), {"text": "private feedback"})
        assert status == 503
        assert not list(Path(serve.DATA_DIR).glob("*.jsonl"))
        assert b'id="proto-banner" hidden' in serve._discover_tracks()["/default"]

    def test_feedback_empty_text(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"text": ""})
        conn.request("POST", "/api/feedback", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400
        conn.close()

    def test_feedback_too_long(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        payload = json.dumps({"text": "x" * 5001})
        conn.request("POST", "/api/feedback", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 413
        conn.close()

    # --- /api/export ---

    def test_export_empty(self):
        _, reg = self._register_via_http()
        self._bind(reg["token"])
        conn = self._conn()
        conn.request("GET", "/api/export", headers={
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200
        assert body["uid"] == TEST_UID
        assert body["events"] == []
        assert body["chats"] == []
        conn.close()

    def test_export_migrates_legacy_data_on_authenticated_binding(self):
        token = serve.mint_token()
        Path(serve.USERS_FILE).write_text(json.dumps({TEST_UID: {"token": token, "first_seen": 1}}))
        event, encrypted = serve.user_paths(TEST_UID, "events")
        chat, encrypted_chat = serve.user_paths(TEST_UID, "chats")
        event.write_text('{"type":"secret event"}\n{"type":"next"}\n')
        chat.write_text('{"reply":"secret chat"}\n')
        stamp = int(time.time()) - 50000
        os.utime(event, (stamp, stamp))
        assert self._request("/api/export", token)[0] == 409
        self._bind(token)
        self._bind(token)
        assert token not in Path(serve.USERS_FILE).read_text()
        assert not event.exists() and not chat.exists()
        assert encrypted.stat().st_mtime == stamp
        status, result = self._request("/api/export", token)
        assert status == 200
        assert "secret" not in json.dumps(result)
        assert len(result["events"]) == 2
        assert decrypt(self.learner, result["events"][0], TEST_UID, "events")["type"] == "secret event"
        assert decrypt(self.learner, result["chats"][0], TEST_UID, "chats")["reply"] == "secret chat"

    def test_failed_migration_preserves_source_and_blocks_writes(self):
        token = _register()
        source, target = serve.user_paths(TEST_UID, "events")
        source.write_text('{"type":"first"}\nbroken\n')
        assert self._request("/api/key", token, {"public_key": spki(self.learner)})[0] == 500
        assert "broken" in source.read_text()
        assert not target.exists()
        assert self._request("/api/event", token, {"type": "new"})[0] == 409
        assert self._request("/api/export", token)[0] == 409

    def test_export_no_auth(self):
        conn = self._conn()
        conn.request("GET", "/api/export")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    # --- /api/delete ---

    def test_delete_removes_data(self):
        _, reg = self._register_via_http()
        serve.ensure_data_dir()
        event_file = os.path.join(serve.DATA_DIR, f"{TEST_UID}.jsonl")
        chat_file = os.path.join(serve.DATA_DIR, f"{TEST_UID}_chat.jsonl")
        with open(event_file, "w") as f:
            f.write('{"type":"test"}\n')
        with open(chat_file, "w") as f:
            f.write('{"ts":1}\n')

        conn = self._conn()
        conn.request("POST", "/api/delete", headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200
        assert body.get("ok")
        assert not os.path.exists(event_file)
        assert not os.path.exists(chat_file)
        users = serve.load_users()
        assert TEST_UID not in users
        conn.close()

    # --- /api/users (dashboard) ---

    def test_dashboard_users_no_secret(self):
        conn = self._conn()
        conn.request("GET", "/api/users")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_dashboard_users_wrong_secret(self):
        conn = self._conn()
        conn.request("GET", "/api/users?key=wrong-secret")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_dashboard_users_with_secret(self):
        self._register_via_http()
        conn = self._conn()
        conn.request("GET", f"/api/users?key={DASHBOARD_SECRET}")
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 200
        assert isinstance(body, list)
        conn.close()

    # --- /api/timeline (dashboard) ---

    def test_dashboard_never_discloses_legacy_content(self):
        _register()
        path = Path(serve.DATA_DIR, f"{TEST_UID}.jsonl")
        path.write_text('{"type":"lesson_open", "text":"private", "ts":123}\n')
        for suffix in ("", f"&key={DASHBOARD_SECRET}"):
            status, result = self._request(f"/api/timeline?uid={TEST_UID}{suffix}", "")
            assert status == 410
            assert "lesson_open" not in str(result)
        status, users = self._request(f"/api/users?key={DASHBOARD_SECRET}", "")
        assert status == 200
        assert users[0]["events"] == 1
        assert set(users[0]) == {"uid", "first_seen", "consent_ts", "events", "last_ts"}

    # --- Security headers ---

    def test_security_headers_on_api(self):
        conn = self._conn()
        conn.request("POST", "/api/register", headers={
            "Content-Type": "application/json",
            "X-UID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.getheader("X-Content-Type-Options") == "nosniff"
        assert resp.getheader("X-Frame-Options") == "DENY"
        assert resp.getheader("Referrer-Policy") == "strict-origin-when-cross-origin"
        assert "max-age=31536000" in resp.getheader("Strict-Transport-Security", "")
        assert resp.getheader("Cache-Control") == "no-store"
        conn.close()

    # --- POST to unknown endpoint ---

    def test_unknown_post_no_auth_403(self):
        """Unknown /api/* endpoints without auth hit the token gate first."""
        conn = self._conn()
        conn.request("POST", "/api/nonexistent", headers={
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_unknown_post_with_auth_404(self):
        """Unknown /api/* endpoints with valid auth return 404."""
        _, reg = self._register_via_http()
        conn = self._conn()
        conn.request("POST", "/api/nonexistent", headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    # --- Body size limit ---

    def test_body_too_large(self):
        _, reg = self._register_via_http()
        conn = self._conn()
        big = "x" * (256 * 1024 + 1)
        conn.request("POST", "/api/chat", body=big, headers={
            "Content-Type": "application/json",
            "X-UID": TEST_UID,
            "X-Token": reg["token"],
            "Content-Length": str(len(big)),
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 413
        conn.close()

    # --- OPTIONS ---

    def test_options(self):
        conn = self._conn()
        conn.request("OPTIONS", "/api/chat")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 204
        conn.close()

    # --- Rate limiting via HTTP ---

    def test_register_rate_limit(self):
        limit, _ = serve.RATE_LIMITS["register"]
        for i in range(limit):
            uid = f"{i:08d}-1111-1111-1111-111111111111"
            self._register_via_http(uid)

        uid = f"{limit:08d}-1111-1111-1111-111111111111"
        status, body = self._register_via_http(uid)
        assert status == 429

    # --- Dashboard path ---

    def test_dashboard_wrong_secret(self):
        conn = self._conn()
        conn.request("GET", "/dashboard/wrong-secret")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

    def test_dashboard_correct_secret(self):
        conn = self._conn()
        conn.request("GET", f"/dashboard/{DASHBOARD_SECRET}")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html"
        assert b"dashboard" in body.lower() or b"<!DOCTYPE" in body or b"<html" in body
        conn.close()

    # --- Page serving ---

    def test_landing_page(self):
        conn = self._conn()
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html"
        assert len(body) > 100
        conn.close()

    def test_privacy_page(self):
        conn = self._conn()
        conn.request("GET", "/privacy")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html"
        conn.close()

    def test_invite_page(self):
        conn = self._conn()
        conn.request("GET", "/invite/spring-2026_A")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html"
        assert b"invite_app.js" in body
        conn.close()

    def test_invalid_invite_page_404(self):
        conn = self._conn()
        conn.request("GET", "/invite/bad/path")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    def test_static_js_served(self):
        conn = self._conn()
        conn.request("GET", "/app.js")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert b"function" in body or b"const" in body
        conn.close()

    def test_static_css_served(self):
        conn = self._conn()
        conn.request("GET", "/style.css")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        conn.close()

    def test_static_blocked_py(self):
        conn = self._conn()
        conn.request("GET", "/serve.py")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    def test_static_blocked_env(self):
        conn = self._conn()
        conn.request("GET", "/.env")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    def test_static_blocked_data(self):
        conn = self._conn()
        conn.request("GET", "/data/something.jsonl")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    def test_path_traversal_blocked(self):
        conn = self._conn()
        conn.request("GET", "/../../../etc/passwd")
        resp = conn.getresponse()
        resp.read()
        assert resp.status in (400, 404)
        conn.close()

    def test_csp_on_html_pages(self):
        conn = self._conn()
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        csp = resp.getheader("Content-Security-Policy", "")
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        conn.close()

    def test_hsts_header(self):
        conn = self._conn()
        conn.request("GET", "/app.js")
        resp = conn.getresponse()
        resp.read()
        hsts = resp.getheader("Strict-Transport-Security", "")
        assert "max-age=31536000" in hsts
        conn.close()

    # --- End-to-end flow: register → events → export → delete ---

    def test_full_lifecycle(self):
        """End-to-end: register, send events, export data, delete everything."""
        uid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

        # 1. Register
        status, reg = self._register_via_http(uid)
        assert status == 200
        token = reg["token"]
        self._bind(token, uid)

        # 2. Send a few events in saving mode
        for evt_type in ["page_load", "lesson_open", "lesson_complete"]:
            conn = self._conn()
            payload = json.dumps({"type": evt_type, "ts": int(time.time() * 1000)})
            conn.request("POST", "/api/event", body=payload, headers={
                "Content-Type": "application/json",
                "X-UID": uid,
                "X-Token": token,
                "X-Mode": "saving",
                "Content-Length": str(len(payload)),
            })
            resp = conn.getresponse()
            assert json.loads(resp.read()).get("ok")
            conn.close()

        # 3. Export — should have 3 events
        conn = self._conn()
        conn.request("GET", "/api/export", headers={
            "X-UID": uid,
            "X-Token": token,
        })
        resp = conn.getresponse()
        data = json.loads(resp.read())
        assert resp.status == 200
        assert len(data["events"]) == 3
        conn.close()

        # 4. Submit feedback
        conn = self._conn()
        payload = json.dumps({"text": "lifecycle test feedback"})
        conn.request("POST", "/api/feedback", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": uid,
            "X-Token": token,
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        assert resp.status == 200
        conn.close()

        # 5. Verify user appears on dashboard
        conn = self._conn()
        conn.request("GET", f"/api/users?key={DASHBOARD_SECRET}")
        resp = conn.getresponse()
        users = json.loads(resp.read())
        assert any(u["uid"] == uid for u in users)
        conn.close()

        # 6. The dashboard has no access to activity details.
        assert users[0]["events"] == 3
        assert "page_load" not in str(users)
        assert "public_key" not in str(users)
        assert self._request(f"/api/timeline?uid={uid}&key={DASHBOARD_SECRET}", "")[0] == 410

        # 7. Delete everything
        conn = self._conn()
        conn.request("POST", "/api/delete", headers={
            "Content-Type": "application/json",
            "X-UID": uid,
            "X-Token": token,
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        assert resp.status == 200
        conn.close()

        # 8. Verify data is gone
        assert not list(Path(serve.DATA_DIR).glob(f"{uid}*"))
        assert Path(serve.DATA_DIR, "_feedback.enc.jsonl").exists()
        users = serve.load_users()
        assert uid not in users

    def test_cross_user_isolation(self):
        """Two users' data cannot leak across boundaries."""
        uid_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        uid_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

        _, reg_a = self._register_via_http(uid_a)
        _, reg_b = self._register_via_http(uid_b)

        self._bind(reg_a["token"], uid_a)
        self._bind(reg_b["token"], uid_b, self.owner)
        # A cannot use B's token
        conn = self._conn()
        conn.request("GET", "/api/export", headers={
            "X-UID": uid_a,
            "X-Token": reg_b["token"],
        })
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # Write event for A
        conn = self._conn()
        payload = json.dumps({"type": "test_a", "ts": 1})
        conn.request("POST", "/api/event", body=payload, headers={
            "Content-Type": "application/json",
            "X-UID": uid_a,
            "X-Token": reg_a["token"],
            "X-Mode": "saving",
            "Content-Length": str(len(payload)),
        })
        resp = conn.getresponse()
        resp.read()
        conn.close()

        assert resp.status == 200
        # B's export should have no events
        conn = self._conn()
        conn.request("GET", "/api/export", headers={
            "X-UID": uid_b,
            "X-Token": reg_b["token"],
        })
        resp = conn.getresponse()
        data = json.loads(resp.read())
        assert data["events"] == []
        conn.close()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
