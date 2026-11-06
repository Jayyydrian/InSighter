"use strict";

const statusElement = document.querySelector("#status");
const loginSection = document.querySelector("#login-section");
const credentialSection = document.querySelector("#credential-section");
let csrfToken;

function setStatus(message) {
  statusElement.textContent = message;
}

function decodeBase64Url(value) {
  const padded = value.replace(/-/g, "+").replace(/_/g, "/");
  const binary = atob(padded + "=".repeat((4 - padded.length % 4) % 4));
  return Uint8Array.from(binary, (character) => character.charCodeAt(0));
}

function encodeBase64Url(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (const byte of bytes) {
    binary += String.fromCharCode(byte);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

async function postJson(url, payload) {
  return fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify(payload),
  });
}

async function loadCredentials() {
  const response = await fetch("/api/webauthn/credentials");
  if (!response.ok) {
    throw new Error("Unable to load credentials.");
  }
  const { credentials } = await response.json();
  const list = document.querySelector("#credentials");
  list.replaceChildren();
  for (const item of credentials) {
    const entry = document.createElement("li");
    const shortId = `${item.credential_id.slice(0, 12)}…`;
    entry.append(`${shortId} — ${item.revoked ? "revoked" : "active"}`);
    if (!item.revoked) {
      const revoke = document.createElement("button");
      revoke.type = "button";
      revoke.textContent = "Revoke";
      revoke.addEventListener("click", () => revokeCredential(item.credential_id));
      entry.append(" ", revoke);
    }
    list.append(entry);
  }
}

async function loadAccount() {
  const response = await fetch("/api/webauthn/session");
  const account = await response.json();
  if (account.authenticated) {
    loginSection.hidden = true;
    credentialSection.hidden = false;
    document.querySelector("#account-name").textContent = account.username;
    await loadCredentials();
  } else {
    loginSection.hidden = false;
    credentialSection.hidden = true;
  }
}

document.querySelector("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const body = new URLSearchParams({
    username: form.get("username"),
    password: form.get("password"),
    _csrf_token: csrfToken,
  });
  const response = await fetch("/login?next=%2Fwebauthn%2Fregister", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body,
  });
  if (response.redirected) {
    window.location.reload();
  } else {
    setStatus("Sign-in failed. Check your credentials and try again.");
  }
});

document.querySelector("#registration-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const passwordInput = document.querySelector("#registration-password");
  const consent = document.querySelector("#registration-consent").checked;
  const password = passwordInput.value;
  passwordInput.value = "";
  try {
    if (!window.PublicKeyCredential || !navigator.credentials) {
      throw new Error("This browser does not support WebAuthn.");
    }
    const optionsResponse = await postJson("/api/webauthn/registration/options", {
      password,
      consent,
    });
    const optionsResult = await optionsResponse.json();
    if (!optionsResponse.ok) {
      throw new Error(optionsResult.error || "Unable to begin registration.");
    }
    const publicKey = optionsResult.options;
    publicKey.challenge = decodeBase64Url(publicKey.challenge);
    publicKey.user.id = decodeBase64Url(publicKey.user.id);
    publicKey.excludeCredentials = publicKey.excludeCredentials.map((item) => ({
      ...item,
      id: decodeBase64Url(item.id),
    }));
    const credential = await navigator.credentials.create({ publicKey });
    if (!credential) {
      throw new Error("Authenticator registration was cancelled.");
    }
    const response = await postJson("/api/webauthn/registration/verify", {
      transaction_id: optionsResult.transaction_id,
      credential: {
        id: credential.id,
        rawId: encodeBase64Url(credential.rawId),
        type: credential.type,
        response: {
          clientDataJSON: encodeBase64Url(credential.response.clientDataJSON),
          attestationObject: encodeBase64Url(credential.response.attestationObject),
        },
      },
    });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || "Registration failed.");
    }
    setStatus("Passkey registered.");
    await loadCredentials();
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Registration failed.");
  }
});

async function revokeCredential(credentialId) {
  const passwordInput = document.querySelector("#revocation-password");
  const password = passwordInput.value;
  passwordInput.value = "";
  try {
    const response = await postJson("/api/webauthn/credentials/revoke", {
      credential_id: credentialId,
      password,
    });
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || "Credential revocation failed.");
    }
    setStatus("Credential revoked.");
    await loadCredentials();
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "Credential revocation failed.");
  }
}

async function initialize() {
  try {
    const response = await fetch("/api/csrf-token");
    const result = await response.json();
    csrfToken = result.csrf_token;
    await loadAccount();
  } catch {
    setStatus("Unable to initialize the registration page.");
  }
}

initialize();
