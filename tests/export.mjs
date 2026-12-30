// Exercise the same Web Crypto code as the download button with temporary keys.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { decryptExport } from "../progress.js";

const { data, event, testKey } = JSON.parse(readFileSync(0, "utf8"));
const key = await crypto.subtle.importKey("pkcs8", Buffer.from(testKey, "base64"),
  { name: "RSA-OAEP", hash: "SHA-256" }, false, ["unwrapKey"]);
const uid = data.uid;
assert.deepEqual(await decryptExport(data, uid, key), { uid, events: [event], chats: [] });
await assert.rejects(decryptExport({ ...data, uid: "other" }, "other", key));
await assert.rejects(decryptExport({ uid, events: [], chats: data.events }, uid, key));
const row = data.events[0];
row.v = 2;
await assert.rejects(decryptExport(data, uid, key));
row.v = 1;
const bytes = Buffer.from(row.ciphertext, "base64");
bytes[0] ^= 1;
row.ciphertext = bytes.toString("base64");
await assert.rejects(decryptExport(data, uid, key));
