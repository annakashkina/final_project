"""Opt-in Chromium integration test. Run from the repository root with python -m tests.browser_smoke."""

import json
import os
import tempfile
import threading
import traceback
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import rsa
from playwright.sync_api import expect, sync_playwright

os.environ.update(CODEPROBE_NO_DOTENV="1", UNSLOTH_PASSWORD="", FEEDBACK_PUBLIC_KEY="")
import serve
from tools.read_feedback import read_feedback


def report_failure(message):
    if os.environ.get("GITHUB_ACTIONS"):
        detail = str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error file=tests/browser_smoke.py::{detail[:2000]}")


def exercise(page, url, directory, owner):
    errors = []
    def on_error(error):
        errors.append(str(error))
        report_failure(error)

    page.on("pageerror", on_error)
    page.set_default_timeout(15000)
    page.goto(url + "/default")
    # The page imports its lesson catalog asynchronously before wiring up controls.
    page.wait_for_selector("#lesson-grid .card")
    expect(page.locator("#save-check")).not_to_be_checked()
    mode = page.evaluate("async () => (await (await import('./progress.js')).apiHeaders())['X-Mode']")
    assert mode == "private" and not list(directory.glob("*.jsonl"))

    with page.expect_response("**/api/event") as response:
        page.locator("#save-check").check()
    assert response.value.ok
    expect(page.locator("#save-status")).to_have_text("saving encrypted progress")
    uid = page.evaluate("localStorage.codeprobe_uid")
    assert page.evaluate("localStorage.codeprobe_token")
    assert page.evaluate("""async () => {
      const db = await new Promise(resolve => {
        const request = indexedDB.open('codeprobe-keys');
        request.onsuccess = () => resolve(request.result);
      });
      const request = db.transaction('keys').objectStore('keys').get(localStorage.codeprobe_uid);
      db.close();
      return new Promise(resolve => {
        request.onsuccess = () => resolve(!request.result.privateKey.extractable);
      });
    }""")
    page.evaluate("""async () => {
      const progress = await import('./progress.js');
      await progress.sendEvent('user_msg', {text: 'browser secret 🌿'});
      const response = await fetch('/api/chat', {
        method: 'POST', headers: await progress.apiHeaders(),
        body: JSON.stringify({messages: [{role: 'user', content: 'ask a question'}]}),
      });
      if (!response.ok) throw Error('chat failed');
    }""")

    page.locator("#proto-banner").click()
    page.locator("#feedback-text").fill("feedback secret")
    with page.expect_response("**/api/feedback") as response:
        page.locator("#feedback-send").click()
    assert response.value.ok
    row = json.loads((directory / "_feedback.enc.jsonl").read_text())
    assert read_feedback(owner, row)["text"] == "feedback secret"
    for path in directory.iterdir():
        assert "secret" not in path.read_text() and "ask a question" not in path.read_text()

    with page.expect_response("**/api/event") as response:
        page.reload()
    assert response.value.ok
    page.locator("#save-check").uncheck()
    with page.expect_download() as download:
        page.locator("#export-btn").click()
    data = json.loads(download.value.path().read_text())
    assert data["uid"] == uid
    assert "browser secret 🌿" in str(data) and "feedback secret" not in str(data)
    assert data["chats"][0]["messages"][0]["content"] == "ask a question"

    page.goto(url + "/dashboard/testsecret")
    expect(page.locator("#users tr")).to_have_count(1)
    assert "secret" not in page.locator("body").inner_text()
    for route in ("/daily", "/assessment"):
        page.goto(url + route)
        page.locator("#consent-check").check()
        with page.expect_response("**/api/event") as response:
            page.locator("#consent-start").click()
        assert response.value.ok
        expect(page.locator("#quiz-screen")).to_be_visible()
    page.goto(url + "/invite/test")
    page.locator("#consent-check").check()
    with page.expect_response("**/api/event") as response:
        page.locator("#consent-start").click()
    assert response.value.ok
    page.wait_for_url(url + "/c-fundamentals")
    page.wait_for_selector("#lesson-grid .card")
    expect(page.locator("#delete-btn")).to_be_visible()
    assert page.evaluate("localStorage.codeprobe_uid") == uid

    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/api/delete", lambda route: route.fulfill(status=503, body="{}"))
    page.locator("#delete-btn").click()
    expect(page.locator("#save-warning")).to_contain_text("Deletion")
    assert page.evaluate("localStorage.codeprobe_uid") == uid
    page.unroute("**/api/delete")
    page.locator("#delete-btn").click()
    expect(page.locator("#save-info")).not_to_be_visible()
    assert not page.evaluate("localStorage.getItem('codeprobe_uid')")
    assert not list(directory.glob(uid + "*"))
    assert not errors, errors


def main():
    owner = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    serve.FEEDBACK_KEY = owner.public_key()
    serve._PAGES.update(serve._discover_tracks())
    serve.DASHBOARD_SECRET = "testsecret"
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as playwright:
        serve.DATA_DIR = tmp
        serve.USERS_FILE = str(Path(tmp, "_users.json"))
        server = serve.http.server.ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(accept_downloads=True)
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
            with patch.object(serve, "_llm_call", return_value=("mock reply " * 30, None, "stub")):
                exercise(page, url, Path(tmp), owner)
        finally:
            browser.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frame = next(f for f in reversed(traceback.extract_tb(exc.__traceback__)) if f.filename == __file__)
        report_failure(f"Line {frame.lineno}, {frame.line} — {exc}")
        raise
