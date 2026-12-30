const INVITE_CODE_RE = /^[A-Za-z0-9_-]{1,64}$/;

const $ = (s) => document.querySelector(s);

function escHTML(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
                  .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function inviteCodeFromPath() {
  const parts = window.location.pathname.split("/");
  const code = parts.length === 3 ? decodeURIComponent(parts[2]) : "";
  return INVITE_CODE_RE.test(code) ? code : "";
}

import { enableSaving, sendEvent } from "./progress.js";

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("codeprobe_theme", theme);
  $("#theme-toggle").textContent = theme === "dark" ? "L" : "D";
}

const code = inviteCodeFromPath();
const check = $("#consent-check");
const start = $("#consent-start");
const status = $("#invite-status");

$("#invite-code").innerHTML = escHTML(code || "invalid");

if (!code) {
  check.disabled = true;
  start.disabled = true;
  status.textContent = "This invite link is invalid.";
} else {
  check.disabled = false;
  start.disabled = !check.checked;
  check.addEventListener("change", () => { start.disabled = !check.checked; });
  start.addEventListener("click", async () => {
    start.disabled = true;
    check.disabled = true;
    status.textContent = "Recording invite...";
    try {
      await enableSaving();
      await sendEvent("invite", { code });
      status.innerHTML = `Recorded <span class="invite-code">invite ${escHTML(code)}</span>. Redirecting...`;
      window.location.assign("/c-fundamentals");
    } catch {
      check.disabled = false;
      start.disabled = !check.checked;
      status.textContent = "Could not record the invite. Please try again.";
    }
  });
}

$("#theme-toggle").addEventListener("click", () => {
  const cur = document.documentElement.dataset.theme || "light";
  applyTheme(cur === "dark" ? "light" : "dark");
});
applyTheme(localStorage.getItem("codeprobe_theme") || "light");
