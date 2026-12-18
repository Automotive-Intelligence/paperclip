// Approval page (Studio Social approval gate, step 2). Served from the approval
// host only, under a CSP of default-src 'self'. No inline script, no third party.
// The server builds the page from the packet and works every challenge out
// itself; this file only runs the WebAuthn ceremonies and posts the results.
"use strict";

function b64urlToBuf(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  var bin = atob(s), out = new Uint8Array(bin.length);
  for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out.buffer;
}

function bufToB64url(buf) {
  var bytes = new Uint8Array(buf), bin = "";
  for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function post(path, body) {
  var r = await fetch(path, {method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
  var data = {};
  try { data = await r.json(); } catch (e) { data = {error: "no answer"}; }
  if (!r.ok) throw new Error(data.error || ("refused (" + r.status + ")"));
  return data;
}

async function getAssertion(options) {
  var pk = {
    challenge: b64urlToBuf(options.challenge),
    rpId: options.rpId,
    timeout: options.timeout,
    userVerification: "required",
    allowCredentials: (options.allowCredentials || []).map(function (c) {
      return {type: "public-key", id: b64urlToBuf(c.id)};
    })
  };
  var cred = await navigator.credentials.get({publicKey: pk});
  return {
    id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
    response: {
      clientDataJSON: bufToB64url(cred.response.clientDataJSON),
      authenticatorData: bufToB64url(cred.response.authenticatorData),
      signature: bufToB64url(cred.response.signature),
      userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null
    },
    clientExtensionResults: {}
  };
}

function say(el, text) { if (el) el.textContent = text; }

async function signIn() {
  var msg = document.getElementById("msg");
  try {
    var start = await post("/gate/signin/options");
    var credential = await getAssertion(start.options);
    await post("/gate/signin/verify", {nonce: start.nonce, credential: credential});
    location.reload();
  } catch (e) { say(msg, "Sign-in failed: " + e.message); }
}

async function approve(ref) {
  var out = document.querySelector('.result[data-ref="' + ref + '"]');
  try {
    say(out, "Confirm with Face ID...");
    var start = await post("/gate/approve/options", {ref: ref});
    var credential = await getAssertion(start.options);
    var res = await post("/gate/approve/verify", {nonce: start.nonce, credential: credential});
    say(out, res.message || "Approved.");
  } catch (e) { say(out, "Not approved: " + e.message); }
}

async function sendBack(ref) {
  var out = document.querySelector('.result[data-ref="' + ref + '"]');
  var note = document.querySelector('.note[data-ref="' + ref + '"]');
  try {
    await post("/gate/sendback", {ref: ref, note: note ? note.value : ""});
    say(out, "Sent back.");
  } catch (e) { say(out, "Not sent back: " + e.message); }
}

document.addEventListener("DOMContentLoaded", function () {
  var si = document.getElementById("signin");
  if (si) si.addEventListener("click", signIn);
  var so = document.getElementById("signout");
  if (so) so.addEventListener("click", async function () {
    try { await post("/gate/signout"); } finally { location.reload(); }
  });
  document.querySelectorAll("button.approve").forEach(function (b) {
    b.addEventListener("click", function () { approve(b.getAttribute("data-ref")); });
  });
  document.querySelectorAll("button.sendback").forEach(function (b) {
    b.addEventListener("click", function () { sendBack(b.getAttribute("data-ref")); });
  });
});
