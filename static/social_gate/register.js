// One-time passkey registration (S2-A). Served only while the window is open in
// code and no key is pinned. Shows the credential ID and public key so the
// builder can pin them; every attempt is logged on the server.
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
    out.textContent = "Registered at " + res.at + ". Tell the TP this time.\n\n" +
      "credential_id: " + res.credential_id + "\npublic_key: " + res.public_key;
  } catch (e) { out.textContent = "Not registered: " + e.message; }
}

document.addEventListener("DOMContentLoaded", function () {
  var b = document.getElementById("register");
  if (b) b.addEventListener("click", register);
});
