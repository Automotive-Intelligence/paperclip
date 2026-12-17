// One-time passkey registration (S2-A). Served only while the window is open in
// code and no key is pinned. Takes exactly one registration, then one candidate
// sign-in against it (logged only, grants nothing). Every attempt is logged on
// the server; the builder pins from that log.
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

async function register() {
  var out = document.getElementById("out");
  try {
    var start = await post("/gate/register/options");
    var o = start.options;
    var pk = {
      challenge: b64urlToBuf(o.challenge),
      rp: o.rp,
      user: {id: b64urlToBuf(o.user.id), name: o.user.name, displayName: o.user.displayName},
      pubKeyCredParams: o.pubKeyCredParams,
      timeout: o.timeout,
      attestation: "none",
      authenticatorSelection: o.authenticatorSelection
    };
    var cred = await navigator.credentials.create({publicKey: pk});
    var res = await post("/gate/register/verify", {nonce: start.nonce, credential: {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
        attestationObject: bufToB64url(cred.response.attestationObject),
        transports: cred.response.getTransports ? cred.response.getTransports() : []
      },
      clientExtensionResults: {}
    }});
    out.textContent = "Registered at " + res.at + ".\n\n" +
      "Credential ID starts with: " + res.credential_id_starts + "\n\n" +
      "Read those 6 characters aloud. Now tap \"Sign in once\" below.";
    var c = document.getElementById("candidate");
    if (c) c.hidden = false;
  } catch (e) { out.textContent = "Not registered: " + e.message; }
}

// S2-A candidate sign-in: one sign-in against the key just registered. It grants
// nothing (no session, no queue, no approval); the server only logs it.
async function candidate() {
  var out = document.getElementById("out");
  try {
    var start = await post("/gate/register/candidate/options");
    var o = start.options;
    var cred = await navigator.credentials.get({publicKey: {
      challenge: b64urlToBuf(o.challenge), rpId: o.rpId, timeout: o.timeout,
      userVerification: "required",
      allowCredentials: o.allowCredentials.map(function (c) {
        return {type: "public-key", id: b64urlToBuf(c.id)};
      })
    }});
    var res = await post("/gate/register/candidate/verify", {nonce: start.nonce, credential: {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
        authenticatorData: bufToB64url(cred.response.authenticatorData),
        signature: bufToB64url(cred.response.signature),
        userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null
      },
      clientExtensionResults: {}
    }});
    out.textContent += "\n\nSigned in once at " + res.at + ". " + res.note;
  } catch (e) { out.textContent += "\n\nSign-in not confirmed: " + e.message; }
}

document.addEventListener("DOMContentLoaded", function () {
  var b = document.getElementById("register");
  if (b) b.addEventListener("click", register);
  var c = document.getElementById("candidate");
  if (c) c.addEventListener("click", candidate);
});
