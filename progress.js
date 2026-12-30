// The token authorizes requests. Only this browser's IndexedDB key can open a record.
let sessionUID;
let registration;
let binding;

export function getPrivacyMode() {
  const mode = localStorage.getItem("codeprobe_privacy");
  return mode === "saving" || mode === "paused" ? mode : "ephemeral";
}

export function isSaving() { return getPrivacyMode() === "saving"; }

export function getUID() {
  return localStorage.getItem("codeprobe_uid") || (sessionUID ??= crypto.randomUUID());
}

export function resetPrivateSession() {
  sessionUID = registration = binding = undefined;
}

async function authHeaders() {
  const uid = getUID();
  const headers = { "Content-Type": "application/json", "X-UID": uid };
  let token = localStorage.getItem("codeprobe_token");
  if (!token) {
    // Concurrent page-load events, chats and opt-in must share a single registration.
    if (registration?.uid !== uid) {
      const promise = fetch("/api/register", { method: "POST", headers }).then(async response => {
        if (!response.ok) throw new Error("Could not register this browser.");
        return (await response.json()).token;
      });
      registration = { uid, promise };
    }
    try {
      token = await registration.promise;
    } catch (error) {
      registration = undefined;
      throw error;
    }
  }
  return { ...headers, "X-Token": token };
}

function keyStore(mode, action) {
  return new Promise((resolve, reject) => {
    const open = indexedDB.open("codeprobe-keys", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("keys");
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      try {
        const tx = db.transaction("keys", mode);
        const request = action(tx.objectStore("keys"));
        tx.oncomplete = () => resolve(request.result);
        tx.onabort = () => reject(tx.error);
      } catch (error) {
        reject(error);
      } finally {
        db.close();
      }
    };
  });
}

async function localKeys(uid) {
  if (!crypto.subtle || !globalThis.indexedDB) {
    throw new Error("Saving requires HTTPS or localhost and browser storage.");
  }
  const read = () => keyStore("readonly", store => store.get(uid));
  const existing = await read();
  if (existing) return existing;

  const pair = await crypto.subtle.generateKey({
    name: "RSA-OAEP", modulusLength: 3072,
    publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256",
  }, false, ["wrapKey", "unwrapKey"]);
  // Commit the non-extractable private key before sending the public key. If
  // another tab won the race, reuse its pair instead of overwriting it.
  try {
    await keyStore("readwrite", store => store.add(pair, uid));
  } catch (error) {
    if (error.name !== "ConstraintError") throw error;
  }
  return read();
}

async function bindKey(headers) {
  const { publicKey, privateKey } = await localKeys(headers["X-UID"]);
  const der = await crypto.subtle.exportKey("spki", publicKey);
  const response = await fetch("/api/key", {
    method: "POST", headers,
    body: JSON.stringify({ public_key: btoa(String.fromCharCode(...new Uint8Array(der))) }),
  });
  if (response.status === 409) throw new Error("Use the original browser to open this record.");
  if (!response.ok) throw new Error("Could not set up encrypted saving.");
  return privateKey;
}

function ensureKey(headers) {
  const uid = headers["X-UID"];
  if (binding?.uid !== uid) {
    binding = { uid, promise: bindKey(headers).catch(error => {
      binding = undefined;
      throw error;
    }) };
  }
  return binding.promise;
}

export async function enableSaving() {
  const headers = await authHeaders();
  await ensureKey(headers);
  // Promote an existing private session, including its in-memory token.
  localStorage.setItem("codeprobe_uid", headers["X-UID"]);
  localStorage.setItem("codeprobe_token", headers["X-Token"]);
  localStorage.setItem("codeprobe_privacy", "saving");
}

export async function apiHeaders() {
  const saving = isSaving();
  const headers = await authHeaders();
  if (saving) await ensureKey(headers);
  return { ...headers, "X-Mode": saving && isSaving() ? "saving" : "private" };
}

export async function sendEvent(type, data = {}) {
  if (!isSaving()) return;
  const body = JSON.stringify({ type, ...data, ts: Date.now() });
  const headers = await apiHeaders();
  const response = await fetch("/api/event", { method: "POST", headers, body });
  if (!response.ok) throw new Error("Could not save progress.");
}

export function track(type, data) {
  sendEvent(type, data).catch(() => {
    const warning = document.getElementById("save-warning");
    if (warning) warning.textContent = "Some activity could not be saved. Check your connection and reload.";
  });
}

export async function sendFeedback(data) {
  const response = await fetch("/api/feedback", {
    method: "POST", headers: await authHeaders(), body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error("Feedback could not be sent.");
}

function bytes(encoded) {
  return Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
}

export async function decryptExport(data, uid, privateKey) {
  if (data.uid !== uid) throw new Error("Unexpected record owner.");
  const result = { uid, events: [], chats: [] };
  for (const kind of ["events", "chats"]) {
    const additionalData = new TextEncoder().encode(`codeprobe:v1:${uid}:${kind}`);
    for (const row of data[kind]) {
      if (row.v !== 1) throw new Error("Unknown record format.");
      const key = await crypto.subtle.unwrapKey("raw", bytes(row.key), privateKey,
        "RSA-OAEP", "AES-GCM", false, ["decrypt"]);
      const plain = await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: bytes(row.iv), additionalData }, key, bytes(row.ciphertext));
      result[kind].push(JSON.parse(new TextDecoder().decode(plain)));
    }
  }
  return result;
}

export async function exportProgress() {
  const headers = await authHeaders();
  const privateKey = await ensureKey(headers);
  const response = await fetch("/api/export", { headers });
  if (!response.ok) throw new Error("Export failed.");
  return decryptExport(await response.json(), headers["X-UID"], privateKey);
}

export async function deleteProgress() {
  // Even a browser that lost its private key can request deletion with its token.
  const headers = await authHeaders();
  const response = await fetch("/api/delete", { method: "POST", headers });
  if (!response.ok) throw new Error("Deletion failed.");
  resetPrivateSession();
  for (const name of Object.keys(localStorage)) {
    if (name === "codeprobe" || name.startsWith("codeprobe_") && name !== "codeprobe_theme") {
      localStorage.removeItem(name);
    }
  }
  await keyStore("readwrite", store => store.delete(headers["X-UID"]));
}
