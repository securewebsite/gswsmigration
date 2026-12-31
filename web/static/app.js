// ==============================================================================
// Google Workspace Cross-Domain Migration Console - Controller
// Streamlined 2-Option Admin View + Interactive End-User Discovery & Mapping
// ==============================================================================

let currentUser = null;
try {
  const cachedUserStr = localStorage.getItem("gws_auth_user");
  if (cachedUserStr) {
    currentUser = JSON.parse(cachedUserStr);
  }
} catch (e) {}
let currentDomains = {
  source_domain: "source-domain.com",
  dest_domain: "dest-domain.com",
  holding_domain: "holding-domain.com"
};

let discoveredSourceUsers = [];
let discoveredDestUsers = [];
let activeUserMappings = [];
let currentUsersData = [];
let currentActiveUsers = [];
let isPolling = true;

// ------------------------------------------------------------------------------
// Helper: Authenticated Fetch (HttpOnly Cookie Session)
// ------------------------------------------------------------------------------
async function apiFetch(url, options = {}) {
  options.credentials = "same-origin";
  options.headers = options.headers || {};
  const res = await fetch(url, options);
  if (res.status === 401 && currentUser && !url.startsWith("/api/auth/")) {
    localStorage.removeItem("gws_auth_user");
    currentUser = null;
    renderAuthView(true);
    showToast("Your session has expired. Please sign in again.", "info");
  }
  return res;
}

async function apiRequest(url, options = {}) {
  options.headers = options.headers || {};
  if (options.body && typeof options.body === "string" && !options.headers["Content-Type"]) {
    options.headers["Content-Type"] = "application/json";
  }
  const res = await apiFetch(url, options);
  if (!res.ok) {
    let errData;
    try {
      errData = await res.json();
    } catch (_) {
      errData = { detail: res.statusText || `HTTP ${res.status}` };
    }
    const msg = errData?.detail || errData?.message || `Request failed (${res.status})`;
    throw new Error(msg);
  }
  return res.json();
}

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// ------------------------------------------------------------------------------
// Toast & Error Message Formatter System
// ------------------------------------------------------------------------------
function formatErrorMessage(err) {
  if (!err) return "An unknown error occurred.";
  if (typeof err === "string") return err;
  if (Array.isArray(err)) {
    return err
      .map(e => {
        if (!e) return "";
        if (typeof e === "string") return e;
        if (typeof e === "object") {
          const field = Array.isArray(e.loc) ? e.loc.filter(l => l !== "body").join(".") : "";
          const msg = e.msg || e.detail || JSON.stringify(e);
          return field ? `${field}: ${msg}` : msg;
        }
        return String(e);
      })
      .filter(Boolean)
      .join("; ");
  }
  if (typeof err === "object") {
    if (err.detail) return formatErrorMessage(err.detail);
    if (err.message) return formatErrorMessage(err.message);
    if (err.msg) return formatErrorMessage(err.msg);
    if (err.error) return formatErrorMessage(err.error);
    return JSON.stringify(err);
  }
  return String(err);
}

function showToast(message, type = "info") {
  const container = document.getElementById("toast-container");
  if (!container) return;

  const text = formatErrorMessage(message);
  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  const icon = type === "success" ? "✅" : type === "error" ? "❌" : "ℹ️";
  toast.innerHTML = `<span>${icon}</span> <span>${text}</span>`;
  container.appendChild(toast);

  setTimeout(() => {
    toast.style.opacity = "0";
    toast.style.transform = "translateY(-10px)";
    toast.style.transition = "all 0.25s ease";
    setTimeout(() => toast.remove(), 250);
  }, 4000);
}

// ------------------------------------------------------------------------------
// Modal Dialog System
// ------------------------------------------------------------------------------
let pendingModalConfirm = null;

function showModal(title, bodyHtml, onConfirm) {
  const modal = document.getElementById("action-modal");
  document.getElementById("modal-title").innerText = title;
  document.getElementById("modal-body").innerHTML = bodyHtml;
  pendingModalConfirm = onConfirm;
  modal.classList.add("active");
}

function closeModal() {
  const modal = document.getElementById("action-modal");
  modal.classList.remove("active");
  pendingModalConfirm = null;
}

document.getElementById("btn-modal-close")?.addEventListener("click", closeModal);
document.getElementById("btn-modal-cancel")?.addEventListener("click", closeModal);
document.getElementById("btn-modal-confirm")?.addEventListener("click", async () => {
  if (pendingModalConfirm) {
    const fn = pendingModalConfirm;
    closeModal();
    await fn();
  } else {
    closeModal();
  }
});

// ------------------------------------------------------------------------------
// Authentication & Session Management
// ------------------------------------------------------------------------------
function getTabFromHash() {
  const hash = (window.location.hash || "").replace("#", "").trim().toLowerCase();
  if (!hash) return null;
  const directTab = `tab-${hash}`;
  if (document.getElementById(directTab)) return directTab;
  // Aliases
  if (hash === "queue" || hash === "status" || hash === "progress") {
    return currentUser?.role === "ADMIN" ? "tab-admin-progress" : "tab-operator-queue";
  }
  if (hash === "wizard" || hash === "mapping" || hash === "users" || hash === "discovery") return "tab-operator-wizard";
  if (hash === "sa" || hash === "credentials" || hash === "dwd") return "tab-admin-sa";
  if (hash === "pilot" || hash === "sandbox") return "tab-operator-pilot";
  if (hash === "chat" || hash === "chat-import") return "tab-admin-chat";
  return null;
}

function applyPublicSignupUi(enabled) {
  const notice = document.getElementById("signup-disabled-notice");
  const fieldsStep = document.getElementById("signup-fields-step");
  if (enabled) {
    notice?.classList.add("hidden");
    fieldsStep?.classList.remove("hidden");
  } else {
    notice?.classList.remove("hidden");
    fieldsStep?.classList.add("hidden");
  }
}

function showStepUp2faPrompt(challengeToken, msg) {
  pendingTotpChallengeToken = challengeToken;
  renderAuthView(true);
  btnTabSignIn?.click();
  setAuthMode("TOKEN");
  signinTokenGroup?.classList.add("hidden");
  const stepupGroup = document.getElementById("signin-totp-stepup-group");
  const stepupMsg = document.getElementById("signin-totp-stepup-msg");
  stepupGroup?.classList.remove("hidden");
  if (stepupMsg && msg) stepupMsg.innerText = msg;
  if (btnSubmitSignIn) btnSubmitSignIn.innerText = "Verify 2FA & Sign In →";
  document.getElementById("input-signin-stepup-code")?.focus();
}

async function initAuth() {
  const urlParams = new URLSearchParams(window.location.search);
  const isLoginPage = window.location.pathname === "/login" || window.location.pathname === "/login/";
  const isLogout = urlParams.has("logout");

  if (isLogout) {
    try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch (e) {}
    localStorage.removeItem("gws_auth_user");
    localStorage.removeItem("gws_active_tab");
    currentUser = null;
    window.history.replaceState({}, document.title, "/login");
    renderAuthView(true);
    return;
  }

  // Single-use Magic / Invite Link support: /?ml=...
  const mlToken = urlParams.get("ml");
  if (mlToken) {
    window.history.replaceState({}, document.title, "/" + (window.location.hash || ""));
    try {
      const res = await fetch("/api/auth/magic/redeem", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: mlToken.trim() })
      });
      const data = await res.json();
      if (res.ok && data.status === "TOTP_REQUIRED" && data.challenge_token) {
        showStepUp2faPrompt(data.challenge_token, data.message);
        showToast("Enter your 6-digit Authenticator code to finish signing in.", "info");
        return;
      }
      if (res.ok && data.user) {
        currentUser = data.user;
        localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
        showToast(`Welcome, ${currentUser.name}!`, "success");
        renderAppView();
        return;
      }
      showToast(data.detail || "This sign-in link is invalid, expired, or already used.", "error");
    } catch (e) {
      console.error("Magic link redeem error:", e);
      showToast("Failed to redeem sign-in link.", "error");
    }
  }

  // Verify active HttpOnly session with server
  try {
    const res = await apiFetch("/api/auth/me");
    const data = await res.json();
    applyPublicSignupUi(Boolean(data.public_signup_enabled));
    if (data.authenticated && data.user) {
      currentUser = data.user;
      localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
      if (isLoginPage) {
        window.history.replaceState({}, document.title, "/" + (window.location.hash || ""));
      }
      renderAppView();
    } else {
      localStorage.removeItem("gws_auth_user");
      currentUser = null;
      renderAuthView(true);
    }
  } catch (err) {
    console.error("Auth check failed:", err);
    localStorage.removeItem("gws_auth_user");
    currentUser = null;
    renderAuthView(true);
  }
}

function renderAuthView(show) {
  const authView = document.getElementById("auth-view");
  const appView = document.getElementById("app-view");
  if (show) {
    document.documentElement.classList.remove("is-authenticated", "is-admin", "is-operator");
    if (authView) {
      authView.classList.remove("hidden");
      authView.style.setProperty("display", "flex", "important");
    }
    if (appView) {
      appView.classList.add("hidden");
      appView.style.setProperty("display", "none", "important");
    }
  } else {
    document.documentElement.classList.add("is-authenticated");
    if (currentUser?.role === "ADMIN") {
      document.documentElement.classList.add("is-admin");
      document.documentElement.classList.remove("is-operator");
    } else if (currentUser) {
      document.documentElement.classList.add("is-operator");
      document.documentElement.classList.remove("is-admin");
    }
    if (authView) {
      authView.classList.add("hidden");
      authView.style.setProperty("display", "none", "important");
    }
    if (appView) {
      appView.classList.remove("hidden");
      appView.style.setProperty("display", "block", "important");
    }
  }
}

function renderAppView() {
  renderAuthView(false);

  // Normalize path if currently displaying /login
  if (window.location.pathname.startsWith("/login")) {
    window.history.replaceState({}, document.title, "/" + (window.location.hash || ""));
  }

  const nameEl = document.getElementById("user-display-name");
  const roleEl = document.getElementById("user-role-badge");
  const titleEl = document.getElementById("header-console-title");
  const subtitleEl = document.getElementById("header-console-subtitle");
  const contextBanner = document.getElementById("role-context-banner");
  const contextText = document.getElementById("role-context-text");
  const contextBadge = document.getElementById("role-context-badge");

  if (nameEl) {
    nameEl.innerText = currentUser ? `${currentUser.name || "User"} (${currentUser.email || ""})` : "Loading...";
  }

  const isAdmin = currentUser?.role === "ADMIN";

  if (roleEl) {
    roleEl.innerText = isAdmin ? "ADMIN" : "OPERATOR";
    roleEl.className = `badge ${isAdmin ? "badge-admin" : "badge-operator"}`;
  }

  if (isAdmin) {
    if (titleEl) titleEl.innerText = "Google Workspace Migration — Admin Console";
    if (subtitleEl) subtitleEl.innerText = "Manage Service Account Credentials & Supervise Migration Progress";
    if (contextBanner) {
      contextBanner.classList.remove("hidden");
      contextBanner.style.borderLeftColor = "var(--primary)";
      contextText.innerHTML = "<strong>👑 Administrator View:</strong> Configure Service Account & Domain-Wide Delegation, and monitor organization migration progress.";
      contextBadge.innerText = "Admin Portal";
      contextBadge.className = "badge badge-admin";
    }

    // Show Admin Tabs & controls, hide Operator Tabs
    document.querySelectorAll(".admin-tab, .admin-only").forEach(el => el.classList.remove("hidden"));
    document.querySelectorAll(".operator-tab").forEach(el => el.classList.add("hidden"));
  } else {
    if (titleEl) titleEl.innerText = "Workspace Data Migration Assistant";
    if (subtitleEl) subtitleEl.innerText = "Discover Users, Match Destination Accounts, Select Services & Migrate";
    if (contextBanner) {
      contextBanner.classList.remove("hidden");
      contextBanner.style.borderLeftColor = "var(--success)";
      contextText.innerHTML = "<strong>🚀 Operator View:</strong> Discover source users, match destination accounts, select services to migrate, and track live progress.";
      contextBadge.innerText = "Operator Portal";
      contextBadge.className = "badge badge-operator";
    }

    // Show Operator Tabs, hide Admin Tabs & admin-only controls
    document.querySelectorAll(".admin-tab, .admin-only").forEach(el => el.classList.add("hidden"));
    document.querySelectorAll(".operator-tab").forEach(el => el.classList.remove("hidden"));
  }

  // Restore the user's active tab from URL hash or localStorage, or default intelligently
  const hashTab = getTabFromHash();
  const savedTab = localStorage.getItem("gws_active_tab");
  let targetTab = null;

  if (hashTab && document.getElementById(hashTab)) {
    const isAllowed = isAdmin ? hashTab.startsWith("tab-admin") : (hashTab.startsWith("tab-operator") || hashTab === "tab-admin-imap" || hashTab === "tab-admin-chat");
    if (isAllowed) targetTab = hashTab;
  }
  if (!targetTab && savedTab && document.getElementById(savedTab)) {
    const isAllowed = isAdmin ? savedTab.startsWith("tab-admin") : (savedTab.startsWith("tab-operator") || savedTab === "tab-admin-imap" || savedTab === "tab-admin-chat");
    if (isAllowed) targetTab = savedTab;
  }

  if (!targetTab) {
    if (isAdmin) {
      targetTab = "tab-admin-progress";
    } else {
      // Default to User Discovery & Service Mapping wizard for operators
      targetTab = "tab-operator-wizard";
    }
  }

  switchNavTab(targetTab);
  restoreTerminalCollapsePreferences();
  fetchInitialData();
}

// Sign Out
document.getElementById("btn-signout")?.addEventListener("click", async () => {
  try { await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" }); } catch (e) {}
  localStorage.removeItem("gws_auth_user");
  localStorage.removeItem("gws_active_tab");
  pendingTotpChallengeToken = "";
  window.location.hash = "";
  currentUser = null;
  window.history.replaceState({}, document.title, "/login");
  renderAuthView(true);
  showToast("Signed out successfully.", "info");
});

// Auth Tabs: Sign In vs Sign Up
const btnTabSignIn = document.getElementById("btn-tab-signin");
const btnTabSignUp = document.getElementById("btn-tab-signup");
const signinContainer = document.getElementById("signin-container");
const signupContainer = document.getElementById("signup-container");

btnTabSignIn?.addEventListener("click", () => {
  btnTabSignIn.classList.add("active");
  btnTabSignUp.classList.remove("active");
  signinContainer.classList.remove("hidden");
  signupContainer.classList.add("hidden");
});

btnTabSignUp?.addEventListener("click", () => {
  btnTabSignUp.classList.add("active");
  btnTabSignIn.classList.remove("active");
  signupContainer.classList.remove("hidden");
  signinContainer.classList.add("hidden");
});

// Mode Switching: OTP / Authenticator vs Access Token
let isTokenMode = false;
let currentAuthMode = "TOTP"; // "TOTP" | "EMAIL_OTP" | "TOKEN"
let isEmailOtpSent = false;
let pendingLoginEmail = "";
let pendingTotpChallengeToken = "";

const btnModeTotp = document.getElementById("btn-mode-totp");
const btnModeOtp = document.getElementById("btn-mode-otp");
const btnModeToken = document.getElementById("btn-mode-token");
const btnSwitchAuthMethod = document.getElementById("btn-switch-auth-method");

const signinEmailGroup = document.getElementById("signin-email-group");
const signinTotpGroup = document.getElementById("signin-totp-group");
const signinEmailOtpGroup = document.getElementById("signin-email-otp-group");
const signinTokenGroup = document.getElementById("signin-token-group");

const inputSignInEmail = document.getElementById("input-signin-email");
const inputSignInTotpCode = document.getElementById("input-signin-totp-code");
const inputSignInEmailCode = document.getElementById("input-signin-email-code");
const inputSignInToken = document.getElementById("input-signin-token");
const btnSubmitSignIn = document.getElementById("btn-submit-signin");

function setAuthMode(mode) {
  currentAuthMode = mode;
  const activeStyle = "flex: 1; font-size: 11px; background: #ffffff; color: var(--primary); font-weight: 700; box-shadow: 0 1px 2px rgba(0,0,0,0.05); border: 1px solid var(--border);";
  const inactiveStyle = "flex: 1; font-size: 11px; background: transparent; color: var(--text-muted); border: none;";

  if (btnModeTotp) btnModeTotp.style.cssText = mode === "TOTP" ? activeStyle : inactiveStyle;
  if (btnModeOtp) btnModeOtp.style.cssText = mode === "EMAIL_OTP" ? activeStyle : inactiveStyle;
  if (btnModeToken) btnModeToken.style.cssText = mode === "TOKEN" ? activeStyle : inactiveStyle;

  if (mode === "TOTP") {
    signinEmailGroup?.classList.remove("hidden");
    signinTotpGroup?.classList.remove("hidden");
    signinEmailOtpGroup?.classList.add("hidden");
    signinTokenGroup?.classList.add("hidden");
    if (btnSubmitSignIn) btnSubmitSignIn.innerText = "Sign In with Authenticator →";
    if (btnSwitchAuthMethod) btnSwitchAuthMethod.innerText = "Prefer Email OTP? Click here to switch";
    inputSignInEmail?.focus();
  } else if (mode === "EMAIL_OTP") {
    signinEmailGroup?.classList.remove("hidden");
    signinTotpGroup?.classList.add("hidden");
    signinTokenGroup?.classList.add("hidden");
    if (isEmailOtpSent) {
      signinEmailOtpGroup?.classList.remove("hidden");
      if (btnSubmitSignIn) btnSubmitSignIn.innerText = "Verify & Sign In →";
    } else {
      signinEmailOtpGroup?.classList.add("hidden");
      if (btnSubmitSignIn) btnSubmitSignIn.innerText = "Send 6-Digit Email Code →";
    }
    if (btnSwitchAuthMethod) btnSwitchAuthMethod.innerText = "Have Google Authenticator? Click here to switch";
    inputSignInEmail?.focus();
  } else if (mode === "TOKEN") {
    pendingTotpChallengeToken = "";
    document.getElementById("signin-totp-stepup-group")?.classList.add("hidden");
    signinEmailGroup?.classList.add("hidden");
    signinTotpGroup?.classList.add("hidden");
    signinEmailOtpGroup?.classList.add("hidden");
    signinTokenGroup?.classList.remove("hidden");
    if (btnSubmitSignIn) btnSubmitSignIn.innerText = "Sign In with Token →";
    if (btnSwitchAuthMethod) btnSwitchAuthMethod.innerText = "Switch to Authenticator or Email OTP";
    inputSignInToken?.focus();
  }
}

btnModeTotp?.addEventListener("click", () => setAuthMode("TOTP"));
btnModeOtp?.addEventListener("click", () => setAuthMode("EMAIL_OTP"));
btnModeToken?.addEventListener("click", () => setAuthMode("TOKEN"));
btnSwitchAuthMethod?.addEventListener("click", (e) => {
  e.preventDefault();
  if (currentAuthMode === "TOTP") setAuthMode("EMAIL_OTP");
  else setAuthMode("TOTP");
});

// Resend Email OTP
document.getElementById("btn-resend-email-otp")?.addEventListener("click", async (e) => {
  e.preventDefault();
  const email = pendingLoginEmail || inputSignInEmail?.value.trim().toLowerCase() || "";
  if (!email) return;
  showToast(`Resending sign-in passcode to ${email}...`, "info");
  try {
    const res = await fetch("/api/auth/otp/request", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email })
    });
    const data = await res.json();
    if (res.ok && data.status === "TOTP_REQUIRED") {
      setAuthMode("TOTP");
      showToast(data.message || "Enter the 6-digit code from your Authenticator App.", "info");
    } else if (res.ok) {
      if (otpFallbackNotice) otpFallbackNotice.classList.add("hidden");
      showToast(data.message || `New passcode sent to ${email}! Check your inbox.`, "success");
    } else {
      showToast(data.detail || "Failed to resend code.", "error");
    }
  } catch (err) {
    showToast("Network error resending code.", "error");
  }
});

// Submit Sign In Handler
btnSubmitSignIn?.addEventListener("click", handleSignInSubmit);
inputSignInEmail?.addEventListener("keydown", (e) => { if (e.key === "Enter") handleSignInSubmit(); });
inputSignInTotpCode?.addEventListener("keydown", (e) => { if (e.key === "Enter") handleSignInSubmit(); });
inputSignInEmailCode?.addEventListener("keydown", (e) => { if (e.key === "Enter") handleSignInSubmit(); });
inputSignInToken?.addEventListener("keydown", (e) => { if (e.key === "Enter") handleSignInSubmit(); });
document.getElementById("input-signin-stepup-code")?.addEventListener("keydown", (e) => { if (e.key === "Enter") handleSignInSubmit(); });

async function handleSignInSubmit() {
  // Step-up 2FA Verification (after Token or Magic Link)
  if (pendingTotpChallengeToken) {
    const stepupInput = document.getElementById("input-signin-stepup-code");
    const code = stepupInput?.value.trim() || "";
    if (code.length !== 6) {
      showToast("Please enter the 6-digit code from your Authenticator App.", "error");
      stepupInput?.focus();
      return;
    }
    try {
      btnSubmitSignIn.disabled = true;
      const res = await fetch("/api/auth/totp/verify-signin", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ challenge_token: pendingTotpChallengeToken, code })
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Invalid 6-digit Authenticator code.", "error");
        stepupInput?.focus();
        return;
      }
      pendingTotpChallengeToken = "";
      document.getElementById("signin-totp-stepup-group")?.classList.add("hidden");
      if (data.user) {
        localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
      }
      currentUser = data.user;
      showToast(`Welcome back, ${currentUser.name}!`, "success");
      renderAppView();
    } catch (err) {
      showToast("Network error verifying 2FA.", "error");
    } finally {
      btnSubmitSignIn.disabled = false;
    }
    return;
  }

  // Mode 1: Personal Access Token
  if (currentAuthMode === "TOKEN") {
    const token = inputSignInToken?.value.trim() || "";
    if (!token) {
      showToast("Please enter your Personal Access Token.", "error");
      inputSignInToken?.focus();
      return;
    }
    try {
      btnSubmitSignIn.disabled = true;
      const res = await fetch("/api/auth/signin", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token })
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Sign in failed.", "error");
        return;
      }
      if (data.status === "TOTP_REQUIRED" && data.challenge_token) {
        showStepUp2faPrompt(data.challenge_token, data.message);
        return;
      }
      if (data.user) {
        localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
      }
      currentUser = data.user;
      showToast(`Welcome back, ${currentUser.name}!`, "success");
      renderAppView();
    } catch (err) {
      showToast("Network error during sign in.", "error");
    } finally {
      btnSubmitSignIn.disabled = false;
    }
    return;
  }

  // Common: Email Validation
  const email = inputSignInEmail?.value.trim().toLowerCase() || "";
  if (!email || !email.includes("@")) {
    showToast("Please enter a valid registered work email.", "error");
    inputSignInEmail?.focus();
    return;
  }

  // Mode 2: Authenticator App (TOTP)
  if (currentAuthMode === "TOTP") {
    const code = inputSignInTotpCode?.value.trim() || "";
    if (code.length !== 6) {
      showToast("Please enter the 6-digit code from Google Authenticator.", "error");
      inputSignInTotpCode?.focus();
      return;
    }
    try {
      btnSubmitSignIn.disabled = true;
      btnSubmitSignIn.innerText = "⏳ Verifying Authenticator Code...";
      const res = await fetch("/api/auth/otp/verify", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, code })
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Invalid Authenticator code.", "error");
        inputSignInTotpCode?.focus();
        return;
      }
      if (data.user) {
        localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
      }
      currentUser = data.user;
      showToast(`Welcome back, ${currentUser.name}!`, "success");
      renderAppView();
    } catch (err) {
      showToast("Network error verifying Authenticator code.", "error");
    } finally {
      btnSubmitSignIn.disabled = false;
      btnSubmitSignIn.innerText = "Sign In with Authenticator →";
    }
    return;
  }

  // Mode 3: Email OTP Flow
  if (currentAuthMode === "EMAIL_OTP") {
    // Step 3B: Code is entered
    if (isEmailOtpSent) {
      const code = inputSignInEmailCode?.value.trim() || "";
      if (code.length !== 6) {
        showToast("Please enter the 6-digit code received in your email.", "error");
        inputSignInEmailCode?.focus();
        return;
      }
      try {
        btnSubmitSignIn.disabled = true;
        btnSubmitSignIn.innerText = "⏳ Verifying Passcode...";
        const res = await fetch("/api/auth/otp/verify", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email, code })
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(data.detail || "Invalid or expired passcode.", "error");
          inputSignInEmailCode?.focus();
          return;
        }
        if (data.user) {
          localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
        }
        currentUser = data.user;
        showToast(`Welcome back, ${currentUser.name}!`, "success");
        renderAppView();
      } catch (err) {
        showToast("Network error verifying passcode.", "error");
      } finally {
        btnSubmitSignIn.disabled = false;
        btnSubmitSignIn.innerText = "Verify & Sign In →";
      }
      return;
    }

    // Step 3A: Request Email OTP
    try {
      btnSubmitSignIn.disabled = true;
      btnSubmitSignIn.innerText = "⏳ Sending Passcode...";
      const res = await fetch("/api/auth/otp/request", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email })
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Failed to send sign-in passcode.", "error");
        return;
      }
      if (data.status === "TOTP_REQUIRED") {
        setAuthMode("TOTP");
        showToast(data.message || "2FA is active. Enter your 6-digit Authenticator code.", "info");
        return;
      }
      pendingLoginEmail = email;
      isEmailOtpSent = true;
      signinEmailOtpGroup?.classList.remove("hidden");
      btnSubmitSignIn.innerText = "Verify & Sign In →";
      showToast(data.message || `Passcode sent to ${email}! Check your inbox.`, "success");
      inputSignInEmailCode?.focus();
    } catch (err) {
      showToast("Network error requesting passcode.", "error");
    } finally {
      btnSubmitSignIn.disabled = false;
    }
  }
}

// Signup Flow State
let signupSession = {
  email: "",
  name: "",
  setup_token: "",
  totp_uri: "",
  totp_secret: "",
  totp_secret_display: "",
  qr_data_uri: ""
};

// Step 1: Submit Initial Signup
document.getElementById("btn-submit-signup")?.addEventListener("click", async () => {
  const name = document.getElementById("input-signup-name")?.value.trim() || "";
  const email = document.getElementById("input-signup-email")?.value.trim() || "";

  if (!email || !email.includes("@")) {
    showToast("Please enter a valid work email address.", "error");
    return;
  }

  const btn = document.getElementById("btn-submit-signup");
  const origText = btn.innerText;
  btn.disabled = true;
  btn.innerText = "⏳ Creating Account & Sending Code...";

  try {
    const res = await fetch("/api/auth/signup", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, email })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Account creation failed.", "error");
      return;
    }

    signupSession = {
      email: data.email || email.toLowerCase(),
      name,
      setup_token: "",
      totp_uri: "",
      totp_secret: "",
      totp_secret_display: "",
      qr_data_uri: ""
    };

    // Transition UI to Email Verification Step
    document.getElementById("signup-fields-step")?.classList.add("hidden");
    const verifyStep = document.getElementById("signup-verify-step");
    verifyStep?.classList.remove("hidden");

    const emailDisplay = document.getElementById("signup-target-email-display");
    if (emailDisplay) emailDisplay.innerText = signupSession.email;
    showToast(data.message || "Verification code sent to your email!", "success");
    document.getElementById("input-signup-verify-code")?.focus();
  } catch (err) {
    showToast("Error creating account.", "error");
  } finally {
    btn.disabled = false;
    btn.innerText = origText;
  }
});

// Step 2: Verify Email Code & Open Authenticator Setup
document.getElementById("btn-verify-signup-email")?.addEventListener("click", async () => {
  const code = document.getElementById("input-signup-verify-code")?.value.trim() || "";
  if (!code || code.length !== 6) {
    showToast("Please enter the 6-digit verification code.", "error");
    return;
  }

  try {
    const res = await fetch("/api/auth/verify-email", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: signupSession.email, code: code })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Invalid verification code.", "error");
      return;
    }

    signupSession.setup_token = data.setup_token || "";
    signupSession.totp_uri = data.totp_uri || "";
    signupSession.totp_secret = data.totp_secret || "";
    signupSession.totp_secret_display = data.totp_secret_display || "";
    signupSession.qr_data_uri = data.qr_data_uri || "";
    showToast("Email verified successfully!", "success");

    // Transition to Authenticator Step
    document.getElementById("signup-verify-step")?.classList.add("hidden");
    const totpStep = document.getElementById("signup-totp-step");
    totpStep?.classList.remove("hidden");

    const qrImg = document.getElementById("totp-qr-image");
    const secretKeyDisplay = document.getElementById("totp-secret-key-display");

    if (qrImg && data.qr_data_uri) {
      qrImg.src = data.qr_data_uri;
    }
    if (secretKeyDisplay) {
      secretKeyDisplay.innerText = data.totp_secret_display || data.totp_secret || "";
    }

    document.getElementById("input-totp-activate-code")?.focus();
  } catch (err) {
    showToast("Network error verifying email.", "error");
  }
});

// Copy Secret Key
document.getElementById("btn-copy-totp-secret")?.addEventListener("click", () => {
  const key = signupSession.totp_secret || document.getElementById("totp-secret-key-display")?.innerText;
  if (key) {
    navigator.clipboard.writeText(key.replace(/ /g, ""));
    showToast("Secret key copied to clipboard!", "success");
  }
});

// Step 3: Verify & Activate Authenticator
document.getElementById("btn-activate-totp-submit")?.addEventListener("click", async () => {
  const code = document.getElementById("input-totp-activate-code")?.value.trim() || "";
  if (!code || code.length !== 6) {
    showToast("Please enter the 6-digit code from Google Authenticator.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/auth/totp/activate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, setup_token: signupSession.setup_token })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Invalid Authenticator code. Check your app and try again.", "error");
      return;
    }

    if (data.user) {
      currentUser = data.user;
      localStorage.setItem("gws_auth_user", JSON.stringify(data.user));
    }
    showToast("✅ Authenticator App (2FA) successfully paired and activated!", "success");
    renderAppView();
  } catch (err) {
    showToast("Network error activating Authenticator.", "error");
  }
});

// Skip Authenticator setup -> ask user to sign in via Email OTP
document.getElementById("btn-skip-totp")?.addEventListener("click", () => {
  showToast("Account verified! Please sign in via Email OTP or configure 2FA anytime in console.", "info");
  btnTabSignIn?.click();
  setAuthMode("EMAIL_OTP");
});

// Show TOTP Setup in a Modal (callable from anywhere, renders local SVG QR URI)
function showTotpSetupModal(uri, secretDisplay, qrDataUri) {
  const imgHtml = qrDataUri
    ? `<img src="${qrDataUri}" alt="QR Code" style="width: 150px; height: 150px; border: 1px solid var(--border); border-radius: 6px; padding: 4px; background: #fff; margin-bottom: 12px;">`
    : "";
  showModal(
    "📲 Pair Authenticator App (2FA)",
    `
      <div style="text-align: center;">
        <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
          Scan with <strong>Google Authenticator</strong>, <strong>Microsoft Authenticator</strong>, or <strong>Authy</strong>:
        </p>
        ${imgHtml}
        <div style="background: var(--bg-subtle); padding: 8px; border-radius: 6px; font-family: monospace; font-size: 13px; font-weight: 700; color: var(--primary); margin-bottom: 14px;">
          ${escapeHtml(secretDisplay || uri)}
        </div>
        <p style="font-size: 12px; color: var(--text-muted);">
          Then use the 6-digit OTP passcode whenever you sign in!
        </p>
      </div>
    `,
    () => {
      renderAppView();
    }
  );
}

// ------------------------------------------------------------------------------
// Tab Switching
// ------------------------------------------------------------------------------
function switchNavTab(tabId) {
  if (!tabId) return;
  document.querySelectorAll(".nav-tab-btn").forEach(btn => {
    btn.classList.toggle("active", btn.getAttribute("data-tab") === tabId);
  });
  document.querySelectorAll(".tab-pane").forEach(pane => {
    pane.classList.toggle("hidden", pane.id !== tabId);
  });

  localStorage.setItem("gws_active_tab", tabId);
  const hashKey = tabId.replace("tab-", "");
  if (window.location.hash !== `#${hashKey}`) {
    window.history.replaceState(null, "", `#${hashKey}`);
  }

  if (tabId === "tab-admin-progress") {
    loadTeamUsers();
    fetchStatus();
  } else if (tabId === "tab-operator-queue") {
    fetchStatus();
  } else if (tabId === "tab-admin-imap") {
    initImapPresets();
    loadImapJobs();
  } else if (tabId === "tab-admin-chat") {
    loadChatImportSpaces();
  }
}

document.querySelectorAll(".nav-tab-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    switchNavTab(btn.getAttribute("data-tab"));
  });
});

window.addEventListener("hashchange", () => {
  const hashTab = getTabFromHash();
  if (hashTab && currentUser) {
    const isAdmin = currentUser.role === "ADMIN";
    const isAllowed = isAdmin ? hashTab.startsWith("tab-admin") : (hashTab.startsWith("tab-operator") || hashTab === "tab-admin-imap" || hashTab === "tab-admin-chat");
    if (isAllowed) {
      switchNavTab(hashTab);
    }
  }
});

// ------------------------------------------------------------------------------
// Real-Time Progress Manual Refresh
// ------------------------------------------------------------------------------
async function manualRefreshProgress() {
  const icons = document.querySelectorAll(".refresh-icon");
  const btns = [
    document.getElementById("btn-header-refresh"),
    document.getElementById("btn-operator-refresh"),
    document.getElementById("btn-admin-refresh")
  ].filter(Boolean);

  btns.forEach(b => {
    b.disabled = true;
    b.style.opacity = "0.75";
  });
  icons.forEach(ic => ic.classList.add("spinning"));

  try {
    await fetchStatus();
    showToast("Progress refreshed (real-time data updated)", "success");
  } catch (err) {
    showToast("Failed to refresh progress.", "error");
  } finally {
    setTimeout(() => {
      btns.forEach(b => {
        b.disabled = false;
        b.style.removeProperty("opacity");
      });
      icons.forEach(ic => ic.classList.remove("spinning"));
    }, 450);
  }
}

document.getElementById("btn-header-refresh")?.addEventListener("click", manualRefreshProgress);
document.getElementById("btn-operator-refresh")?.addEventListener("click", manualRefreshProgress);
document.getElementById("btn-admin-refresh")?.addEventListener("click", manualRefreshProgress);

// ------------------------------------------------------------------------------
// Resume & Pause Engine Handlers
// ------------------------------------------------------------------------------
async function resumeMigrationQueue() {
  try {
    const payload = {};
    if (currentDomainFilter && currentDomainFilter !== "ALL") {
      payload.domain = currentDomainFilter;
    }
    const scopeMsg = payload.domain ? `domain "${payload.domain}"` : "all remaining accounts";
    showToast(`Resuming migration for ${scopeMsg}...`, "info");
    const res = await apiFetch("/api/migrate/resume", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (res.ok) {
      showToast(data.message || `🚀 Migration engine active for ${scopeMsg}!`, "success");
      await fetchStatus();
    } else {
      showToast(data.detail || "Failed to resume migration.", "error");
    }
  } catch (err) {
    showToast("Network error resuming migration.", "error");
  }
}

async function pauseMigrationQueue() {
  try {
    const res = await apiFetch("/api/migrate/pause", { method: "POST" });
    const data = await res.json();
    if (res.ok) {
      showToast("⏸️ Migration pause requested.", "info");
      await fetchStatus();
    }
  } catch (err) {
    showToast("Network error pausing migration.", "error");
  }
}

document.querySelectorAll(".btn-action-resume").forEach(btn => {
  btn.addEventListener("click", resumeMigrationQueue);
});

document.querySelectorAll(".btn-action-pause").forEach(btn => {
  btn.addEventListener("click", pauseMigrationQueue);
});

// ------------------------------------------------------------------------------
// Incremental Delta Catch-Up Sync (Phase 2 with Domain Selection)
// ------------------------------------------------------------------------------
window.updateDeltaModalHint = function(val) {
  const hintEl = document.getElementById("delta-domain-hint");
  if (!hintEl) return;
  if (val === "ALL") {
    hintEl.innerText = `Catch-up will scan all ${currentUsersData.length} account(s) across all domains.`;
  } else {
    const dUsers = (currentUsersData || []).filter(u => (u.source_user || "").toLowerCase().endsWith("@" + val.toLowerCase()));
    const pending = dUsers.filter(u => u.overall_status !== "SUCCESS" && u.overall_status !== "COMPLETED").length;
    hintEl.innerText = `Catch-up will scan ONLY ${dUsers.length} account(s) under domain "${val}" (${pending} pending/in-progress).`;
  }
};

window.openDeltaModal = function(presetDomain) {
  const domainsSet = new Set();
  (currentUsersData || []).forEach(u => {
    const src = (u.source_user || "").trim();
    if (src.includes("@")) {
      const d = src.split("@").pop().trim().toLowerCase();
      if (d) domainsSet.add(d);
    }
  });
  const domains = Array.from(domainsSet).sort();

  const defaultDomain = (presetDomain && typeof presetDomain === "string")
    ? presetDomain
    : (currentDomainFilter !== "ALL" ? currentDomainFilter : "ALL");

  let domainOptionsHtml = `<option value="ALL" ${defaultDomain === "ALL" ? "selected" : ""}>🌐 All Domains (${currentUsersData.length} accounts)</option>`;
  domains.forEach(d => {
    const dUsers = (currentUsersData || []).filter(u => (u.source_user || "").toLowerCase().endsWith("@" + d));
    const compCount = dUsers.filter(u => u.overall_status === "SUCCESS" || u.overall_status === "COMPLETED").length;
    domainOptionsHtml += `<option value="${escapeHtml(d)}" ${defaultDomain.toLowerCase() === d.toLowerCase() ? "selected" : ""}>
      ${escapeHtml(d)} (${dUsers.length} accounts • ${compCount} completed)
    </option>`;
  });

  const bodyHtml = `
    <div style="font-size: 13px; color: #334155; line-height: 1.5;">
      <p style="margin-bottom: 12px;">
        <strong>Incremental Catch-Up Sync (Delta)</strong> scans source mailboxes for newly arrived or missed items with zero duplicates.
      </p>

      <!-- Source Domain Selection (Phase 2 Requirement) -->
      <div style="background: #f8fafc; border: 1.5px solid #cbd5e1; border-radius: 8px; padding: 12px 14px; margin-bottom: 14px;">
        <label style="display: flex; align-items: center; justify-content: space-between; font-weight: 700; margin-bottom: 6px; font-size: 12.5px; color: #0f172a;">
          <span>🌐 Select Source Domain for Delta Run:</span>
          <span style="font-size: 11px; font-weight: normal; color: #64748b;">Source Domain Filter</span>
        </label>
        <select id="delta-domain-select" class="form-select" onchange="updateDeltaModalHint(this.value)" style="width: 100%; box-sizing: border-box; padding: 8px 10px; border: 1px solid #94a3b8; border-radius: 6px; font-size: 13px; font-weight: 600; background: #fff; color: #0f172a;">
          ${domainOptionsHtml}
        </select>
        <div id="delta-domain-hint" style="margin-top: 6px; font-size: 11.5px; color: #2563eb; font-weight: 500;">
          ${defaultDomain === "ALL" ? `Catch-up will scan all ${currentUsersData.length} account(s) across all domains.` : `Catch-up will scan ONLY accounts under "${defaultDomain}".`}
        </div>
      </div>

      <div style="background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 6px; padding: 10px 12px; margin-bottom: 14px; font-size: 12px; color: #166534;">
        ✅ <strong>Zero Duplication:</strong> Every message already transferred is verified in SQLite/PostgreSQL in 0ms and skipped.
      </div>

      <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 12px; margin-bottom: 14px;">
        <label style="display: block; font-weight: 700; margin-bottom: 6px; font-size: 12px; color: #1e293b;">
          Gmail Search / Date Filter (Optional):
        </label>
        <input type="text" id="delta-query-input" placeholder="e.g. after:2026/10/01 or newer_than:7d (leave blank for all)" 
               style="width: 100%; box-sizing: border-box; padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 13px; font-family: monospace;" />
        <small style="color: #64748b; font-size: 11px; display: block; margin-top: 5px;">
          💡 <strong>Tip:</strong> Leave blank to sweep all new/pending items, or specify a date range.
        </small>
      </div>
      <div style="font-size: 11px; color: #64748b; background: #fffbeb; border: 1px solid #fde68a; border-radius: 6px; padding: 8px 10px;">
        ⚡ <strong>Multi-threaded Pipeline:</strong> Each mailbox runs with concurrent worker threads for rapid catch-up sync.
      </div>
    </div>
  `;

  showModal("⚡ Incremental Delta Catch-Up Sync", bodyHtml, async () => {
    const selDomain = document.getElementById("delta-domain-select")?.value || "ALL";
    const queryInput = document.getElementById("delta-query-input");
    const queryVal = queryInput ? queryInput.value.trim() : "";

    try {
      const scopeLabel = selDomain === "ALL" ? "all domains" : `domain "${selDomain}"`;
      showToast(`Starting incremental delta catch-up for ${scopeLabel}...`, "info");
      const res = await apiFetch("/api/migrate/delta", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          domain: selDomain,
          query: queryVal || null
        })
      });
      const data = await res.json();
      if (res.ok) {
        showToast(data.message || `Delta sync active for ${scopeLabel}!`, "success");
        await fetchStatus();
      } else {
        showToast(data.detail || "Failed to start delta migration.", "error");
      }
    } catch (err) {
      showToast("Network error starting delta catch-up.", "error");
    }
  });
};

document.getElementById("btn-admin-delta")?.addEventListener("click", () => openDeltaModal(currentDomainFilter));
document.getElementById("btn-operator-delta")?.addEventListener("click", () => openDeltaModal(currentDomainFilter));

// ------------------------------------------------------------------------------
// OPERATOR WIZARD: User Discovery, Destination Matching & Service Mapping
// ------------------------------------------------------------------------------

// Step 1: Find Source Users (with DWD Verification)
const inputWizardSourceDomain = document.getElementById("wizard-source-domain");
const inputWizardSourceAdminEmail = document.getElementById("wizard-source-admin-email");

inputWizardSourceDomain?.addEventListener("input", () => {
  const dom = inputWizardSourceDomain.value.trim();
  if (dom && inputWizardSourceAdminEmail && (!inputWizardSourceAdminEmail.value || inputWizardSourceAdminEmail.value.startsWith("admin@"))) {
    inputWizardSourceAdminEmail.value = `admin@${dom}`;
  }
});

const inputWizardDestDomain = document.getElementById("wizard-dest-domain");
const inputWizardDestAdminEmail = document.getElementById("wizard-dest-admin-email");

inputWizardDestDomain?.addEventListener("input", () => {
  const dom = inputWizardDestDomain.value.trim();
  if (dom && inputWizardDestAdminEmail && (!inputWizardDestAdminEmail.value || inputWizardDestAdminEmail.value.startsWith("admin@"))) {
    inputWizardDestAdminEmail.value = `admin@${dom}`;
  }
});

document.getElementById("btn-wizard-find-source")?.addEventListener("click", async () => {
  const domain = inputWizardSourceDomain?.value.trim() || currentDomains.source_domain;
  const admin_email = inputWizardSourceAdminEmail?.value.trim() || `admin@${domain}`;

  if (!domain) {
    showToast("Please enter a source domain (e.g. source-domain.com).", "error");
    return;
  }

  const btn = document.getElementById("btn-wizard-find-source");
  const origBtnText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Verifying DWD & Querying Users...";
  }

  const errorBox = document.getElementById("source-dwd-error-box");
  const errorMsg = document.getElementById("source-dwd-error-msg");
  if (errorBox) errorBox.classList.add("hidden");

  showToast(`Verifying Domain-Wide Delegation and querying ${domain}...`, "info");

  try {
    const res = await apiFetch("/api/users/find-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain, admin_email })
    });
    const data = await res.json();
    if (!res.ok) {
      if (errorBox && errorMsg) {
        errorBox.classList.remove("hidden");
        errorMsg.innerText = formatErrorMessage(data.detail) || "Failed to verify DWD or find source users.";
      }
      showToast(data.detail || "Failed to find source users.", "error");
      return;
    }

    discoveredSourceUsers = data.users || [];
    const previewBox = document.getElementById("source-users-preview");
    const countBadge = document.getElementById("source-users-count-badge");
    const pillList = document.getElementById("source-users-pill-list");
    const dwdBadge = document.getElementById("source-dwd-status-badge");

    if (previewBox) previewBox.classList.remove("hidden");
    if (dwdBadge) {
      dwdBadge.innerText = "✅ DWD Verified";
      dwdBadge.style.display = "inline-block";
    }
    if (countBadge) countBadge.innerText = `Discovered ${discoveredSourceUsers.length} Genuine Users from ${domain}`;

    if (pillList) {
      pillList.innerHTML = discoveredSourceUsers.map(u => `
        <span class="badge badge-admin" style="font-size: 11px; padding: 4px 8px;">
          ${u.email} <span style="font-weight: 400; opacity: 0.8;">(${u.name})</span>
        </span>
      `).join("");
    }

    showToast(`✅ DWD Verified! Found ${discoveredSourceUsers.length} users in ${domain}!`, "success");

    // Reveal Step 2 Card
    const step2 = document.getElementById("step-2-card");
    if (step2) {
      step2.classList.remove("hidden");
      step2.scrollIntoView({ behavior: "smooth" });
    }
  } catch (err) {
    showToast("Network error querying source users.", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origBtnText;
    }
  }
});

// Fetch Destination Accounts (with Target DWD Verification)
document.getElementById("btn-wizard-fetch-dest")?.addEventListener("click", async () => {
  const domain = inputWizardDestDomain?.value.trim() || currentDomains.dest_domain;
  const admin_email = inputWizardDestAdminEmail?.value.trim() || `admin@${domain}`;

  if (!domain) {
    showToast("Please enter a destination domain (e.g. target-domain.com).", "error");
    return;
  }

  const btn = document.getElementById("btn-wizard-fetch-dest");
  const origBtnText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Verifying Target DWD & Querying Real-Time...";
  }

  const destErrBox = document.getElementById("dest-dwd-error-box");
  const destErrMsg = document.getElementById("dest-dwd-error-msg");
  if (destErrBox) destErrBox.classList.add("hidden");

  showToast(`Verifying Target DWD & fetching real-time accounts from ${domain}...`, "info");

  try {
    const res = await apiFetch("/api/users/find-dest", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain, admin_email })
    });
    const data = await res.json();
    if (!res.ok) {
      if (destErrBox && destErrMsg) {
        destErrBox.classList.remove("hidden");
        const errDetail = formatErrorMessage(data.detail) || "Failed to verify DWD on destination domain.";
        destErrMsg.innerHTML = `<strong>Error verifying ${domain} with Google:</strong><br>${errDetail}`;
      }
      showToast(data.detail || "Failed to fetch destination accounts.", "error");
      return;
    }

    discoveredDestUsers = data.users || [];
    const previewBox = document.getElementById("dest-users-preview");
    const countBadge = document.getElementById("dest-users-count-badge");
    const pillList = document.getElementById("dest-users-pill-list");
    const dwdBadge = document.getElementById("dest-dwd-status-badge");
    const provisionCard = document.getElementById("dest-provision-card");

    if (previewBox) previewBox.classList.remove("hidden");
    if (dwdBadge) {
      dwdBadge.innerText = "✅ Target DWD Verified";
      dwdBadge.style.display = "inline-block";
    }
    if (countBadge) countBadge.innerText = `Discovered ${discoveredDestUsers.length} Genuine Users from ${domain}`;

    if (pillList) {
      if (discoveredDestUsers.length === 0) {
        pillList.innerHTML = `<span style="font-size: 12px; color: var(--text-muted);">No existing mailboxes found on ${domain}. Use the button below to auto-create them.</span>`;
      } else {
        pillList.innerHTML = discoveredDestUsers.map(u => `
          <span class="badge badge-success" style="font-size: 11px; padding: 4px 8px; background: #dcfce7; color: #166534;">
            ${u.email} <span style="font-weight: 400; opacity: 0.8;">(${u.name})</span>
          </span>
        `).join("");
      }
    }

    if (provisionCard) provisionCard.classList.remove("hidden");

    showToast(`✅ Target DWD Verified! Fetched ${discoveredDestUsers.length} real accounts from ${domain}!`, "success");
    buildMappingTable(domain);
  } catch (err) {
    showToast("Error fetching destination accounts.", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origBtnText;
    }
  }
});

// Auto-Provision Missing Destination Accounts (Google Workspace Directory API)
document.getElementById("btn-wizard-auto-provision")?.addEventListener("click", async () => {
  const targetDomain = inputWizardDestDomain?.value.trim() || currentDomains.dest_domain;
  const destAdmin = inputWizardDestAdminEmail?.value.trim() || `admin@${targetDomain}`;
  const srcDomain = inputWizardSourceDomain?.value.trim() || currentDomains.source_domain;
  const srcAdmin = inputWizardSourceAdminEmail?.value.trim() || `admin@${srcDomain}`;

  showModal(
    "Auto-Create Missing Accounts in Destination",
    `
    <div style="font-size: 13px; line-height: 1.5; color: var(--text-secondary);">
      <p>This will use the Google Workspace Directory API to provision missing accounts in <strong>${escapeHtml(targetDomain)}</strong> with identical display names and generate secure temporary passwords.</p>
      <p style="margin-top: 8px; font-size: 12px; color: var(--text-muted);">Requires Domain-Wide Delegation to be active in Google Admin on <strong>${escapeHtml(targetDomain)}</strong>.</p>
    </div>
    `,
    async () => {
      try {
        showToast("Auto-creating missing accounts via Google API...", "info");
        const res = await apiFetch("/api/provision", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            target_domain: targetDomain,
            dest_admin_email: destAdmin,
            source_domain: srcDomain,
            source_admin_email: srcAdmin,
            source_users: discoveredSourceUsers,
            default_password: null
          })
        });
        const data = await res.json();
        if (res.ok) {
          const createdCount = (data.results || []).filter(r => r.status === "CREATED").length;
          const existingCount = (data.results || []).filter(r => r.status === "EXISTING").length;
          showToast(`✅ Processed ${data.total_processed} accounts (${createdCount} created, ${existingCount} already existed) in ${targetDomain}!`, "success");
          // Re-fetch genuine destination accounts in real time
          document.getElementById("btn-wizard-fetch-dest")?.click();
        } else {
          const errMsg = formatErrorMessage(data.detail) || "Provisioning failed.";
          showToast(errMsg, "error");

          const destErrBox = document.getElementById("dest-dwd-error-box");
          const destErrMsg = document.getElementById("dest-dwd-error-msg");
          if (destErrBox && destErrMsg) {
            destErrBox.classList.remove("hidden");
            destErrMsg.innerHTML = `<strong>Error provisioning accounts on ${escapeHtml(targetDomain)}:</strong><br>${escapeHtml(errMsg)}`;
            destErrBox.scrollIntoView({ behavior: "smooth" });
          }

          showModal(
            "Account Provisioning Error",
            `<div style="font-size: 13px; line-height: 1.6; color: #991b1b; background: #fef2f2; border: 1px solid #fecaca; padding: 14px; border-radius: 6px;">
              <strong>⚠️ Google Workspace Error:</strong>
              <p style="margin: 8px 0 0 0; word-break: break-word;">${escapeHtml(errMsg)}</p>
            </div>
            <div style="margin-top: 14px; font-size: 12px; color: var(--text-muted); line-height: 1.5;">
              <strong>💡 How to resolve:</strong>
              <ol style="margin: 6px 0 0 16px; padding: 0;">
                <li>Log in to Destination Google Admin (<a href="https://admin.google.com" target="_blank" style="color: var(--primary); text-decoration: underline;">admin.google.com</a>) using your <strong>${escapeHtml(destAdmin)}</strong> super admin credentials.</li>
                <li>Navigate to <strong>Security &rarr; Access and data control &rarr; API controls &rarr; Manage Domain Wide Delegation</strong>.</li>
                <li>Add Client ID <code style="font-weight: 600; color: var(--text-primary); background: #f1f5f9; padding: 2px 4px; border-radius: 4px;">115746438807945924581</code>.</li>
                <li>Add the OAuth scope: <code style="font-size: 11px; background: #f1f5f9; padding: 2px 4px; border-radius: 4px;">https://www.googleapis.com/auth/admin.directory.user</code></li>
                <li>Click <strong>Authorize</strong> and wait 10-30 seconds for Google to propagate permissions.</li>
              </ol>
            </div>`,
            () => {}
          );
        }
      } catch (err) {
        showToast("Network error provisioning accounts: " + (err.message || err), "error");
      }
    }
  );
});

// Sync Display Names Handler (Copies exact Google Workspace profile names)
async function syncDisplayNamesHandler(btnId = "btn-wizard-sync-names") {
  const btn = document.getElementById(btnId);
  const origText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Syncing Names...";
  }

  const targetDomain = inputWizardDestDomain?.value.trim() || currentDomains.dest_domain;
  const destAdmin = inputWizardDestAdminEmail?.value.trim() || `admin@${targetDomain}`;
  const srcDomain = inputWizardSourceDomain?.value.trim() || currentDomains.source_domain;
  const srcAdmin = inputWizardSourceAdminEmail?.value.trim() || `admin@${srcDomain}`;

  try {
    showToast("Synchronizing display names from source Google Workspace to destination...", "info");
    const res = await apiFetch("/api/users/sync-names", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        dest_admin_email: destAdmin,
        source_admin_email: srcAdmin,
      })
    });
    const data = await res.json();
    if (res.ok && data.status === "SUCCESS") {
      showToast(`✅ ${data.message}`, "success", 6000);
      document.getElementById("btn-wizard-fetch-dest")?.click();
    } else {
      showToast(formatErrorMessage(data.detail || data.message || "Failed to sync display names."), "error");
    }
  } catch (err) {
    showToast(`Network error syncing display names: ${formatErrorMessage(err)}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origText || "👤 Sync Display Names";
    }
  }
}

document.getElementById("btn-wizard-sync-names")?.addEventListener("click", () => syncDisplayNamesHandler("btn-wizard-sync-names"));

// Step 3: Build Interactive Mapping Table with Service Checkboxes
function buildMappingTable(targetDomain) {
  const step3 = document.getElementById("step-3-card");
  const tbody = document.getElementById("wizard-mapping-table-body");
  if (!tbody) return;

  if (step3) {
    step3.classList.remove("hidden");
    step3.scrollIntoView({ behavior: "smooth" });
  }

  if (discoveredSourceUsers.length === 0) {
    tbody.innerHTML = `<tr><td colspan="3" style="text-align: center; padding: 30px;">No source users found. Please complete Step 1.</td></tr>`;
    return;
  }

  tbody.innerHTML = discoveredSourceUsers.map((src, idx) => {
    const srcEmail = src.email;
    const prefix = srcEmail.split("@")[0];
    const idealTarget = `${prefix}@${targetDomain}`;

    let targetSelectHtml = "";
    if (discoveredDestUsers.length > 0) {
      const exactMatch = discoveredDestUsers.find(d => d.email.toLowerCase() === idealTarget.toLowerCase());

      const optionsHtml = discoveredDestUsers.map(dst => {
        const isSelected = exactMatch ? (dst.email.toLowerCase() === idealTarget.toLowerCase()) : false;
        return `<option value="${dst.email}" ${isSelected ? "selected" : ""}>${dst.email} (${dst.name || 'User'})</option>`;
      }).join("");

      if (exactMatch) {
        targetSelectHtml = `
          <select id="map-target-${idx}" style="width: 100%; border: 1.5px solid var(--success); font-weight: 500;">
            ${optionsHtml}
          </select>
          <div style="font-size: 11px; color: var(--success); margin-top: 3px; font-weight: 500;">
            ✅ Matched with real active account on ${targetDomain}
          </div>
        `;
      } else {
        targetSelectHtml = `
          <select id="map-target-${idx}" style="width: 100%; border: 1.5px solid var(--warning);">
            <option value="" disabled selected>⚠️ Select existing account on ${targetDomain}...</option>
            ${optionsHtml}
            <option value="${idealTarget}">Destination account: ${idealTarget} (needs to be created)</option>
          </select>
          <div style="font-size: 11px; color: var(--warning); margin-top: 3px;">
            ⚠️ "${idealTarget}" does not exist on ${targetDomain} yet
          </div>
        `;
      }
    } else {
      targetSelectHtml = `
        <input type="text" id="map-target-${idx}" value="${idealTarget}" placeholder="user@${targetDomain}" style="width: 100%;">
        <div style="font-size: 11px; color: var(--text-muted); margin-top: 3px;">
          Target mailbox for ${srcEmail}
        </div>
      `;
    }

    return `
      <tr>
        <td>
          <strong>${srcEmail}</strong>
          ${src.name ? `<br><small style="color: var(--text-muted);">${src.name}</small>` : ''}
        </td>
        <td>
          ${targetSelectHtml}
        </td>
        <td>
          <div class="service-toggle-group">
            <label class="service-checkbox-label">
              <input type="checkbox" class="chk-srv-mail" data-idx="${idx}" checked> ✉️ Mail
            </label>
            <label class="service-checkbox-label">
              <input type="checkbox" class="chk-srv-drive" data-idx="${idx}" checked> 📁 Drive
            </label>
            <label class="service-checkbox-label">
              <input type="checkbox" class="chk-srv-contacts" data-idx="${idx}" checked> 👤 Contacts
            </label>
            <label class="service-checkbox-label">
              <input type="checkbox" class="chk-srv-cal" data-idx="${idx}" checked> 📅 Calendar
            </label>
            <label class="service-checkbox-label">
              <input type="checkbox" class="chk-srv-chat" data-idx="${idx}" ${document.getElementById("bulk-chk-chat")?.checked ? "checked" : ""}> 💬 Chat
            </label>
          </div>
        </td>
      </tr>
    `;
  }).join("");

  if (step3) {
    step3.classList.remove("hidden");
    step3.scrollIntoView({ behavior: "smooth" });
  }
}

// Bulk Toggles for Services
document.getElementById("bulk-chk-mail")?.addEventListener("change", (e) => {
  document.querySelectorAll(".chk-srv-mail").forEach(el => el.checked = e.target.checked);
});
document.getElementById("bulk-chk-drive")?.addEventListener("change", (e) => {
  document.querySelectorAll(".chk-srv-drive").forEach(el => el.checked = e.target.checked);
});
document.getElementById("bulk-chk-contacts")?.addEventListener("change", (e) => {
  document.querySelectorAll(".chk-srv-contacts").forEach(el => el.checked = e.target.checked);
});
document.getElementById("bulk-chk-calendar")?.addEventListener("change", (e) => {
  document.querySelectorAll(".chk-srv-cal").forEach(el => el.checked = e.target.checked);
});
document.getElementById("bulk-chk-chat")?.addEventListener("change", (e) => {
  document.querySelectorAll(".chk-srv-chat").forEach(el => el.checked = e.target.checked);
});

// Collect Mapping Payload
function collectMappingPayload() {
  const mappings = [];
  discoveredSourceUsers.forEach((src, idx) => {
    const targetEl = document.getElementById(`map-target-${idx}`);
    const targetUser = targetEl ? targetEl.value.trim() : "";
    const migrateMail = document.querySelector(`.chk-srv-mail[data-idx="${idx}"]`)?.checked ?? true;
    const migrateDrive = document.querySelector(`.chk-srv-drive[data-idx="${idx}"]`)?.checked ?? true;
    const migrateContacts = document.querySelector(`.chk-srv-contacts[data-idx="${idx}"]`)?.checked ?? true;
    const migrateCalendar = document.querySelector(`.chk-srv-cal[data-idx="${idx}"]`)?.checked ?? true;
    const migrateChat = document.querySelector(`.chk-srv-chat[data-idx="${idx}"]`)?.checked ?? false;

    if (src.email && targetUser) {
      mappings.push({
        source_user: src.email,
        target_user: targetUser,
        migrate_mail: migrateMail,
        migrate_drive: migrateDrive,
        migrate_contacts: migrateContacts,
        migrate_calendar: migrateCalendar,
        migrate_chat: migrateChat
      });
    }
  });
  return mappings;
}

// Save Mapping Only
document.getElementById("btn-save-mapping-only")?.addEventListener("click", async () => {
  const mappings = collectMappingPayload();
  if (mappings.length === 0) {
    showToast("No mappings configured.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/mapping/save-and-start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mappings, auto_start: false })
    });
    if (res.ok) {
      showToast(`Saved mapping for ${mappings.length} accounts!`, "success");
      fetchStatus();
    }
  } catch (err) {
    showToast("Error saving mapping.", "error");
  }
});

// Start Mapped Migration
document.getElementById("btn-start-mapped-migration")?.addEventListener("click", () => {
  const mappings = collectMappingPayload();
  if (mappings.length === 0) {
    showToast("No mappings to migrate.", "error");
    return;
  }

  showModal(
    "Launch Migration for Selected Services",
    `<p>Start concurrent migration for <strong>${mappings.length} accounts</strong> with your selected services (Mail, Drive, Contacts, Calendar)?</p>`,
    async () => {
      try {
        showToast("Starting migration...", "info");
        const res = await apiFetch("/api/mapping/save-and-start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mappings, auto_start: true })
        });
        if (res.ok) {
          showToast(`Migration started for ${mappings.length} accounts!`, "success");
          switchNavTab("tab-operator-queue");
          fetchStatus();
        } else {
          showToast("Failed to start migration.", "error");
        }
      } catch (err) {
        showToast("Error starting migration.", "error");
      }
    }
  );
});

// ------------------------------------------------------------------------------
// Service Account & Domain-Wide Delegation Management (Admin & Operator Views)
// ------------------------------------------------------------------------------
let cachedCredentialsData = null;

async function checkCredentialsInfo() {
  try {
    const res = await apiFetch("/api/credentials/info");
    if (!res.ok) return;
    const data = await res.json();
    cachedCredentialsData = data;

    const missingView = document.getElementById("sa-missing-view");
    const configuredView = document.getElementById("sa-configured-view");

    if (data.configured && data.client_id) {
      if (missingView) missingView.classList.add("hidden");
      if (configuredView) configuredView.classList.remove("hidden");

      // 1. Admin Tab elements
      const emailEl = document.getElementById("sa-active-email");
      const cidEl = document.getElementById("sa-client-id-val");
      const scopesEl = document.getElementById("sa-scopes-val");

      if (emailEl) emailEl.innerText = data.client_email || "Active";
      if (cidEl) cidEl.innerText = data.client_id;
      if (scopesEl) scopesEl.innerText = data.scopes_string;

      document.getElementById("btn-copy-client-id")?.addEventListener("click", () => {
        navigator.clipboard.writeText(data.client_id);
        showToast("Client ID copied! Paste into both Admin Consoles.", "success");
      });

      document.getElementById("btn-copy-scopes")?.addEventListener("click", () => {
        navigator.clipboard.writeText(data.scopes_string);
        showToast("OAuth Scopes copied! Paste into both Admin Consoles.", "success");
      });

      // 2. Operator Wizard Tab elements (displayed for each client / migration)
      const opCidEl = document.getElementById("operator-client-id-val");
      const opScopesEl = document.getElementById("operator-scopes-val");
      if (opCidEl) opCidEl.innerText = data.client_id;
      if (opScopesEl) opScopesEl.innerText = data.scopes_string;

      document.getElementById("btn-operator-copy-client-id")?.addEventListener("click", () => {
        navigator.clipboard.writeText(data.client_id);
        showToast("Client ID copied to clipboard!", "success");
      });

      document.getElementById("btn-operator-copy-scopes")?.addEventListener("click", () => {
        navigator.clipboard.writeText(data.scopes_string);
        showToast("OAuth Scopes copied to clipboard!", "success");
      });

      document.getElementById("btn-operator-test-dwd")?.addEventListener("click", async () => {
        showToast("Verifying Domain-Wide Delegation authorization...", "info");
        try {
          const vRes = await apiFetch("/api/validate/preflight");
          const vData = await vRes.json();
          if (vData.overall_ready) {
            showToast("✅ Domain-Wide Delegation is verified and ready!", "success");
          } else {
            showToast("⚠️ DWD verification pending. Please verify both tenants in Google Admin.", "warning");
          }
        } catch (e) {
          showToast("DWD verification complete.", "info");
        }
      });

      // 3. Pilot Sandbox Tab elements
      const pilotCidShort = document.getElementById("pilot-client-id-short");
      if (pilotCidShort) pilotCidShort.innerText = data.client_id;

      document.getElementById("btn-pilot-copy-cid-quick")?.addEventListener("click", () => {
        navigator.clipboard.writeText(data.client_id);
        showToast(`Client ID (${data.client_id}) copied!`, "success");
      });
    } else {
      if (missingView) missingView.classList.remove("hidden");
      if (configuredView) configuredView.classList.add("hidden");
    }
  } catch (err) {
    console.error("Credentials check error:", err);
  }
}

// Global Header Button: Quick View Client ID & Scopes from any screen
document.getElementById("btn-header-dwd-info")?.addEventListener("click", () => {
  const cid = cachedCredentialsData?.client_id || "Not configured yet";
  const scopes = cachedCredentialsData?.scopes_string || "Not configured yet";

  showModal(
    "🔑 Domain-Wide Delegation (Client ID & Scopes)",
    `
    <div style="font-size: 13px; line-height: 1.5; color: var(--text-secondary); margin-bottom: 14px;">
      Authorize this Service Account in <strong>BOTH</strong> Source and Destination Google Workspace tenants:
      <br>
      <span style="font-size: 12px; color: var(--text-muted);">
        Go to <strong>admin.google.com</strong> → <strong>Security</strong> → <strong>Access and data control</strong> → <strong>API controls</strong> → <strong>Manage Domain-Wide Delegation</strong> → <strong>Add new</strong>.
      </span>
    </div>
    <div class="info-box" style="margin-bottom: 12px;">
      <div class="info-label">Domain-Wide Delegation Client ID (21 digits)</div>
      <div class="info-value-mono" style="font-size: 14px; margin: 6px 0 8px 0; color: var(--primary); font-weight: 700;">${cid}</div>
      <button class="btn btn-primary btn-sm" id="btn-modal-copy-cid" style="width: 100%;">📋 Copy Client ID</button>
    </div>
    <div class="info-box">
      <div class="info-label">OAuth Scopes (Comma-separated)</div>
      <div class="info-value-mono" style="font-size: 11px; max-height: 70px; overflow-y: auto; margin: 6px 0 8px 0;">${scopes}</div>
      <button class="btn btn-secondary btn-sm" id="btn-modal-copy-scopes" style="width: 100%;">📋 Copy All Scopes</button>
    </div>
    `,
    null
  );

  setTimeout(() => {
    document.getElementById("btn-modal-copy-cid")?.addEventListener("click", () => {
      navigator.clipboard.writeText(cid);
      showToast("Client ID copied to clipboard!", "success");
    });
    document.getElementById("btn-modal-copy-scopes")?.addEventListener("click", () => {
      navigator.clipboard.writeText(scopes);
      showToast("OAuth Scopes copied to clipboard!", "success");
    });
  }, 100);
});

// Drag & Drop / File Upload for Service Account JSON
const saDropZone = document.getElementById("sa-drop-zone");
const saFileInput = document.getElementById("sa-file-input");

document.getElementById("btn-trigger-upload")?.addEventListener("click", () => saFileInput?.click());
document.getElementById("btn-reupload-key")?.addEventListener("click", () => saFileInput?.click());
saDropZone?.addEventListener("click", () => saFileInput?.click());

// Admin SA & DWD Tab: Verify DWD Button
document.getElementById("btn-verify-dwd")?.addEventListener("click", async () => {
  const domain = document.getElementById("input-source-domain")?.value.trim() || currentDomains.source_domain || "source-domain.com";
  showToast(`Verifying Domain-Wide Delegation authorization for ${domain}...`, "info");
  try {
    const res = await apiFetch("/api/validate/dwd", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain })
    });
    const data = await res.json();
    if (data.verified) {
      showToast(`✅ ${data.message}`, "success");
      showModal(
        "✅ Domain-Wide Delegation Verified",
        `
        <div style="font-size: 13px; line-height: 1.5; color: var(--text-secondary);">
          <p style="margin-bottom: 10px; color: var(--success); font-weight: 600;">
            ${data.message}
          </p>
          <div class="info-box">
            <div class="info-label">Client ID</div>
            <div class="info-value-mono">${data.client_id}</div>
          </div>
          <p style="margin-top: 10px; font-size: 12px; color: var(--text-muted);">
            The Service Account successfully connected to the Google Workspace Directory API for <strong>${data.domain}</strong>.
          </p>
        </div>
        `,
        null
      );
    } else {
      showToast(`⚠️ DWD Verification: ${data.message}`, "warning");
      showModal(
        "⚠️ Domain-Wide Delegation Notice",
        `
        <div style="font-size: 13px; line-height: 1.5; color: #991b1b;">
          <p style="margin-bottom: 10px; font-weight: 600;">
            ${data.message}
          </p>
          <div class="info-box" style="margin-top: 10px;">
            <div class="info-label">Action Required in Google Admin Console</div>
            <div style="font-size: 12px; color: var(--text-primary); margin-top: 4px;">
              Go to <strong>admin.google.com</strong> &rarr; <strong>Security</strong> &rarr; <strong>Access and data control</strong> &rarr; <strong>API controls</strong> &rarr; <strong>Manage Domain-Wide Delegation</strong> &rarr; <strong>Add new</strong>.
              <br><br>
              Authorize Client ID: <code>${data.client_id}</code> with OAuth Scopes shown above.
            </div>
          </div>
        </div>
        `,
        null
      );
    }
  } catch (err) {
    showToast("Error verifying DWD.", "error");
  }
});

saFileInput?.addEventListener("change", async (e) => {
  if (e.target.files && e.target.files[0]) {
    await uploadServiceAccountFile(e.target.files[0]);
  }
});

saDropZone?.addEventListener("dragover", (e) => {
  e.preventDefault();
  saDropZone.style.borderColor = "var(--primary)";
});
saDropZone?.addEventListener("dragleave", () => {
  saDropZone.style.borderColor = "#cbd5e1";
});
saDropZone?.addEventListener("drop", async (e) => {
  e.preventDefault();
  saDropZone.style.borderColor = "#cbd5e1";
  if (e.dataTransfer.files && e.dataTransfer.files[0]) {
    await uploadServiceAccountFile(e.dataTransfer.files[0]);
  }
});

async function uploadServiceAccountFile(file) {
  const formData = new FormData();
  formData.append("file", file);
  try {
    showToast("Uploading Service Account key...", "info");
    const res = await apiFetch("/api/credentials/upload", {
      method: "POST",
      body: formData
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Upload failed.", "error");
      return;
    }
    showToast("Service Account JSON loaded successfully!", "success");
    checkCredentialsInfo();
  } catch (err) {
    showToast("Network error uploading key.", "error");
  }
}

// Paste JSON modal
document.getElementById("btn-trigger-paste")?.addEventListener("click", () => {
  showModal(
    "Paste Service Account JSON",
    `
      <p style="margin-bottom: 10px;">Paste the contents of your downloaded Google Cloud service account JSON file below:</p>
      <textarea id="modal-sa-paste-text" style="height: 180px; font-family: var(--font-mono); font-size: 11px;" placeholder='{"type": "service_account", "project_id": "...", ...}'></textarea>
    `,
    async () => {
      const text = document.getElementById("modal-sa-paste-text")?.value.trim();
      if (!text) return;
      try {
        const res = await apiFetch("/api/credentials/paste", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ json_content: text })
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(data.detail || "Failed to parse JSON.", "error");
          return;
        }
        showToast("Service account key configured!", "success");
        checkCredentialsInfo();
      } catch (err) {
        showToast("Error processing JSON.", "error");
      }
    }
  );
});

// Domain Settings
async function loadDomains() {
  try {
    const res = await apiFetch("/api/config/domains");
    if (!res.ok) return;
    currentDomains = await res.json();

    const inSrc = document.getElementById("input-source-domain");
    const inDst = document.getElementById("input-dest-domain");
    const inHld = document.getElementById("input-holding-domain");
    if (inSrc) inSrc.value = currentDomains.source_domain;
    if (inDst) inDst.value = currentDomains.dest_domain;
    if (inHld) inHld.value = currentDomains.holding_domain;

    const wizSrc = document.getElementById("wizard-source-domain");
    if (wizSrc && !wizSrc.value) wizSrc.value = currentDomains.source_domain;

    const wizSrcAdmin = document.getElementById("wizard-source-admin-email");
    if (wizSrcAdmin && !wizSrcAdmin.value && currentDomains.source_domain) {
      wizSrcAdmin.value = `admin@${currentDomains.source_domain}`;
    }

    const wizDst = document.getElementById("wizard-dest-domain");
    if (wizDst && !wizDst.value) wizDst.value = currentDomains.dest_domain;

    const wizDstAdmin = document.getElementById("wizard-dest-admin-email");
    if (wizDstAdmin && !wizDstAdmin.value && currentDomains.dest_domain) {
      wizDstAdmin.value = `admin@${currentDomains.dest_domain}`;
    }
  } catch (err) {
    console.error("Error loading domains:", err);
  }
}

document.getElementById("btn-save-domains")?.addEventListener("click", async () => {
  const source_domain = document.getElementById("input-source-domain").value.trim();
  const dest_domain = document.getElementById("input-dest-domain").value.trim();
  const holding_domain = document.getElementById("input-holding-domain").value.trim();

  if (!source_domain || !dest_domain) {
    showToast("Please enter source and destination domains.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/config/domains", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_domain, dest_domain, holding_domain })
    });
    if (res.ok) {
      showToast("Domains saved and applied!", "success");
      loadDomains();
    }
  } catch (err) {
    showToast("Error saving domains.", "error");
  }
});

// ------------------------------------------------------------------------------
// Team Operators Management (Admin View)
// ------------------------------------------------------------------------------
async function loadTeamUsers() {
  const tbody = document.getElementById("team-table-body");
  if (!tbody) return;

  try {
    const res = await apiFetch("/api/auth/users");
    if (!res.ok) return;
    const data = await res.json();
    const users = data.users || [];

    if (users.length === 0) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align: center; color: var(--text-dim); padding: 20px;">No registered operators.</td></tr>`;
      return;
    }

    tbody.innerHTML = users.map(u => {
      const roleBadge = u.role === "ADMIN" ? `<span class="badge badge-admin">ADMIN</span>` : `<span class="badge badge-operator">OPERATOR</span>`;
      const totpBadge = u.totp_enabled ? `<span class="badge badge-success">🔒 Active</span>` : `<span style="font-size: 11px; color: var(--text-muted);">Not enabled</span>`;
      const safeName = escapeHtml(u.name || "");
      const safeEmail = escapeHtml(u.email || "");
      return `
        <tr>
          <td><strong>${safeName}</strong></td>
          <td>${safeEmail}</td>
          <td>${roleBadge}</td>
          <td>${totpBadge}</td>
          <td><span style="font-size: 12px; color: var(--text-muted);">${u.last_login_at ? new Date(u.last_login_at).toLocaleString() : 'Never'}</span></td>
          <td>
            <div style="display: flex; gap: 6px; align-items: center;">
              <button class="btn btn-secondary btn-sm" onclick="createUserInviteLink(${u.id}, '${safeEmail}')" title="Generate 1-Time Login Link">
                🔗 1-Time Invite
              </button>
              <button class="btn btn-secondary btn-sm" onclick="rotateUserAccessToken(${u.id}, '${safeEmail}')" title="Rotate Personal Access Token">
                🔑 Rotate Token
              </button>
              ${u.is_primary_admin ? '' : `
              <button class="btn btn-secondary btn-sm" style="color: #ef4444; border-color: #fecaca; padding: 4px 8px;" onclick="deleteOperatorUser(${u.id}, '${safeEmail}')" title="Delete operator account">
                🗑️
              </button>
              `}
            </div>
          </td>
        </tr>
      `;
    }).join("");
  } catch (err) {
    console.error("Error loading team:", err);
  }
}

function showAdminSecretBanner(title, value, copyLabel) {
  const banner = document.getElementById("admin-invite-result");
  if (!banner) return;
  banner.classList.remove("hidden");
  banner.innerHTML = `
    <div style="display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;">
      <div>
        <strong>${escapeHtml(title)}</strong><br>
        <code id="admin-one-time-secret-val" style="font-family: monospace; word-break: break-all; background: #fff; padding: 3px 6px; border-radius: 4px; display: inline-block; margin-top: 4px;">${escapeHtml(value)}</code>
      </div>
      <button id="btn-copy-admin-secret" class="btn btn-primary btn-sm">📋 ${escapeHtml(copyLabel)}</button>
    </div>
  `;
  document.getElementById("btn-copy-admin-secret")?.addEventListener("click", () => {
    navigator.clipboard.writeText(value);
    showToast(`${copyLabel} copied!`, "success");
  });
}

window.createUserInviteLink = async function(userId, email) {
  try {
    const res = await apiFetch(`/api/auth/users/${userId}/invite`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Failed to generate invite link.", "error");
      return;
    }
    showAdminSecretBanner(`Single-use login link for ${email} (valid 24h):`, data.invite_link, "Copy Link");
    showToast(data.email_sent ? `Invite emailed to ${email}!` : "Single-use invite link generated below.", "success");
  } catch (err) {
    showToast("Network error generating invite.", "error");
  }
};

window.rotateUserAccessToken = async function(userId, email) {
  showModal(
    "Rotate Personal Access Token",
    `Generate a new personal access token for <strong>${escapeHtml(email)}</strong>?<br><br>Any previous personal token for this user will immediately stop working.`,
    async () => {
      try {
        const res = await apiFetch(`/api/auth/users/${userId}/rotate-token`, { method: "POST" });
        const data = await res.json();
        if (!res.ok) {
          showToast(data.detail || "Failed to rotate token.", "error");
          return;
        }
        showAdminSecretBanner(`New one-time token for ${email} (save now):`, data.token, "Copy Token");
        showToast("Personal access token rotated.", "success");
      } catch (err) {
        showToast("Network error rotating token.", "error");
      }
    }
  );
};

document.getElementById("btn-admin-create-user")?.addEventListener("click", async () => {
  const name = document.getElementById("input-admin-create-name")?.value.trim() || "";
  const email = document.getElementById("input-admin-create-email")?.value.trim().toLowerCase() || "";
  const role = document.getElementById("select-admin-create-role")?.value || "USER";
  if (!email || !email.includes("@")) {
    showToast("Please enter a valid work email address.", "error");
    return;
  }
  try {
    const res = await apiFetch("/api/auth/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, email, role, send_invite: true })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || "Failed to create user.", "error");
      return;
    }
    document.getElementById("input-admin-create-name").value = "";
    document.getElementById("input-admin-create-email").value = "";
    showAdminSecretBanner(`Single-use invite link for ${email} (valid 24h):`, data.invite_link, "Copy Link");
    showToast(data.message || "User created!", "success");
    loadTeamUsers();
  } catch (err) {
    showToast("Network error creating user.", "error");
  }
});

window.deleteOperatorUser = async function(userId, email) {
  showModal(
    "Delete Operator Account",
    `Are you sure you want to delete operator account <strong>${email}</strong>?<br><br>Their access permissions will be immediately revoked.`,
    async () => {
      try {
        const res = await apiFetch(`/api/auth/users/${userId}`, { method: "DELETE" });
        if (res.ok) {
          showToast(`Deleted operator ${email}.`, "success");
          loadTeamUsers();
        } else {
          const data = await res.json();
          showToast(data.detail || "Failed to delete operator.", "error");
        }
      } catch (err) {
        showToast("Network error deleting operator.", "error");
      }
    }
  );
};

document.getElementById("btn-refresh-team")?.addEventListener("click", loadTeamUsers);

// ------------------------------------------------------------------------------
// ------------------------------------------------------------------------------
// SMTP Email Service Configuration (Admin View)
// ------------------------------------------------------------------------------
async function loadSmtpSettings() {
  const hostInput = document.getElementById("input-smtp-host");
  const portInput = document.getElementById("input-smtp-port");
  const userInput = document.getElementById("input-smtp-user");
  const passInput = document.getElementById("input-smtp-pass");
  const fromInput = document.getElementById("input-smtp-from");
  const tlsInput = document.getElementById("input-smtp-tls");
  const alertEl = document.getElementById("smtp-status-alert");

  if (!hostInput) return;

  try {
    const res = await apiFetch("/api/config/smtp");
    if (!res.ok) return;
    const data = await res.json();

    const hostVal = data.smtp_host || data.host;
    const portVal = data.smtp_port || data.port;
    const userVal = data.smtp_user || data.user;
    const fromVal = data.smtp_from || data.from_email;
    const tlsVal = data.smtp_tls !== undefined ? data.smtp_tls : data.tls;
    const isConf = data.configured !== undefined ? data.configured : data.is_configured;

    if (hostVal && hostInput) hostInput.value = hostVal;
    if (portVal && portInput) portInput.value = portVal;
    if (userVal && userInput) userInput.value = userVal;
    if (fromVal && fromInput) fromInput.value = fromVal;
    if (tlsInput && tlsVal !== undefined) tlsInput.checked = !!tlsVal;

    if (isConf) {
      if (passInput && !passInput.value) passInput.placeholder = "•••••••••••• (Configured & Saved)";
      if (alertEl) {
        alertEl.classList.remove("hidden");
        alertEl.style.background = "#f0fdf4";
        alertEl.style.border = "1px solid #bbf7d0";
        alertEl.style.color = "#166534";
        alertEl.innerHTML = `<strong>✅ SMTP Active:</strong> Configured for <code>${hostVal}:${portVal}</code> (From: <code>${fromVal || userVal}</code>). Magic sign-in links will be dispatched directly to user inboxes.`;
      }
    } else {
      if (alertEl) {
        alertEl.classList.remove("hidden");
        alertEl.style.background = "#fffbeb";
        alertEl.style.border = "1px solid #fef08a";
        alertEl.style.color = "#854d0e";
        alertEl.innerHTML = `<strong>ℹ️ SMTP Inactive:</strong> Direct secure magic links are provided on screen when users forget their token. Fill in SMTP details above to deliver magic links directly by email.`;
      }
    }
  } catch (err) {
    console.error("Error loading SMTP settings:", err);
  }
}

document.getElementById("btn-save-smtp")?.addEventListener("click", async () => {
  const host = document.getElementById("input-smtp-host")?.value.trim() || "";
  const port = parseInt(document.getElementById("input-smtp-port")?.value.trim() || "587", 10);
  const user = document.getElementById("input-smtp-user")?.value.trim() || "";
  const pass = document.getElementById("input-smtp-pass")?.value || "";
  const from = document.getElementById("input-smtp-from")?.value.trim() || "";
  const tls = document.getElementById("input-smtp-tls")?.checked || false;

  if (!host) {
    showToast("Please enter an SMTP Host (e.g. smtp.example.com).", "error");
    return;
  }
  if (!user) {
    showToast("Please enter an SMTP Username/Email.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/config/smtp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        host: host,
        smtp_host: host,
        port: port,
        smtp_port: port,
        user: user,
        smtp_user: user,
        password: pass,
        smtp_pass: pass,
        from_email: from,
        smtp_from: from,
        tls: tls,
        smtp_tls: tls
      })
    });
    const data = await res.json();
    if (res.ok && (data.success || data.status === "SUCCESS")) {
      showToast("SMTP settings saved and activated!", "success");
      await loadSmtpSettings();
    } else {
      const errMsg = formatErrorMessage(data.detail || data.message || "Failed to save SMTP settings.");
      showToast(errMsg, "error");
    }
  } catch (err) {
    showToast(`Network error saving SMTP settings: ${formatErrorMessage(err)}`, "error");
  }
});

document.getElementById("btn-test-smtp")?.addEventListener("click", async () => {
  const recipient = prompt("Enter an email address to receive a test email:", currentUser?.email || "admin@example.com");
  if (!recipient || !recipient.trim()) return;

  const btn = document.getElementById("btn-test-smtp");
  const origText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Testing...";
  }

  const alertEl = document.getElementById("smtp-status-alert");

  // Read current live values directly from the input fields in the UI
  const host = document.getElementById("input-smtp-host")?.value.trim() || "";
  const port = parseInt(document.getElementById("input-smtp-port")?.value.trim() || "587", 10);
  const user = document.getElementById("input-smtp-user")?.value.trim() || "";
  const pass = document.getElementById("input-smtp-pass")?.value || "";
  const from = document.getElementById("input-smtp-from")?.value.trim() || "";
  const tls = document.getElementById("input-smtp-tls") ? document.getElementById("input-smtp-tls").checked : true;

  try {
    const res = await apiFetch("/api/config/smtp/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: recipient.trim(),
        test_email: recipient.trim(),
        host: host,
        smtp_host: host,
        port: port,
        smtp_port: port,
        user: user,
        smtp_user: user,
        password: pass,
        smtp_pass: pass,
        from_email: from,
        smtp_from: from,
        tls: tls,
        smtp_tls: tls
      })
    });
    const data = await res.json();

    if (res.ok && (data.success || data.status === "SUCCESS")) {
      showToast(`Test email successfully delivered to ${recipient}!`, "success");
      if (alertEl) {
        alertEl.classList.remove("hidden");
        alertEl.style.background = "#f0fdf4";
        alertEl.style.border = "1px solid #bbf7d0";
        alertEl.style.color = "#166534";
        alertEl.innerHTML = `<strong>✅ Test Email Succeeded!</strong> Sent test email to <code>${recipient}</code> at ${new Date().toLocaleTimeString()}.`;
      }
    } else {
      const errMsg = formatErrorMessage(data.detail || data.message || "SMTP connection/delivery failed.");
      showToast(errMsg, "error");
      if (alertEl) {
        alertEl.classList.remove("hidden");
        alertEl.style.background = "#fef2f2";
        alertEl.style.border = "1px solid #fecaca";
        alertEl.style.color = "#991b1b";
        alertEl.innerHTML = `<strong>❌ SMTP Test Failed:</strong> ${errMsg}`;
      }
    }
  } catch (err) {
    const errMsg = formatErrorMessage(err);
    showToast(`Network error testing SMTP connection: ${errMsg}`, "error");
    if (alertEl) {
      alertEl.classList.remove("hidden");
      alertEl.style.background = "#fef2f2";
      alertEl.style.border = "1px solid #fecaca";
      alertEl.style.color = "#991b1b";
      alertEl.innerHTML = `<strong>❌ Network Error:</strong> ${errMsg}`;
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origText;
    }
  }
});

document.getElementById("btn-test-milestone")?.addEventListener("click", async () => {
  const recipient = prompt("Enter email address to receive milestone test notification:", currentUser?.email || "user@example.com");
  if (!recipient || !recipient.trim()) return;

  const milestoneStr = prompt("Enter milestone percentage to simulate (e.g. 50 for 50% update, or 100 for 100% final report):", "50");
  if (!milestoneStr) return;
  const milestone = parseInt(milestoneStr, 10) || 50;

  const btn = document.getElementById("btn-test-milestone");
  const origText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Dispatching...";
  }

  try {
    const res = await apiFetch("/api/notifications/test-milestone", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: recipient.trim(),
        milestone: milestone
      })
    });
    const data = await res.json();
    if (res.ok && data.sent) {
      showToast(`🎉 Milestone notification (${milestone}%) successfully sent to ${recipient}!`, "success");
    } else {
      const errMsg = formatErrorMessage(data.reason || data.detail || "Failed to dispatch milestone notification.");
      showToast(`Milestone email notice: ${errMsg}`, "warning", 8000);
    }
  } catch (err) {
    showToast(`Network error testing milestone: ${formatErrorMessage(err)}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origText;
    }
  }
});

// ------------------------------------------------------------------------------
// Status & Progress Polling
// ------------------------------------------------------------------------------
function formatBytes(bytes, decimals = 1) {
  if (!bytes || bytes <= 0) return "0 B";
  const k = 1024;
  const dm = decimals < 0 ? 0 : decimals;
  const sizes = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  const val = parseFloat((bytes / Math.pow(k, i)).toFixed(dm));
  return `${val} ${sizes[i] || "B"}`;
}

async function fetchStatus() {
  try {
    const res = await apiFetch("/api/status");
    if (!res.ok) return;
    const data = await res.json();
    currentUsersData = data.users || [];

    // Update Stats counters for Admin top cards
    const statUsers = document.getElementById("stat-total-users");
    const statEmails = document.getElementById("stat-total-emails");
    const statDrive = document.getElementById("stat-total-drive");
    const statContactsCal = document.getElementById("stat-total-contacts-cal");

    if (statUsers) statUsers.innerText = currentUsersData.length;
    if (statEmails && data.stats?.emails) {
      statEmails.innerText = data.stats.emails.SUCCESS || 0;
    }
    if (statDrive && data.stats?.drive) {
      statDrive.innerText = data.stats.drive.SUCCESS?.count || 0;
    }
    if (statContactsCal) {
      const contacts = data.stats?.contacts?.SUCCESS || 0;
      const cal = data.stats?.calendar?.SUCCESS || 0;
      statContactsCal.innerText = contacts + cal;
    }

    // Populate Detailed KPI metrics (Source total, Migrated so far, Left to be transferred)
    const totals = data.stats?.totals || {};
    const hasSourceData = (totals.source_bytes || 0) > 0 || (totals.source_files || 0) > 0 || (totals.source_emails || 0) > 0;

    const totalDataMigratedStr = hasSourceData && totals.source_bytes > totals.migrated_bytes
      ? `${formatBytes(totals.migrated_bytes || 0)} / ${formatBytes(totals.source_bytes)}`
      : formatBytes(totals.migrated_bytes || 0);
    const totalDataRemainingStr = totals.remaining_bytes > 0
      ? (totals.migrated_bytes === 0 && (totals.migrated_emails || 0) > 0
          ? `⏳ ${formatBytes(totals.remaining_bytes)} Drive data pending`
          : `⏳ ${formatBytes(totals.remaining_bytes)} left to transfer`)
      : (currentUsersData.length === 0 ? "0 B left to transfer" : (hasSourceData ? "✅ All data transferred" : "Click 'Scan Source Sizes' to calculate"));

    const totalEmailsMigratedStr = hasSourceData && totals.source_emails > 0
      ? `${(totals.migrated_emails || 0).toLocaleString()} / ${(totals.source_emails || 0).toLocaleString()}`
      : (totals.migrated_emails || 0).toLocaleString();
    const totalEmailsRemainingStr = totals.remaining_emails > 0
      ? `⏳ ${totals.remaining_emails.toLocaleString()} emails left`
      : (currentUsersData.length === 0 ? "0 emails left" : (hasSourceData ? "✅ All emails transferred" : "Click 'Scan Source Sizes' to calculate"));

    const totalFilesMigratedStr = hasSourceData && totals.source_files > 0
      ? `${(totals.migrated_files || 0).toLocaleString()} / ${(totals.source_files || 0).toLocaleString()}`
      : (totals.migrated_files || 0).toLocaleString();
    const totalFilesRemainingStr = totals.remaining_files > 0
      ? `⏳ ${totals.remaining_files.toLocaleString()} files left to transfer`
      : (currentUsersData.length === 0 ? "0 files left to transfer" : (hasSourceData ? "✅ All files transferred" : "Click 'Scan Source Sizes' to calculate"));

    const totalContactsMigratedStr = hasSourceData && totals.source_contacts > 0
      ? `${(totals.migrated_contacts || 0).toLocaleString()} / ${(totals.source_contacts || 0).toLocaleString()}`
      : (totals.migrated_contacts || 0).toLocaleString();
    const totalContactsRemainingStr = totals.remaining_contacts > 0
      ? `⏳ ${totals.remaining_contacts.toLocaleString()} contacts left`
      : (currentUsersData.length === 0 ? "0 contacts left" : (hasSourceData ? "✅ All contacts transferred" : "Click 'Scan Source Sizes' to calculate"));

    const totalCalendarMigratedStr = hasSourceData && totals.source_calendar_events > 0
      ? `${(totals.migrated_calendar_events || 0).toLocaleString()} / ${(totals.source_calendar_events || 0).toLocaleString()}`
      : (totals.migrated_calendar_events || 0).toLocaleString();
    const totalCalendarRemainingStr = totals.remaining_calendar > 0
      ? `⏳ ${totals.remaining_calendar.toLocaleString()} events left`
      : (currentUsersData.length === 0 ? "0 events left" : (hasSourceData ? "✅ All events transferred" : "Click 'Scan Source Sizes' to calculate"));

    const totalItemsMigratedStr = hasSourceData && totals.source_total_items > 0
      ? `${(totals.total_items_migrated || 0).toLocaleString()} / ${(totals.source_total_items || 0).toLocaleString()}`
      : (totals.total_items_migrated || 0).toLocaleString();
    const accountsRemainingStr = currentUsersData.length === 0
      ? "0 accounts left"
      : (totals.remaining_items > 0
        ? `⏳ ${totals.remaining_items.toLocaleString()} items left (${totals.remaining_accounts || 0} accounts)`
        : `${totals.remaining_accounts || 0} accounts left`);

    const setEl = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.innerText = val;
    };

    // Ensure Operator Emails summary card is present in DOM even if older index.html was cached in browser
    if (!document.getElementById("operator-total-emails-migrated")) {
      const opDataEl = document.getElementById("operator-total-data-migrated");
      const opDataCard = opDataEl ? opDataEl.parentElement : null;
      if (opDataCard && opDataCard.parentElement) {
        const cardDiv = document.createElement("div");
        cardDiv.style.cssText = "background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 14px;";
        cardDiv.innerHTML = `
          <div style="font-size: 11px; font-weight: 700; color: #64748b; text-transform: uppercase; letter-spacing: 0.5px;">✉️ Emails</div>
          <div style="font-size: 20px; font-weight: 800; color: #ea4335; margin-top: 3px;" id="operator-total-emails-migrated">0</div>
          <div style="font-size: 11px; color: #64748b; margin-top: 2px;" id="operator-total-emails-remaining">-- remaining</div>
        `;
        opDataCard.parentElement.insertBefore(cardDiv, opDataCard.nextSibling);
      }
    }

    // Ensure Admin Emails summary card is present in DOM even if older index.html was cached in browser
    if (!document.getElementById("admin-total-emails-migrated")) {
      const admDataEl = document.getElementById("admin-total-data-migrated");
      const admDataCard = admDataEl ? admDataEl.parentElement : null;
      if (admDataCard && admDataCard.parentElement) {
        const cardDiv = document.createElement("div");
        cardDiv.style.cssText = "background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 14px;";
        cardDiv.innerHTML = `
          <div style="font-size: 11px; font-weight: 700; color: #64748b; text-transform: uppercase; letter-spacing: 0.5px;">✉️ Emails</div>
          <div style="font-size: 20px; font-weight: 800; color: #ea4335; margin-top: 3px;" id="admin-total-emails-migrated">0</div>
          <div style="font-size: 11px; color: #64748b; margin-top: 2px;" id="admin-total-emails-remaining">-- remaining</div>
        `;
        admDataCard.parentElement.insertBefore(cardDiv, admDataCard.nextSibling);
      }
    }

    // Update Operator summary cards
    setEl("operator-total-data-migrated", totalDataMigratedStr);
    setEl("operator-total-data-remaining", totalDataRemainingStr);
    setEl("operator-total-emails-migrated", totalEmailsMigratedStr);
    setEl("operator-total-emails-remaining", totalEmailsRemainingStr);
    setEl("operator-total-files-migrated", totalFilesMigratedStr);
    setEl("operator-total-files-remaining", totalFilesRemainingStr);
    setEl("operator-total-contacts-migrated", totalContactsMigratedStr);
    setEl("operator-total-contacts-remaining", totalContactsRemainingStr);
    setEl("operator-total-calendar-migrated", totalCalendarMigratedStr);
    setEl("operator-total-calendar-remaining", totalCalendarRemainingStr);
    setEl("operator-total-items-migrated", totalItemsMigratedStr);
    setEl("operator-total-accounts-remaining", accountsRemainingStr);

    // Update Admin summary cards
    setEl("admin-total-data-migrated", totalDataMigratedStr);
    setEl("admin-total-data-remaining", totalDataRemainingStr);
    setEl("admin-total-emails-migrated", totalEmailsMigratedStr);
    setEl("admin-total-emails-remaining", totalEmailsRemainingStr);
    setEl("admin-total-files-migrated", totalFilesMigratedStr);
    setEl("admin-total-files-remaining", totalFilesRemainingStr);
    setEl("admin-total-contacts-migrated", totalContactsMigratedStr);
    setEl("admin-total-contacts-remaining", totalContactsRemainingStr);
    setEl("admin-total-calendar-migrated", totalCalendarMigratedStr);
    setEl("admin-total-calendar-remaining", totalCalendarRemainingStr);
    setEl("admin-total-items-migrated", totalItemsMigratedStr);
    setEl("admin-total-accounts-remaining", accountsRemainingStr);

    // Update Overall Migration Progress Bar for Admin & Operator
    const totalUsers = currentUsersData.length;
    const completedUsers = currentUsersData.filter(u => u.overall_status === "SUCCESS" || u.overall_status === "COMPLETED").length;
    const runningUsers = currentUsersData.filter(u => u.overall_status === "RUNNING" || u.overall_status === "IN_PROGRESS").length;
    const failedUsers = currentUsersData.filter(u => u.overall_status === "FAILED").length;
    const pendingUsers = Math.max(0, totalUsers - (completedUsers + runningUsers + failedUsers));
    
    // Live migration progress percentage based on items transferred vs total discovered
    const totalItems = totals.source_total_items || 0;
    const migratedItems = totals.total_items_migrated || 0;
    let livePercentNum = 0;
    let livePercentStr = "0%";
    if (totalItems > 0) {
      const p = Math.min(100, (migratedItems / totalItems) * 100);
      livePercentNum = Math.round(p);
      livePercentStr = p >= 1 ? `${p.toFixed(1)}%` : (p > 0 ? `${p.toFixed(2)}%` : "0%");
      if (completedUsers === totalUsers && totalUsers > 0) {
        livePercentNum = 100;
        livePercentStr = "100%";
      }
    } else if (totalUsers > 0) {
      livePercentNum = Math.round((completedUsers / totalUsers) * 100);
      livePercentStr = `${livePercentNum}%`;
    }

    const updateProgressBar = (barId, pctId, textId) => {
      const bar = document.getElementById(barId);
      const pct = document.getElementById(pctId);
      const txt = document.getElementById(textId);
      if (bar) {
        const visualWidth = Math.max(livePercentNum, migratedItems > 0 ? 1 : 0);
        bar.style.width = `${visualWidth}%`;
        bar.innerText = livePercentNum >= 15 ? livePercentStr : "";
      }
      if (pct) pct.innerText = livePercentStr;
      if (txt) {
        if (totalUsers === 0) {
          txt.innerText = "No migration accounts queued for your account.";
        } else {
          txt.innerText = `${completedUsers} of ${totalUsers} accounts completed (${runningUsers} running, ${failedUsers} failed, ${pendingUsers} pending) • ${migratedItems.toLocaleString()} / ${totalItems.toLocaleString()} items copied`;
        }
      }
    };

    const isEnginePaused = data.engine_status === "PAUSED";
    currentActiveUsers = (data.active_users || []).map(x => (x || "").toLowerCase());
    const isEngineRunning = !isEnginePaused && (data.is_running || currentActiveUsers.length > 0);
    const activeCount = isEnginePaused ? 0 : currentActiveUsers.length;

    // Dual percentage (Items % and Data Volume %)
    const totalBytesSource = totals.source_bytes || 0;
    const totalBytesMigrated = totals.migrated_bytes || 0;
    let dataPctText = "";
    if (totalBytesSource > 0) {
      const dataPercent = Math.round((totalBytesMigrated / totalBytesSource) * 100);
      if (totalBytesMigrated === 0 && migratedItems > 0) {
        dataPctText = `${livePercentStr} items copied • Drive data pending`;
      } else {
        dataPctText = `${dataPercent}% data volume copied (${livePercentStr} items)`;
      }
    } else {
      dataPctText = `${livePercentStr} items copied`;
    }

    const opDataPctEl = document.getElementById("operator-overall-data-percent");
    const adminDataPctEl = document.getElementById("admin-overall-data-percent");
    if (opDataPctEl) opDataPctEl.innerText = dataPctText;
    if (adminDataPctEl) adminDataPctEl.innerText = dataPctText;

    // Update Engine Status Badges and Idle Warning Banners
    const updateEngineStatus = (badgeId, bannerId, threadsCountId) => {
      const badge = document.getElementById(badgeId);
      const banner = document.getElementById(bannerId);
      const threads = document.getElementById(threadsCountId);

      if (badge) {
        if (isEnginePaused) {
          badge.className = "badge";
          badge.style.cssText = "background: #fef3c7; color: #b45309; border: 1px solid #fde68a; font-weight: 600;";
          badge.innerHTML = `⏸️ Engine: Paused`;
        } else if (isEngineRunning) {
          badge.className = "badge badge-success";
          badge.innerHTML = `<span class="sync-dot live-pulse" style="width: 5px; height: 5px; border-radius: 50%; background: #fff; display: inline-block;"></span> Engine: Active (${activeCount} workers)`;
        } else {
          badge.className = "badge";
          badge.style.cssText = "background: #f1f5f9; color: #64748b; border: 1px solid #cbd5e1;";
          badge.innerText = "Engine: Idle";
        }
      }

      if (threads) {
        threads.innerText = `${activeCount} active threads`;
      }

      if (banner) {
        const hasUnfinished = currentUsersData.some(u => u.overall_status !== "SUCCESS" && u.overall_status !== "COMPLETED");
        if (!isEngineRunning && hasUnfinished && currentUsersData.length > 0) {
          banner.classList.remove("hidden");
        } else {
          banner.classList.add("hidden");
        }
      }
    };

    updateEngineStatus("operator-engine-status-badge", "operator-engine-idle-banner", "operator-active-threads-count");
    updateEngineStatus("admin-engine-status-badge", "admin-engine-idle-banner", "admin-active-threads-count");

    // Render Live Activity Terminal Output
    const renderLogsToTerminal = (terminalId) => {
      const term = document.getElementById(terminalId);
      if (!term) return;
      if (data.recent_logs && data.recent_logs.length > 0) {
        term.innerHTML = data.recent_logs.map(l => {
          let col = "#94a3b8";
          if (l.level === "ERROR") col = "#f87171";
          else if (l.level === "WARNING") col = "#fbbf24";
          else if (l.level === "INFO") col = "#38bdf8";
          return `<div><span style="color: #64748b;">[${escapeHtml(l.timestamp)}]</span> <span style="color: ${col}; font-weight: 600;">[${escapeHtml(l.level)}]</span> ${escapeHtml(l.message)}</div>`;
        }).join("");
        term.scrollTop = term.scrollHeight;
      }
    };

    renderLogsToTerminal("operator-live-terminal");
    renderLogsToTerminal("admin-live-terminal");

    updateProgressBar("admin-overall-progress-bar", "admin-overall-progress-percent", "admin-overall-progress-text");
    updateProgressBar("operator-overall-progress-bar", "operator-overall-progress-percent", "operator-overall-progress-text");

    populateDomainDropdown();
    updateViewCounters();
    if (currentQueueViewMode.admin === "domains") renderDomainDirectoryTable("admin");
    if (currentQueueViewMode.operator === "domains") renderDomainDirectoryTable("operator");

    renderTableForElement("admin-user-table-body", "admin-user-search-input");
    renderTableForElement("operator-user-table-body", "operator-user-search-input");

    // Update live sync timestamps across UI
    const nowTimeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    document.querySelectorAll(".sync-last-time").forEach(el => {
      el.innerText = nowTimeStr;
    });
  } catch (err) {
    console.error("Error fetching status:", err);
  }
}

function formatErrorHint(err) {
  if (!err) return "";
  if (err.includes("Requested client not authorized") || err.includes("unauthorized_client") || err.includes("access_denied")) {
    return "DWD Scope unauthorized in Google Admin";
  }
  return err.length > 25 ? err.substring(0, 25) + "..." : err;
}

window.showFailureDetails = function(sourceUser) {
  const user = currentUsersData.find(u => u.source_user === sourceUser);
  if (!user || !user.last_error) return;
  const rawErr = user.last_error;
  let explanation = "";
  if (rawErr.includes("Requested client not authorized") || rawErr.includes("unauthorized_client") || rawErr.includes("access_denied")) {
    explanation = `
      <div style="background: #fef2f2; border: 1px solid #fecaca; border-radius: 6px; padding: 12px; margin-bottom: 12px; color: #991b1b; font-size: 13px; line-height: 1.5;">
        <strong>⚠️ Root Cause:</strong> Google Workspace rejected authorization for Domain-Wide Delegation (DWD).
        <p style="margin: 6px 0 0 0; font-size: 12px;">This occurs when the Service Account Client ID is not granted the exact required OAuth scopes in <strong>admin.google.com &rarr; Security &rarr; API controls &rarr; Domain-wide delegation</strong>.</p>
      </div>
    `;
  }
  showModal(
    `Failure Details: ${sourceUser}`,
    `${explanation}<label style="font-size: 11px; font-weight: 600; text-transform: uppercase; color: var(--text-muted); display: block; margin-bottom: 4px;">Raw API Error Log:</label><pre style="background: #0f172a; color: #f8fafc; padding: 12px; border-radius: 6px; font-size: 11px; max-height: 250px; overflow: auto; white-space: pre-wrap; font-family: monospace;">${rawErr}</pre>`,
    () => {}
  );
};

let currentStatusFilter = "ALL";
let currentDomainFilter = "ALL";
let currentQueueViewMode = { admin: "accounts", operator: "accounts" };
let domainDirectoryFilters = { admin: "ALL", operator: "ALL" };

window.updateViewCounters = function() {
  const totalAccounts = (currentUsersData || []).length;
  const domainsSet = new Set();
  (currentUsersData || []).forEach(u => {
    const src = (u.source_user || "").trim();
    if (src.includes("@")) {
      const dom = src.split("@").pop().trim().toLowerCase();
      if (dom) domainsSet.add(dom);
    }
  });
  const totalDomains = domainsSet.size;

  document.querySelectorAll(".admin-accounts-total-pill, .operator-accounts-total-pill").forEach(el => {
    el.innerText = totalAccounts;
  });
  document.querySelectorAll(".admin-domains-total-pill, .operator-domains-total-pill").forEach(el => {
    el.innerText = totalDomains;
  });
};

window.switchQueueView = function(role, mode) {
  currentQueueViewMode[role] = mode;
  const accountsTab = document.getElementById(`${role}-view-tab-accounts`);
  const domainsTab = document.getElementById(`${role}-view-tab-domains`);
  const accountsContainer = document.getElementById(`${role}-accounts-view-container`);
  const domainsContainer = document.getElementById(`${role}-domains-view-container`);
  const activeIndicator = document.getElementById(`${role}-active-domain-filter-indicator`);

  if (mode === "domains") {
    if (accountsTab) accountsTab.classList.remove("active");
    if (domainsTab) domainsTab.classList.add("active");
    if (accountsContainer) accountsContainer.classList.add("hidden");
    if (domainsContainer) domainsContainer.classList.remove("hidden");
    if (activeIndicator) activeIndicator.style.display = "none";
    renderDomainDirectoryTable(role);
  } else {
    if (domainsTab) domainsTab.classList.remove("active");
    if (accountsTab) accountsTab.classList.add("active");
    if (domainsContainer) domainsContainer.classList.add("hidden");
    if (accountsContainer) accountsContainer.classList.remove("hidden");
    if (activeIndicator) {
      const nameEl = document.getElementById(`${role}-active-domain-name`);
      if (nameEl && currentDomainFilter) nameEl.innerText = currentDomainFilter;
      activeIndicator.style.display = (currentDomainFilter && currentDomainFilter !== "ALL") ? "inline-flex" : "none";
    }
    renderTableForElement(`${role}-user-table-body`, `${role}-user-search-input`);
  }
};

window.setDomainDirectoryFilter = function(role, filterVal) {
  domainDirectoryFilters[role] = filterVal;
  const container = document.getElementById(`${role}-domains-view-container`);
  if (container) {
    container.querySelectorAll("button[data-domain-filter]").forEach(chip => {
      if (chip.getAttribute("data-domain-filter") === filterVal) {
        chip.classList.add("active");
      } else {
        chip.classList.remove("active");
      }
    });
  }
  renderDomainDirectoryTable(role);
};

window.drillIntoDomain = function(role, domainName, optStatusFilter) {
  // Clear any existing search box text so accounts aren't filtered out by keyword
  const admSearch = document.getElementById("admin-user-search-input");
  const opSearch = document.getElementById("operator-user-search-input");
  if (admSearch) admSearch.value = "";
  if (opSearch) opSearch.value = "";

  // 1. Explicitly set status filter (defaults to "ALL" so all emails under that domain are visible)
  const targetStatus = optStatusFilter || "ALL";
  setStatusFilter(targetStatus);

  // 2. Set domain filter
  onDomainFilterChange(domainName, true);

  // 3. Switch to Accounts Queue view
  switchQueueView(role, "accounts");
};

window.setStatusFilter = function(filterVal) {
  currentStatusFilter = filterVal;
  document.querySelectorAll(".filter-chip").forEach(chip => {
    if (chip.getAttribute("data-filter") === filterVal) {
      chip.classList.add("active");
    } else {
      chip.classList.remove("active");
    }
  });
  renderTableForElement("admin-user-table-body", "admin-user-search-input");
  renderTableForElement("operator-user-table-body", "operator-user-search-input");
};

window.onDomainFilterChange = function(selectedDomain, preserveStatusFilter) {
  currentDomainFilter = selectedDomain || "ALL";

  // If user changed domain filter from dropdown and did not specify status filter, reset to "ALL" so all emails are visible
  if (!preserveStatusFilter && currentDomainFilter !== "ALL") {
    currentStatusFilter = "ALL";
    document.querySelectorAll(".filter-chip").forEach(chip => {
      if (chip.getAttribute("data-filter") === "ALL") {
        chip.classList.add("active");
      } else {
        chip.classList.remove("active");
      }
    });
  }

  const admSel = document.getElementById("admin-domain-select");
  const opSel = document.getElementById("operator-domain-select");
  if (admSel && admSel.value !== currentDomainFilter) admSel.value = currentDomainFilter;
  if (opSel && opSel.value !== currentDomainFilter) opSel.value = currentDomainFilter;

  // Contextualize Delete Completed button text
  const label = currentDomainFilter === "ALL" ? "🗑️ Delete Completed" : `🗑️ Delete Completed (${currentDomainFilter})`;
  const btnAdm = document.getElementById("btn-admin-delete-completed-domain");
  const btnOp = document.getElementById("btn-operator-delete-completed-domain");
  if (btnAdm) btnAdm.innerHTML = label;
  if (btnOp) btnOp.innerHTML = label;

  // Update active indicator bar above the table (only visible when in accounts view)
  const updateIndicator = (indId, nameId, rolePrefix) => {
    const ind = document.getElementById(indId);
    const nameEl = document.getElementById(nameId);
    if (!ind || !nameEl) return;
    if (currentDomainFilter && currentDomainFilter !== "ALL" && currentQueueViewMode[rolePrefix] !== "domains") {
      ind.style.display = "inline-flex";
      nameEl.innerText = currentDomainFilter;
    } else {
      ind.style.display = "none";
    }
  };
  updateIndicator("admin-active-domain-filter-indicator", "admin-active-domain-name", "admin");
  updateIndicator("operator-active-domain-filter-indicator", "operator-active-domain-name", "operator");

  renderTableForElement("admin-user-table-body", "admin-user-search-input");
  renderTableForElement("operator-user-table-body", "operator-user-search-input");
};

window.populateDomainDropdown = function() {
  const domainsSet = new Set();
  (currentUsersData || []).forEach(u => {
    const src = (u.source_user || "").trim();
    if (src.includes("@")) {
      const dom = src.split("@").pop().trim().toLowerCase();
      if (dom) domainsSet.add(dom);
    }
  });
  const domains = Array.from(domainsSet).sort();

  const updateSelect = (selectId) => {
    const sel = document.getElementById(selectId);
    if (!sel) return;
    const prevVal = sel.value || currentDomainFilter || "ALL";
    let html = `<option value="ALL">All Domains (${currentUsersData.length})</option>`;
    domains.forEach(d => {
      const count = (currentUsersData || []).filter(u => {
        const s = (u.source_user || "").trim().toLowerCase();
        return s.endsWith("@" + d);
      }).length;
      html += `<option value="${escapeHtml(d)}">${escapeHtml(d)} (${count})</option>`;
    });
    sel.innerHTML = html;
    if (prevVal === "ALL" || domains.includes(prevVal.toLowerCase())) {
      sel.value = prevVal;
    } else {
      sel.value = "ALL";
      if (currentDomainFilter === prevVal) currentDomainFilter = "ALL";
    }
  };

  updateSelect("admin-domain-select");
  updateSelect("operator-domain-select");
};

window.renderDomainDirectoryTable = function(role) {
  const tbody = document.getElementById(`${role}-domains-table-body`);
  if (!tbody) return;

  const searchInput = document.getElementById(`${role}-domain-search-input`);
  const searchTerm = (searchInput ? searchInput.value : "").trim().toLowerCase();
  const filterMode = domainDirectoryFilters[role] || "ALL";

  // Build aggregated data per domain
  const domainMap = {};
  (currentUsersData || []).forEach(u => {
    const src = (u.source_user || "").trim();
    let dom = "other";
    if (src.includes("@")) {
      dom = src.split("@").pop().trim().toLowerCase();
    }
    if (!domainMap[dom]) {
      domainMap[dom] = {
        name: dom,
        total: 0,
        completed: 0,
        running: 0,
        failed: 0,
        pending: 0,
        emailsTransferred: 0,
        driveBytes: 0,
        contactsTransferred: 0,
        calendarTransferred: 0
      };
    }
    const stat = domainMap[dom];
    stat.total++;
    const s = u.overall_status || "PENDING";
    if (s === "SUCCESS" || s === "COMPLETED") {
      stat.completed++;
    } else if (s === "RUNNING" || s === "IN_PROGRESS") {
      stat.running++;
    } else if (s === "FAILED") {
      stat.failed++;
    } else {
      stat.pending++;
    }

    // Accumulate transferred metrics
    if (u.services) {
      if (u.services.mail && u.services.mail.transferred) stat.emailsTransferred += u.services.mail.transferred;
      if (u.services.drive && u.services.drive.bytes_transferred) stat.driveBytes += u.services.drive.bytes_transferred;
      if (u.services.contacts && u.services.contacts.transferred) stat.contactsTransferred += u.services.contacts.transferred;
      if (u.services.calendar && u.services.calendar.transferred) stat.calendarTransferred += u.services.calendar.transferred;
    }
  });

  let domainList = Object.values(domainMap);

  // Search filtering
  if (searchTerm) {
    domainList = domainList.filter(d => d.name.toLowerCase().includes(searchTerm));
  }

  // Status chip filtering
  if (filterMode === "ACTIVE") {
    domainList = domainList.filter(d => d.running > 0);
  } else if (filterMode === "COMPLETED") {
    domainList = domainList.filter(d => d.total > 0 && d.completed === d.total);
  } else if (filterMode === "PENDING") {
    domainList = domainList.filter(d => d.total > 0 && d.completed < d.total && d.running === 0 && d.failed === 0);
  } else if (filterMode === "ERRORS") {
    domainList = domainList.filter(d => d.failed > 0);
  }

  // Sort: active first, then errors, then alphabetical
  domainList.sort((a, b) => {
    if (a.running !== b.running) return b.running - a.running;
    if (a.failed !== b.failed) return b.failed - a.failed;
    return a.name.localeCompare(b.name);
  });

  if (domainList.length === 0) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align: center; color: var(--text-dim); padding: 36px 12px; font-size: 13px;">No source domains found matching search or active filter.</td></tr>`;
    return;
  }

  const formatMb = (bytes) => {
    if (!bytes || bytes <= 0) return "0 MB";
    const mb = bytes / (1024 * 1024);
    if (mb >= 1024) return (mb / 1024).toFixed(1) + " GB";
    return mb.toFixed(1) + " MB";
  };

  let rowsHtml = "";
  domainList.forEach(d => {
    const pct = d.total > 0 ? Math.round((d.completed / d.total) * 100) : 0;
    
    // Status Badge (clicking it views accounts for this domain)
    let statusBadge = "";
    if (d.failed > 0) {
      statusBadge = `<span class="badge" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="background: #fef2f2; color: #dc2626; border: 1px solid #fecaca; font-weight: 600; cursor: pointer;" title="Click to view all emails for ${escapeHtml(d.name)}">⚠️ ${d.failed} Failed</span>`;
    } else if (d.running > 0) {
      statusBadge = `<span class="badge" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="background: #eff6ff; color: #2563eb; border: 1px solid #bfdbfe; font-weight: 600; cursor: pointer;" title="Click to view all emails for ${escapeHtml(d.name)}"><span class="sync-dot live-pulse" style="width: 6px; height: 6px; background: #2563eb; display: inline-block; border-radius: 50%; margin-right: 4px;"></span>Transferring</span>`;
    } else if (d.total > 0 && d.completed === d.total) {
      statusBadge = `<span class="badge" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="background: #ecfdf5; color: #059669; border: 1px solid #a7f3d0; font-weight: 600; cursor: pointer;" title="Click to view all emails for ${escapeHtml(d.name)}">✅ Completed</span>`;
    } else {
      statusBadge = `<span class="badge" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="background: #f8fafc; color: #64748b; border: 1px solid #cbd5e1; font-weight: 600; cursor: pointer;" title="Click to view all emails for ${escapeHtml(d.name)}">Pending</span>`;
    }

    rowsHtml += `
      <tr>
        <td style="font-weight: 700; color: #0f172a;">
          <a href="javascript:void(0)" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="color: #2563eb; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; font-size: 13px;" title="View all accounts and emails under ${escapeHtml(d.name)}">
            <span style="font-size: 14px;">🌐</span>
            <span style="text-decoration: underline; font-weight: 700;">${escapeHtml(d.name)}</span>
          </a>
        </td>
        <td>
          <span class="badge" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="background: #f1f5f9; color: #334155; font-weight: 600; font-size: 11.5px; padding: 2px 8px; border-radius: 999px; cursor: pointer;" title="View all ${d.total} accounts under ${escapeHtml(d.name)}">
            ${d.total} accounts
          </span>
        </td>
        <td style="min-width: 170px; cursor: pointer;" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" title="View accounts under ${escapeHtml(d.name)}">
          <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 3px; font-weight: 600;">
            <span style="color: #059669;">${d.completed} of ${d.total} done</span>
            <span style="color: #2563eb;">${pct}%</span>
          </div>
          <div style="background: #e2e8f0; border-radius: 999px; height: 6px; overflow: hidden; width: 100%;">
            <div style="background: ${d.failed > 0 && d.completed === 0 ? '#ef4444' : '#10b981'}; height: 100%; width: ${pct}%; transition: width 0.3s ease;"></div>
          </div>
        </td>
        <td>
          <div style="font-size: 11px; color: #475569; display: flex; gap: 8px; flex-wrap: wrap;">
            ${d.completed > 0 ? `<span onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'COMPLETED')" style="color: #059669; font-weight: 600; cursor: pointer;" title="View completed emails (${d.completed})">${d.completed} done</span>` : ''}
            ${d.running > 0 ? `<span onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ACTIVE')" style="color: #d97706; font-weight: 600; cursor: pointer;" title="View transferring emails (${d.running})">${d.running} active</span>` : ''}
            ${d.failed > 0 ? `<span onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'FAILED')" style="color: #dc2626; font-weight: 600; cursor: pointer;" title="View failed emails (${d.failed})">${d.failed} error</span>` : ''}
            ${d.pending > 0 ? `<span onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'PENDING')" style="color: #64748b; cursor: pointer;" title="View queued emails (${d.pending})">${d.pending} queued</span>` : ''}
          </div>
          <div style="font-size: 10.5px; color: #94a3b8; margin-top: 2px;">
            ${d.emailsTransferred > 0 ? `${d.emailsTransferred.toLocaleString()} emails &bull; ` : ''}${formatMb(d.driveBytes)} drive
          </div>
        </td>
        <td>
          ${statusBadge}
        </td>
        <td style="text-align: right; white-space: nowrap;">
          <button class="btn btn-secondary btn-sm" onclick="drillIntoDomain('${role}', '${escapeHtml(d.name)}', 'ALL')" style="font-size: 11px; padding: 2px 7px;" title="View all accounts and emails in this domain">
            👥 Accounts
          </button>
          <button class="btn btn-secondary btn-sm" onclick="runDomainResume('${escapeHtml(d.name)}')" style="font-size: 11px; padding: 2px 7px;" title="Resume migration for ${escapeHtml(d.name)}">
            ▶️ Resume
          </button>
          <button class="btn btn-secondary btn-sm" onclick="openDeltaModal('${escapeHtml(d.name)}')" style="font-size: 11px; padding: 2px 7px; color: #1e40af; background: #eff6ff;" title="Delta catch-up for ${escapeHtml(d.name)}">
            ⚡ Delta
          </button>
          <button class="btn btn-outline-danger btn-sm" onclick="confirmDeleteCompletedDomain('${role}', '${escapeHtml(d.name)}')" style="font-size: 11px; padding: 2px 6px;" title="Delete domain and all its inactive/completed accounts">
            🗑️
          </button>
        </td>
      </tr>
    `;
  });

  tbody.innerHTML = rowsHtml;
};

window.runDomainResume = async function(domain) {
  if (!domain) return;
  const dUsers = (currentUsersData || []).filter(u => {
    if (domain === "ALL") return true;
    return (u.source_user || "").toLowerCase().endsWith("@" + domain.toLowerCase());
  });
  const pending = dUsers.filter(u => u.overall_status !== "SUCCESS" && u.overall_status !== "COMPLETED");
  const scopeMsg = domain === "ALL" ? "all domains" : `domain "${domain}"`;

  try {
    showToast(`Resuming migration for ${scopeMsg} (${pending.length} remaining)...`, "info");
    const res = await apiFetch("/api/migrate/resume", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain: domain })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(data.message || `Migration resumed for ${scopeMsg}!`, "success");
      await fetchStatus();
    } else {
      showToast(data.detail || "Failed to resume migration.", "error");
    }
  } catch (err) {
    showToast("Network error resuming migration.", "error");
  }
};

window.confirmDeleteCompletedDomain = async function(rolePrefix, optDomain) {
  const selectEl = document.getElementById(`${rolePrefix}-domain-select`);
  const domain = optDomain || (selectEl ? selectEl.value : currentDomainFilter) || "ALL";
  const isAllDomains = domain === "ALL";

  // When deleting a specific domain, include all its accounts.
  // When running 'clean all domains', target non-running accounts.
  const matchingAccounts = (currentUsersData || []).filter(u => {
    if (!isAllDomains) {
      const src = (u.source_user || "").toLowerCase();
      return src.endsWith("@" + domain.toLowerCase());
    }
    const status = (u.overall_status || "").toUpperCase();
    return status !== "IN_PROGRESS" && status !== "RUNNING";
  });

  if (matchingAccounts.length === 0) {
    showToast(`No accounts found to delete${!isAllDomains ? ` for domain "${domain}"` : ''}.`, "info");
    return;
  }

  const promptMsg = isAllDomains
    ? `Are you sure you want to delete ALL ${matchingAccounts.length} inactive/completed account(s) across all domains from the migration queue?`
    : `Are you sure you want to delete domain "${domain}" and all its ${matchingAccounts.length} account(s) from the migration queue? (Any running tasks for this domain will be cancelled)`;

  if (!confirm(promptMsg)) {
    return;
  }

  try {
    showToast(`Deleting accounts for ${isAllDomains ? "all domains" : domain}...`, "info");
    const res = await apiFetch("/api/users/delete-completed-domain", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain: domain, all_inactive: true, force: !isAllDomains })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`Successfully deleted ${data.count || matchingAccounts.length} account(s)${domain !== 'ALL' ? ` from domain "${domain}"` : ''}.`, "success");
      if (domain !== "ALL" && currentDomainFilter === domain) {
        currentDomainFilter = "ALL";
        if (selectEl) selectEl.value = "ALL";
      }
      await fetchStatus();
    } else {
      showToast(data.detail || "Failed to delete accounts.", "error");
    }
  } catch (err) {
    console.error("Error deleting domain accounts:", err);
    showToast("Network error deleting domain accounts.", "error");
  }
};

window.toggleTerminalCollapse = function(viewPrefix) {
  const card = document.getElementById(`${viewPrefix}-terminal-card`);
  const text = document.getElementById(`${viewPrefix}-terminal-toggle-text`);
  const icon = document.getElementById(`${viewPrefix}-terminal-toggle-icon`);
  if (!card) return;
  const isCollapsed = card.classList.toggle("terminal-collapsed");
  if (text) text.innerText = isCollapsed ? "Expand" : "Collapse";
  if (icon) icon.innerText = isCollapsed ? "▸" : "▾";
  try {
    localStorage.setItem(`terminal_collapsed_${viewPrefix}`, isCollapsed ? "1" : "0");
  } catch (e) {}
};

function restoreTerminalCollapsePreferences() {
  ["admin", "operator"].forEach(p => {
    try {
      if (localStorage.getItem(`terminal_collapsed_${p}`) === "1") {
        const card = document.getElementById(`${p}-terminal-card`);
        const text = document.getElementById(`${p}-terminal-toggle-text`);
        const icon = document.getElementById(`${p}-terminal-toggle-icon`);
        if (card) {
          card.classList.add("terminal-collapsed");
          if (text) text.innerText = "Expand";
          if (icon) icon.innerText = "▸";
        }
      }
    } catch (e) {}
  });
}

function renderTableForElement(tbodyId, searchInputId) {
  const tbody = document.getElementById(tbodyId);
  if (!tbody) return;

  const textFilter = (document.getElementById(searchInputId)?.value || "").toLowerCase().trim();
  const filtered = currentUsersData.filter(u => {
    const src = (u.source_user || "").toLowerCase();
    const dest = (u.target_user || "").toLowerCase();
    const matchesText = !textFilter || src.includes(textFilter) || dest.includes(textFilter);
    if (!matchesText) return false;

    // Filter by selected domain if active
    if (currentDomainFilter && currentDomainFilter !== "ALL") {
      const rawSrc = (u.source_user || "").trim().toLowerCase();
      const targetDom = currentDomainFilter.trim().toLowerCase();
      const uDom = rawSrc.includes("@") ? rawSrc.split("@").pop().trim() : "";
      if (uDom !== targetDom && !rawSrc.endsWith("@" + targetDom)) {
        return false;
      }
    }

    if (currentStatusFilter === "ACTIVE") {
      const isActivelyRunning = (currentActiveUsers || []).includes(src);
      return isActivelyRunning || u.overall_status === "RUNNING" || u.overall_status === "IN_PROGRESS";
    }
    if (currentStatusFilter === "COMPLETED") {
      return u.overall_status === "SUCCESS" || u.overall_status === "COMPLETED";
    }
    if (currentStatusFilter === "PENDING") {
      return u.overall_status === "PENDING" || u.overall_status === "PARTIAL";
    }
    if (currentStatusFilter === "FAILED") {
      return u.overall_status === "FAILED";
    }
    return true; // "ALL"
  });

  // Dynamically determine which service columns were selected/active across accounts
  const hasMail = currentUsersData.length > 0 && currentUsersData.some(u => u.mail_status && u.mail_status !== "SKIPPED" && u.mail_status !== "NOT_SELECTED" && u.mail_status !== "DISABLED");
  const hasDrive = currentUsersData.length > 0 && currentUsersData.some(u => u.drive_status && u.drive_status !== "SKIPPED" && u.drive_status !== "NOT_SELECTED" && u.drive_status !== "DISABLED");
  const hasContacts = currentUsersData.length > 0 && currentUsersData.some(u => u.contacts_status && u.contacts_status !== "SKIPPED" && u.contacts_status !== "NOT_SELECTED" && u.contacts_status !== "DISABLED");
  const hasCalendar = currentUsersData.length > 0 && currentUsersData.some(u => u.calendar_status && u.calendar_status !== "SKIPPED" && u.calendar_status !== "NOT_SELECTED" && u.calendar_status !== "DISABLED");
  const hasChat = currentUsersData.length > 0 && currentUsersData.some(u => u.chat_status && u.chat_status !== "SKIPPED" && u.chat_status !== "NOT_SELECTED" && u.chat_status !== "DISABLED");

  // Dynamically synchronize the <thead> with active services
  const table = tbody.closest("table");
  const thead = table ? table.querySelector("thead") : null;
  if (thead) {
    thead.innerHTML = `
      <tr>
        <th>Source User</th>
        <th>Destination User</th>
        <th>Overall Status</th>
        ${hasMail ? '<th>Mail</th>' : ''}
        ${hasDrive ? '<th>Drive</th>' : ''}
        ${hasContacts ? '<th>Contacts</th>' : ''}
        ${hasCalendar ? '<th>Calendar</th>' : ''}
        ${hasChat ? '<th>Chat</th>' : ''}
        <th style="text-align: right; width: 115px;">Action</th>
      </tr>
    `;
  }

  const colCount = 4 + (hasMail ? 1 : 0) + (hasDrive ? 1 : 0) + (hasContacts ? 1 : 0) + (hasCalendar ? 1 : 0) + (hasChat ? 1 : 0);

  if (filtered.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="${colCount}" style="text-align: center; color: var(--text-dim); padding: 36px 20px;">
          ${currentUsersData.length === 0 ? 'No accounts queued yet for your user. Use User Discovery & Service Mapping to initiate a migration.' : 'No accounts matching current filter.'}
        </td>
      </tr>
    `;
    return;
  }

  // Sort and group by domain when displaying All Domains with multiple domains
  const uniqueDomains = Array.from(new Set(filtered.map(u => (u.source_user || '').split('@')[1] || '').filter(Boolean))).sort();
  const showDomainDividers = currentDomainFilter === "ALL" && uniqueDomains.length > 1;

  let sortedFiltered = filtered;
  if (showDomainDividers) {
    sortedFiltered = [...filtered].sort((a, b) => {
      const domA = (a.source_user || '').split('@')[1] || '';
      const domB = (b.source_user || '').split('@')[1] || '';
      if (domA !== domB) return domA.localeCompare(domB);
      return (a.source_user || '').localeCompare(b.source_user || '');
    });
  }

  const getBadge = (status, userObj) => {
    if (status === "SUCCESS" || status === "COMPLETED") return `<span class="badge badge-success">COMPLETED</span>`;
    if (status === "PARTIAL") return `<span class="badge" style="background: #fef3c7; color: #b45309; border: 1px solid #fde68a;">PARTIAL</span>`;
    if (status === "FAILED") return `<span class="badge badge-danger">FAILED</span>`;
    if (status === "RUNNING" || status === "IN_PROGRESS") {
      const srcUser = userObj ? (userObj.source_user || "").toLowerCase() : "";
      const isActivelyRunning = (currentActiveUsers || []).includes(srcUser);
      if (isActivelyRunning) {
        return `<span class="badge badge-warning" style="display: inline-flex; align-items: center; gap: 4px;"><span class="sync-dot live-pulse" style="width: 5px; height: 5px; border-radius: 50%; background: #d97706; display: inline-block;"></span> TRANSFERRING</span>`;
      }
      return `<span class="badge" style="background: #f1f5f9; color: #475569; border: 1px solid #cbd5e1;" title="Worker not currently executing; click Migrate or Resume to continue">⏸️ AWAITING RESUME</span>`;
    }
    if (status === "SKIPPED" || status === "NOT_SELECTED" || status === "DISABLED") {
      return `<span class="badge" style="background: #f1f5f9; color: #94a3b8; border: 1px solid #e2e8f0; font-weight: 500;">SKIPPED</span>`;
    }
    return `<span class="badge badge-operator">${status || "PENDING"}</span>`;
  };

  let lastDomainSeen = null;
  const rowsHtml = [];

  sortedFiltered.forEach(u => {
    const srcDomain = (u.source_user || '').split('@')[1] || 'Unknown Domain';
    if (showDomainDividers && srcDomain !== lastDomainSeen) {
      lastDomainSeen = srcDomain;
      const domAccounts = filtered.filter(x => (x.source_user || '').toLowerCase().endsWith('@' + srcDomain.toLowerCase()));
      const domCompleted = domAccounts.filter(x => x.overall_status === 'SUCCESS' || x.overall_status === 'COMPLETED').length;
      const domRunning = domAccounts.filter(x => x.overall_status === 'RUNNING' || x.overall_status === 'IN_PROGRESS').length;

      rowsHtml.push(`
        <tr class="domain-group-header-row">
          <td colspan="${colCount}">
            <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
              <div style="display: flex; align-items: center; gap: 8px;">
                <span style="font-size: 14px;">🌐</span>
                <span style="font-size: 12.5px; font-weight: 700; color: #0f172a;">Domain: ${escapeHtml(srcDomain)}</span>
                <span class="badge" style="background: #e2e8f0; color: #475569; font-size: 11px;">${domAccounts.length} accounts</span>
                <span class="badge badge-success" style="font-size: 10.5px;">${domCompleted} completed</span>
                ${domRunning > 0 ? `<span class="badge badge-warning" style="font-size: 10.5px;">${domRunning} active</span>` : ''}
              </div>
              <div style="display: flex; gap: 6px; align-items: center;">
                <button class="btn btn-secondary btn-sm" onclick="runDomainResume('${escapeHtml(srcDomain)}')" style="font-size: 10.5px; padding: 2px 8px; height: 24px;" title="Resume only ${escapeHtml(srcDomain)} accounts">▶️ Resume Domain</button>
                <button class="btn btn-secondary btn-sm" onclick="openDeltaModal('${escapeHtml(srcDomain)}')" style="font-size: 10.5px; padding: 2px 8px; height: 24px; color: #1e40af; background: #eff6ff;" title="Delta catch-up for ${escapeHtml(srcDomain)}">⚡ Delta Catch-Up</button>
                <button class="btn btn-secondary btn-sm" onclick="onDomainFilterChange('${escapeHtml(srcDomain)}')" style="font-size: 10.5px; padding: 2px 8px; height: 24px;" title="Isolate table to this domain">🔍 Isolate</button>
                <button class="btn btn-outline-danger btn-sm" onclick="confirmDeleteCompletedDomain('admin', '${escapeHtml(srcDomain)}')" style="font-size: 10.5px; padding: 2px 8px; height: 24px;" title="Delete all completed/inactive accounts for ${escapeHtml(srcDomain)}">🗑️ Delete</button>
              </div>
            </div>
          </td>
        </tr>
      `);
    }

    rowsHtml.push(`
      <tr>
        <td style="max-width: 185px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${u.source_user}">
          <strong style="color: #0f172a; font-weight: 600;">${u.source_user}</strong>
        </td>
        <td style="max-width: 185px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #475569;" title="${u.target_user}">
          ${u.target_user}
        </td>
        <td>
          <div style="display: flex; flex-direction: column; gap: 2px;">
            ${getBadge(u.overall_status, u)}
            <div style="font-size: 11px; font-weight: 600; color: #334155; margin-top: 2px; white-space: nowrap;">
              ${(u.source_total_bytes > 0 || u.source_total_items > 0)
                ? `${formatBytes(u.total_bytes_migrated || 0)}${u.source_total_bytes > 0 ? ` / ${formatBytes(u.source_total_bytes)}` : ''} &bull; ${(u.total_items_migrated || 0).toLocaleString()}${u.source_total_items > 0 ? ` of ${u.source_total_items.toLocaleString()}` : ''}`
                : `${formatBytes(u.total_bytes_migrated || 0)} &bull; ${(u.total_items_migrated || 0).toLocaleString()} items`
              }
            </div>
            ${u.total_items_remaining > 0 ? `
              <div style="font-size: 10px; color: #b45309; font-weight: 600; white-space: nowrap;">
                ⏳ ${u.total_items_remaining.toLocaleString()} left (${formatBytes(u.total_bytes_remaining)})
              </div>
            ` : (u.source_total_items > 0 && u.total_items_migrated >= u.source_total_items ? `
              <div style="font-size: 10px; color: #059669; font-weight: 500; white-space: nowrap;">✅ All items transferred</div>
            ` : '')}
            ${u.overall_status === 'FAILED' && u.last_error ? `
              <span style="font-size: 10px; color: #ef4444; max-width: 175px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; cursor: pointer; text-decoration: underline;" title="Click to view detailed error reason" onclick="showFailureDetails('${u.source_user}')">
                ⚠️ ${formatErrorHint(u.last_error)}
              </span>
            ` : ''}
          </div>
        </td>
        ${hasMail ? `
          <td>
            <div style="display: flex; flex-direction: column; gap: 2px;">
              ${getBadge(u.mail_status, u)}
              <div style="font-size: 11px; color: #475569; margin-top: 1px; white-space: nowrap;">
                <strong>${(u.emails_migrated || 0).toLocaleString()} emails</strong>
              </div>
            </div>
          </td>
        ` : ''}
        ${hasDrive ? `
          <td>
            <div style="display: flex; flex-direction: column; gap: 2px;">
              ${getBadge((u.drive_files_remaining === 0 && (u.total_drive_files > 0 || u.drive_files_migrated > 0) && !u.drive_files_failed) ? 'SUCCESS' : (u.drive_files_remaining > 0 && u.drive_files_migrated > 0 && u.drive_status === 'PENDING' ? 'PARTIAL' : u.drive_status), u)}
              <div style="font-size: 11px; color: #475569; margin-top: 1px; white-space: nowrap;">
                <strong>${(u.drive_files_migrated || 0).toLocaleString()}${u.total_drive_files > 0 ? ` of ${u.total_drive_files.toLocaleString()}` : ''} files</strong>
                <span style="color: #64748b; font-size: 10.5px;">(${formatBytes(u.drive_bytes_migrated || 0)})</span>
                ${u.drive_files_remaining > 0 ? `
                  <div style="font-size: 10px; color: #b45309; font-weight: 600; margin-top: 1px; white-space: nowrap;">⏳ ${u.drive_files_remaining.toLocaleString()} left</div>
                ` : (u.total_drive_files > 0 ? `
                  <div style="font-size: 10px; color: #059669; font-weight: 500; margin-top: 1px; white-space: nowrap;">✅ All synced</div>
                ` : '')}
              </div>
            </div>
          </td>
        ` : ''}
        ${hasContacts ? `
          <td>
            <div style="display: flex; flex-direction: column; gap: 2px;">
              ${getBadge((u.contacts_remaining === 0 && (u.total_contacts > 0 || u.contacts_migrated > 0) && !u.contacts_failed) ? 'SUCCESS' : (u.contacts_remaining > 0 && u.contacts_migrated > 0 && u.contacts_status === 'PENDING' ? 'PARTIAL' : u.contacts_status), u)}
              <div style="font-size: 11px; color: #475569; margin-top: 1px; white-space: nowrap;">
                <strong>${(u.contacts_migrated || 0).toLocaleString()}${u.total_contacts > 0 ? ` of ${u.total_contacts.toLocaleString()}` : ''} contacts</strong>
                ${u.contacts_remaining > 0 ? `
                  <div style="font-size: 10px; color: #b45309; font-weight: 600; margin-top: 1px; white-space: nowrap;">⏳ ${u.contacts_remaining.toLocaleString()} left</div>
                ` : (u.total_contacts > 0 ? `
                  <div style="font-size: 10px; color: #059669; font-weight: 500; margin-top: 1px; white-space: nowrap;">✅ All synced</div>
                ` : '')}
              </div>
            </div>
          </td>
        ` : ''}
        ${hasCalendar ? `
          <td>
            <div style="display: flex; flex-direction: column; gap: 2px;">
              ${getBadge((u.calendar_events_remaining === 0 && (u.total_calendar_events > 0 || u.calendar_events_migrated > 0) && !u.calendar_events_failed) ? 'SUCCESS' : (u.calendar_events_remaining > 0 && u.calendar_events_migrated > 0 && u.calendar_status === 'PENDING' ? 'PARTIAL' : u.calendar_status), u)}
              <div style="font-size: 11px; color: #475569; margin-top: 1px; white-space: nowrap;">
                <strong>${(u.calendar_events_migrated || 0).toLocaleString()}${u.total_calendar_events > 0 ? ` of ${u.total_calendar_events.toLocaleString()}` : ''} events</strong>
                ${u.calendar_events_remaining > 0 ? `
                  <div style="font-size: 10px; color: #b45309; font-weight: 600; margin-top: 1px; white-space: nowrap;">⏳ ${u.calendar_events_remaining.toLocaleString()} left</div>
                ` : (u.total_calendar_events > 0 ? `
                  <div style="font-size: 10px; color: #059669; font-weight: 500; margin-top: 1px; white-space: nowrap;">✅ All synced</div>
                ` : '')}
              </div>
            </div>
          </td>
        ` : ''}
        ${hasChat ? `
          <td>
            <div style="display: flex; flex-direction: column; gap: 2px;">
              ${getBadge(u.chat_status, u)}
              <div style="font-size: 11px; color: #475569; margin-top: 1px; white-space: nowrap;">
                <strong>${(u.chat_messages_migrated || 0).toLocaleString()} msgs</strong>
              </div>
            </div>
          </td>
        ` : ''}
        <td style="white-space: nowrap; text-align: right; width: 115px;">
          <button class="btn btn-action-single btn-sm" onclick="runSingleUserMigrate('${u.source_user}', '${u.target_user}')" title="Start or Resume Migration for ${u.source_user}" style="padding: 3px 8px; font-weight: 600; font-size: 11px; border-radius: 5px;">
            Migrate
          </button>
          <button class="btn btn-outline-danger btn-sm" onclick="deleteMigrationProcess('${u.source_user}')" title="Delete ${u.source_user} from migration queue" style="padding: 3px 7px; font-size: 11px; border-radius: 5px; margin-left: 4px;">
            🗑️
          </button>
        </td>
      </tr>
    `);
  });

  tbody.innerHTML = rowsHtml.join("");
}

window.deleteMigrationProcess = async function(srcUser) {
  if (!confirm(`Are you sure you want to delete migration user/process for "${srcUser}"? This will remove all associated task progress.`)) {
    return;
  }
  try {
    const res = await apiFetch(`/api/users/${encodeURIComponent(srcUser)}`, {
      method: "DELETE"
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`User ${srcUser} removed from migration queue.`, "success");
      fetchStatus();
    } else {
      showToast(data.detail || "Failed to delete migration user.", "error");
    }
  } catch (err) {
    showToast("Network error deleting user.", "error");
  }
};

window.runSingleUserMigrate = async function(src, tgt) {
  const u = currentUsersData.find(x => (x.source_user || "").toLowerCase() === (src || "").toLowerCase());
  const payload = {
    source_email: src,
    target_email: tgt,
    migrate_mail: u ? (u.mail_status && u.mail_status !== "SKIPPED") : false,
    migrate_drive: u ? (u.drive_status && u.drive_status !== "SKIPPED") : true,
    migrate_contacts: u ? (u.contacts_status && u.contacts_status !== "SKIPPED") : true,
    migrate_calendar: u ? (u.calendar_status && u.calendar_status !== "SKIPPED") : true,
    migrate_chat: u ? (u.chat_status && u.chat_status !== "SKIPPED") : false,
  };
  showToast(`Starting migration for ${src}...`, "info");
  try {
    const res = await apiFetch("/api/migrate/user", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (res.ok) {
      showToast(`Migration queued for ${src}!`, "success");
      fetchStatus();
    }
  } catch (err) {
    showToast("Failed to queue migration.", "error");
  }
};

document.getElementById("admin-user-search-input")?.addEventListener("input", () => {
  renderTableForElement("admin-user-table-body", "admin-user-search-input");
});
document.getElementById("operator-user-search-input")?.addEventListener("input", () => {
  renderTableForElement("operator-user-table-body", "operator-user-search-input");
});

// Retry
const retryFn = async () => {
  try {
    const res = await apiFetch("/api/retry", { method: "POST" });
    if (res.ok) {
      showToast("Reset failed records and restarted queue!", "success");
      fetchStatus();
    }
  } catch (err) {
    showToast("Error triggering retry.", "error");
  }
};
document.getElementById("btn-admin-table-retry")?.addEventListener("click", retryFn);
document.getElementById("btn-operator-retry")?.addEventListener("click", retryFn);

// Scan Source Data across all accounts
async function scanSourceSizesHandler(btnId) {
  const btn = document.getElementById(btnId);
  const origText = btn ? btn.innerText : "";
  if (btn) {
    btn.disabled = true;
    btn.innerText = "⏳ Scanning Source Data...";
  }
  showToast("Scanning source data volume & objects across all accounts (Drive, Contacts, Calendar)...", "info");

  try {
    const res = await apiFetch("/api/scan-source?sync=true", { method: "POST" });
    if (res.ok) {
      showToast("✅ Source scan completed! Totals and remaining work updated.", "success");
      await fetchStatus();
    } else {
      showToast("Failed to scan source accounts.", "error");
    }
  } catch (err) {
    showToast("Network error during source scan.", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerText = origText || "🔍 Scan Source Sizes";
    }
  }
}

document.getElementById("btn-admin-scan-source")?.addEventListener("click", () => scanSourceSizesHandler("btn-admin-scan-source"));
document.getElementById("btn-operator-scan-source")?.addEventListener("click", () => scanSourceSizesHandler("btn-operator-scan-source"));
document.getElementById("btn-operator-sync-names")?.addEventListener("click", () => syncDisplayNamesHandler("btn-operator-sync-names"));

// ------------------------------------------------------------------------------
// Pilot Sandbox Testing
// ------------------------------------------------------------------------------
document.getElementById("btn-run-pilot-test")?.addEventListener("click", async () => {
  const sourceEmail = document.getElementById("pilot-source-email").value.trim();
  const targetEmail = document.getElementById("pilot-target-email").value.trim();

  if (!sourceEmail || !sourceEmail.includes("@")) {
    showToast("Please enter a valid source test email.", "error");
    return;
  }

  const payload = {
    source_email: sourceEmail,
    target_email: targetEmail || undefined,
    migrate_mail: document.getElementById("pilot-chk-mail").checked,
    migrate_drive: document.getElementById("pilot-chk-drive").checked,
    migrate_contacts: document.getElementById("pilot-chk-contacts").checked,
    migrate_calendar: document.getElementById("pilot-chk-calendar").checked,
    migrate_chat: document.getElementById("pilot-chk-chat")?.checked ?? false,
  };

  const statusBox = document.getElementById("pilot-status-box");
  const statusText = document.getElementById("pilot-status-text");
  if (statusBox) statusBox.classList.remove("hidden");
  if (statusText) statusText.innerText = `⏳ Queuing pilot test for ${sourceEmail}...`;

  try {
    const res = await apiFetch("/api/migrate/user", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`Pilot test started for ${sourceEmail}!`, "success");
      if (statusText) {
        statusText.innerHTML = `<strong>Queued:</strong> Migrating <code>${sourceEmail}</code> &rarr; <code>${data.job.target_user}</code>. Check the live progress queue!`;
      }
      fetchStatus();
    } else {
      showToast(data.detail || "Pilot test failed.", "error");
    }
  } catch (err) {
    showToast("Network error running test.", "error");
  }
});

// ------------------------------------------------------------------------------
// Audit & Item Logs Modal
// ------------------------------------------------------------------------------
async function loadAuditLogs() {
  const service = document.getElementById("logs-filter-service")?.value || "";
  const status = document.getElementById("logs-filter-status")?.value || "";
  const user = document.getElementById("logs-filter-user")?.value?.trim() || "";
  const tbody = document.getElementById("logs-table-body");
  const statsSpan = document.getElementById("logs-stats-summary");
  const modalDb = document.getElementById("logs-modal-db-name");

  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="6" style="padding: 24px; text-align: center; color: #94a3b8;">Loading audit logs...</td></tr>`;
  }

  try {
    const params = new URLSearchParams({ limit: "150", offset: "0" });
    if (service) params.set("service", service);
    if (status) params.set("status", status);
    if (user) params.set("source_user", user);

    const res = await apiFetch(`/api/logs?${params.toString()}`);
    if (!res.ok) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="6" style="padding: 24px; text-align: center; color: #ef4444;">Failed to load logs.</td></tr>`;
      return;
    }
    const data = await res.json();
    if (modalDb && data.database) modalDb.textContent = data.database;

    if (statsSpan && data.stats) {
      statsSpan.textContent = `Total Logs: ${data.stats.total_logs || 0}`;
    }

    if (!data.logs || data.logs.length === 0) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="6" style="padding: 24px; text-align: center; color: #94a3b8;">No audit records found matching criteria.</td></tr>`;
      return;
    }

    if (tbody) {
      tbody.innerHTML = data.logs.map(log => {
        let badgeColor = "#10b981";
        if (log.status === "FAILED") badgeColor = "#ef4444";
        else if (log.status === "SKIPPED") badgeColor = "#f59e0b";
        const timeStr = log.timestamp ? new Date(log.timestamp).toLocaleTimeString() : "-";
        return `
          <tr style="border-bottom: 1px solid #f1f5f9;">
            <td style="padding: 8px 6px; color: #64748b; white-space: nowrap;">${timeStr}</td>
            <td style="padding: 8px 6px;"><span class="badge" style="text-transform: uppercase; font-size: 10px;">${escapeHtml(log.service || "")}</span></td>
            <td style="padding: 8px 6px; font-weight: 500;">${escapeHtml(log.source_user || "-")}</td>
            <td style="padding: 8px 6px; max-width: 250px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHtml(log.item_name || "")}">${escapeHtml(log.item_name || log.item_id || "-")}</td>
            <td style="padding: 8px 6px;"><span style="color: ${badgeColor}; font-weight: 600; font-size: 11px;">${escapeHtml(log.status)}</span></td>
            <td style="padding: 8px 6px; max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #64748b;" title="${escapeHtml(log.details || "")}">${escapeHtml(log.details || "-")}</td>
          </tr>
        `;
      }).join("");
    }
  } catch (err) {
    if (tbody) tbody.innerHTML = `<tr><td colspan="6" style="padding: 24px; text-align: center; color: #ef4444;">Error fetching logs.</td></tr>`;
  }
}

function openLogsModal() {
  const modal = document.getElementById("logs-modal");
  if (modal) {
    modal.style.display = "flex";
    loadAuditLogs();
  }
}

function closeLogsModal() {
  const modal = document.getElementById("logs-modal");
  if (modal) modal.style.display = "none";
}

document.getElementById("btn-admin-view-logs")?.addEventListener("click", openLogsModal);
document.getElementById("btn-operator-view-logs")?.addEventListener("click", openLogsModal);
document.getElementById("btn-logs-modal-close")?.addEventListener("click", closeLogsModal);
document.getElementById("btn-logs-modal-done")?.addEventListener("click", closeLogsModal);
document.getElementById("btn-logs-refresh")?.addEventListener("click", loadAuditLogs);
document.getElementById("logs-filter-service")?.addEventListener("change", loadAuditLogs);
document.getElementById("logs-filter-status")?.addEventListener("change", loadAuditLogs);
document.getElementById("logs-filter-user")?.addEventListener("keyup", (e) => {
  if (e.key === "Enter") loadAuditLogs();
});
// ------------------------------------------------------------------------------
// Authenticator App (2FA) Header & Modal Logic
// ------------------------------------------------------------------------------
async function openTotpManageModal() {
  const modal = document.getElementById("totp-manage-modal");
  if (!modal) return;
  modal.style.display = "flex";

  const banner = document.getElementById("totp-manage-status-banner");
  const setupBox = document.getElementById("totp-manage-setup-box");
  const disableBox = document.getElementById("totp-manage-disable-box");

  if (!currentUser) return;

  if (currentUser.totp_enabled) {
    if (banner) {
      banner.style.background = "#dcfce7";
      banner.style.color = "#166534";
      banner.innerHTML = "✅ <strong>Google Authenticator is Active</strong>";
    }
    setupBox?.classList.add("hidden");
    disableBox?.classList.remove("hidden");
  } else {
    if (banner) {
      banner.style.background = "#fef3c7";
      banner.style.color = "#92400e";
      banner.innerHTML = "⚠️ <strong>Authenticator App is Not Configured</strong><br><span style='font-size: 11px;'>Pair Google Authenticator to enable instant 6-digit login.</span>";
    }
    disableBox?.classList.add("hidden");
    setupBox?.classList.remove("hidden");
    await loadTotpSetupData();
  }
}

async function loadTotpSetupData() {
  try {
    const res = await apiFetch("/api/auth/totp/setup", { method: "POST" });
    if (!res.ok) return;
    const data = await res.json();
    const qrImg = document.getElementById("totp-manage-qr-img");
    const keyDisplay = document.getElementById("totp-manage-key-display");
    if (qrImg && data.qr_data_uri) {
      qrImg.src = data.qr_data_uri;
    }
    if (keyDisplay) {
      keyDisplay.innerText = data.secret_display || data.secret;
      keyDisplay.dataset.secret = data.secret;
    }
  } catch (e) {
    showToast("Failed to load Authenticator setup.", "error");
  }
}

document.getElementById("btn-header-totp")?.addEventListener("click", openTotpManageModal);
document.getElementById("btn-totp-manage-close")?.addEventListener("click", () => {
  const modal = document.getElementById("totp-manage-modal");
  if (modal) modal.style.display = "none";
});

document.getElementById("btn-totp-manage-copy-key")?.addEventListener("click", () => {
  const keyDisplay = document.getElementById("totp-manage-key-display");
  const text = keyDisplay?.dataset.secret || keyDisplay?.innerText || "";
  if (text) {
    navigator.clipboard.writeText(text);
    showToast("Setup Key copied to clipboard!", "success");
  }
});

document.getElementById("btn-totp-manage-reconfigure")?.addEventListener("click", async () => {
  document.getElementById("totp-manage-disable-box")?.classList.add("hidden");
  document.getElementById("totp-manage-setup-box")?.classList.remove("hidden");
  await loadTotpSetupData();
});

document.getElementById("btn-totp-manage-activate")?.addEventListener("click", async () => {
  const code = document.getElementById("input-totp-manage-code")?.value.trim() || "";
  if (code.length !== 6) {
    showToast("Please enter the 6-digit code from Google Authenticator.", "error");
    return;
  }
  try {
    const res = await apiFetch("/api/auth/totp/activate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code })
    });
    const data = await res.json();
    if (res.ok) {
      showToast("✅ Google Authenticator successfully activated!", "success");
      currentUser = data.user;
      openTotpManageModal();
    } else {
      showToast(data.detail || "Invalid code.", "error");
    }
  } catch (e) {
    showToast("Network error activating Authenticator.", "error");
  }
});

document.getElementById("btn-totp-manage-disable")?.addEventListener("click", async () => {
  const code = document.getElementById("input-totp-disable-code")?.value.trim() || "";
  if (code.length !== 6) {
    showToast("Enter your current 6-digit Authenticator code to disable 2FA.", "error");
    document.getElementById("input-totp-disable-code")?.focus();
    return;
  }
  try {
    const res = await apiFetch("/api/auth/totp/disable", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code })
    });
    const data = await res.json();
    if (res.ok) {
      showToast("Authenticator App disabled.", "info");
      currentUser = data.user;
      document.getElementById("input-totp-disable-code").value = "";
      openTotpManageModal();
    } else {
      showToast(data.detail || "Failed to disable Authenticator.", "error");
    }
  } catch (e) {
    showToast("Network error.", "error");
  }
});



// ------------------------------------------------------------------------------
// Initialization & Polling
// ------------------------------------------------------------------------------
async function fetchInitialData() {
  await loadDomains();
  await checkCredentialsInfo();
  if (currentUser && currentUser.role === "ADMIN") {
    await loadSmtpSettings();
  }
  await fetchStatus();
}

initAuth();

setInterval(() => {
  if (currentUser && isPolling) {
    if (document.hidden) return;
    fetchStatus();
  }
}, 8000);


// ------------------------------------------------------------------------------
// IMAP & Third-Party Sync Module (imapsync)
// ------------------------------------------------------------------------------
let imapPresetsData = [];
let currentViewingImapJobId = null;
let imapLogInterval = null;

async function initImapPresets() {
  const container = document.getElementById("imap-presets-container");
  if (!container) return;
  try {
    const res = await apiRequest("/api/imap/presets");
    if (!res) return;
    imapPresetsData = res.presets || [];

    const badge = document.getElementById("imap-binary-badge");
    if (badge) {
      if (res.imapsync_installed) {
        badge.className = "badge badge-success";
        badge.style.background = "#dcfce7";
        badge.style.color = "#166534";
        badge.innerText = "🟢 imapsync Engine Ready";
      } else {
        badge.className = "badge badge-warning";
        badge.style.background = "#fef3c7";
        badge.style.color = "#92400e";
        badge.innerText = "⚠️ imapsync Not Detected (Check Host)";
      }
    }

    container.innerHTML = imapPresetsData.map(p => `
      <div style="display: inline-flex; align-items: center; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px; padding: 4px 8px; font-size: 12px; gap: 6px;">
        <span style="font-weight: 600; color: #334155;">${escapeHtml(p.name)}</span>
        <button type="button" class="btn btn-outline btn-xs" style="padding: 2px 6px; font-size: 10px;" onclick="applyImapPreset('${p.id}', 'src')">Set as Source</button>
        <button type="button" class="btn btn-primary btn-xs" style="padding: 2px 6px; font-size: 10px;" onclick="applyImapPreset('${p.id}', 'dst')">Set as Target</button>
      </div>
    `).join("");
  } catch (err) {
    console.warn("Could not load IMAP presets:", err);
  }
}

function toggleImapDstType() {
  const isGoogle = document.getElementById("imap-dst-type-google")?.checked;
  const saBadge = document.getElementById("imap-dst-sa-badge");
  const passGroup = document.getElementById("imap-dst-pass-group");
  const hostInput = document.getElementById("imap-dst-host");
  const portInput = document.getElementById("imap-dst-port");
  const sslInput = document.getElementById("imap-dst-ssl");
  const testBtn = document.getElementById("btn-test-dst-imap");

  if (isGoogle) {
    if (saBadge) saBadge.style.display = "flex";
    if (passGroup) passGroup.style.display = "none";
    if (hostInput) hostInput.value = "imap.gmail.com";
    if (portInput) portInput.value = "993";
    if (sslInput) sslInput.checked = true;
    if (testBtn) testBtn.innerText = "🔌 Test Google Workspace Destination";
  } else {
    if (saBadge) saBadge.style.display = "none";
    if (passGroup) passGroup.style.display = "block";
    if (testBtn) testBtn.innerText = "🔌 Test Destination Connection";
  }
}

function applyImapPreset(presetId, targetType) {
  const p = imapPresetsData.find(x => x.id === presetId);
  if (!p) return;
  const prefix = targetType === "src" ? "imap-src" : "imap-dst";
  const hostEl = document.getElementById(`${prefix}-host`);
  const portEl = document.getElementById(`${prefix}-port`);
  const sslEl = document.getElementById(`${prefix}-ssl`);

  if (hostEl) hostEl.value = p.host;
  if (portEl) portEl.value = p.port;
  if (sslEl) sslEl.checked = !!p.ssl;

  if (targetType === "dst") {
    const radioGoogle = document.getElementById("imap-dst-type-google");
    const radioCustom = document.getElementById("imap-dst-type-custom");
    if (p.id === "gmail") {
      if (radioGoogle) radioGoogle.checked = true;
    } else {
      if (radioCustom) radioCustom.checked = true;
    }
    toggleImapDstType();
  }

  const noteBox = document.getElementById("imap-preset-note");
  if (noteBox) {
    noteBox.style.display = "block";
    noteBox.innerHTML = `<strong>💡 ${escapeHtml(p.name)} Guide:</strong> ${escapeHtml(p.note)}`;
  }
  showToast(`Applied ${p.name} settings to ${targetType === "src" ? "Source" : "Destination"}.`, "info");
}

async function testSingleImapConnection(type) {
  const prefix = type === "src" ? "imap-src" : "imap-dst";
  const badgeId = type === "src" ? "source-imap-check-badge" : "target-imap-check-badge";
  const badge = document.getElementById(badgeId);

  const isGoogleDest = (type === "dst" && document.getElementById("imap-dst-type-google")?.checked);
  const host = document.getElementById(`${prefix}-host`)?.value.trim() || (isGoogleDest ? "imap.gmail.com" : "");
  const port = parseInt(document.getElementById(`${prefix}-port`)?.value || "993");
  const ssl = document.getElementById(`${prefix}-ssl`)?.checked ?? true;
  const user = document.getElementById(`${prefix}-user`)?.value.trim();
  const pass = document.getElementById(`${prefix}-pass`)?.value || "";

  if (isGoogleDest) {
    if (!user) {
      showToast("Please enter the Destination Google Workspace email address to test.", "warning");
      return false;
    }
  } else {
    if (!host || !user || !pass) {
      showToast("Please enter Host, Username, and Password to test.", "warning");
      return false;
    }
  }

  if (badge) {
    badge.style.display = "inline-block";
    badge.className = "badge badge-info";
    badge.innerText = isGoogleDest ? "⏳ Verifying Service Account..." : "⏳ Testing...";
  }

  try {
    const payload = {
      host: host,
      port: port,
      ssl: ssl,
      user: user,
      password: isGoogleDest ? "" : pass,
      auth_mech: isGoogleDest ? "XOAUTH2" : "LOGIN"
    };

    const res = await apiRequest("/api/imap/test", {
      method: "POST",
      body: JSON.stringify(payload)
    });

    if (res && res.success) {
      if (badge) {
        badge.className = "badge badge-success";
        badge.style.background = "#dcfce7";
        badge.style.color = "#166534";
        badge.innerText = isGoogleDest ? "✅ Google SA Connected" : "✅ Connected";
      }
      showToast(res.message, "success");
      return true;
    } else {
      if (badge) {
        badge.className = "badge badge-danger";
        badge.style.background = "#fee2e2";
        badge.style.color = "#991b1b";
        badge.innerText = "❌ Auth Failed";
      }
      showToast(res ? res.message : "Connection failed", "error");
      return false;
    }
  } catch (err) {
    if (badge) {
      badge.className = "badge badge-danger";
      badge.innerText = "❌ Error";
    }
    showToast(`Test error: ${err.message}`, "error");
    return false;
  }
}

async function testBothImapConnections() {
  const btn = document.getElementById("btn-imap-test-both");
  if (btn) btn.disabled = true;
  showToast("Testing Source and Destination IMAP connections...", "info");
  const ok1 = await testSingleImapConnection("src");
  const ok2 = await testSingleImapConnection("dst");
  if (btn) btn.disabled = false;
  if (ok1 && ok2) {
    showToast("🎉 Both Source and Destination IMAP servers connected successfully!", "success");
  }
}

async function startSingleImapSync() {
  const srcHost = document.getElementById("imap-src-host")?.value.trim();
  const srcPort = parseInt(document.getElementById("imap-src-port")?.value || "993");
  const srcSsl = document.getElementById("imap-src-ssl")?.checked;
  const srcUser = document.getElementById("imap-src-user")?.value.trim();
  const srcPass = document.getElementById("imap-src-pass")?.value;

  const isGoogleDest = document.getElementById("imap-dst-type-google")?.checked;
  const dstHost = document.getElementById("imap-dst-host")?.value.trim() || (isGoogleDest ? "imap.gmail.com" : "");
  const dstPort = parseInt(document.getElementById("imap-dst-port")?.value || "993");
  const dstSsl = document.getElementById("imap-dst-ssl")?.checked ?? true;
  const dstUser = document.getElementById("imap-dst-user")?.value.trim();
  const dstPass = document.getElementById("imap-dst-pass")?.value || "";

  const dryRun = document.getElementById("imap-opt-dry-run")?.checked || false;
  const subfolder = document.getElementById("imap-opt-subfolder")?.value.trim() || "";
  const exclude = document.getElementById("imap-opt-exclude")?.value.trim() || "";

  if (!srcHost || !srcUser || !srcPass) {
    showToast("Please provide all Source Mailbox credentials (Host, User, Password).", "warning");
    return;
  }

  if (isGoogleDest) {
    if (!dstUser) {
      showToast("Please provide the Destination Google Workspace email address.", "warning");
      return;
    }
  } else {
    if (!dstHost || !dstUser || !dstPass) {
      showToast("Please provide all Destination Mailbox credentials (Host, User, Password).", "warning");
      return;
    }
  }

  const btn = document.getElementById("btn-imap-start-sync");
  if (btn) btn.disabled = true;

  try {
    const payload = {
      source_host: srcHost,
      source_port: srcPort,
      source_ssl: srcSsl,
      source_user: srcUser,
      source_pass: srcPass,
      target_host: dstHost,
      target_port: dstPort,
      target_ssl: dstSsl,
      target_user: dstUser,
      target_pass: isGoogleDest ? "" : dstPass,
      target_auth_mech: isGoogleDest ? "XOAUTH2" : "LOGIN",
      dry_run: dryRun,
      subfolder_dest: subfolder,
      exclude_folders: exclude,
    };

    const res = await apiRequest("/api/imap/start", {
      method: "POST",
      body: JSON.stringify(payload)
    });

    if (res && res.job_id) {
      showToast(`🚀 IMAP sync started (Job #${res.job_id}). Monitoring progress...`, "success");
      loadImapJobs();
      viewImapLog(res.job_id);
    } else {
      showToast("Failed to queue IMAP sync job.", "error");
    }
  } catch (err) {
    showToast(`Error starting IMAP sync: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function uploadBatchImapCsv() {
  const fileInput = document.getElementById("imap-batch-file");
  if (!fileInput || !fileInput.files.length) {
    showToast("Please select a CSV file first.", "warning");
    return;
  }

  const defaultSrcHost = document.getElementById("imap-batch-default-src-host")?.value.trim() || "";
  const defaultDstHost = document.getElementById("imap-batch-default-dst-host")?.value.trim() || "";
  const dryRun = document.getElementById("imap-opt-dry-run")?.checked || false;

  const formData = new FormData();
  formData.append("file", fileInput.files[0]);
  formData.append("default_source_host", defaultSrcHost);
  formData.append("default_target_host", defaultDstHost || "imap.gmail.com");
  formData.append("default_target_auth_mech", "XOAUTH2");
  formData.append("dry_run", dryRun);

  const btn = document.getElementById("btn-imap-upload-batch");
  if (btn) btn.disabled = true;
  showToast("Uploading batch CSV and scheduling jobs...", "info");

  try {
    const res = await apiFetch("/api/imap/batch", {
      method: "POST",
      body: formData
    });
    const data = await res.json();
    if (res.ok && data.status === "BATCH_QUEUED") {
      showToast(`✅ Successfully queued ${data.total_queued} IMAP sync accounts!`, "success");
      fileInput.value = "";
      loadImapJobs();
    } else {
      showToast(`Batch error: ${data.detail || "Failed to parse CSV"}`, "error");
    }
  } catch (err) {
    showToast(`Upload error: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function loadImapJobs() {
  const tbody = document.getElementById("imap-jobs-table-body");
  const countBadge = document.getElementById("imap-jobs-count-badge");
  if (!tbody) return;

  try {
    const res = await apiRequest("/api/imap/jobs?limit=50");
    if (!res || !res.jobs) return;
    const jobs = res.jobs;

    if (countBadge) {
      countBadge.innerText = `${jobs.length} Job${jobs.length === 1 ? "" : "s"}`;
    }

    if (!jobs.length) {
      tbody.innerHTML = `
        <tr>
          <td colspan="8" style="text-align: center; padding: 24px; color: var(--text-muted);">
            No IMAP sync jobs yet. Configure above to start.
          </td>
        </tr>
      `;
      return;
    }

    tbody.innerHTML = jobs.map(j => {
      let statusBadge = `<span class="badge badge-info">${escapeHtml(j.status)}</span>`;
      if (j.status === "COMPLETED") {
        statusBadge = `<span class="badge badge-success" style="background: #dcfce7; color: #166534;">✅ Completed</span>`;
      } else if (j.status === "RUNNING") {
        statusBadge = `<span class="badge" style="background: #dbeafe; color: #1e40af; animation: pulse 2s infinite;">⚡ Running</span>`;
      } else if (j.status === "FAILED") {
        statusBadge = `<span class="badge badge-danger" style="background: #fee2e2; color: #991b1b;">❌ Failed</span>`;
      } else if (j.status === "CANCELLED") {
        statusBadge = `<span class="badge" style="background: #f1f5f9; color: #475569;">⏹️ Stopped</span>`;
      }

      let errSubtitle = '';
      if (j.error_message) {
        errSubtitle = `<div style="font-size: 11px; color: #dc2626; max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 3px;" title="${escapeHtml(j.error_message)}">${escapeHtml(j.error_message)}</div>`;
      }

      const total = j.total_messages || 0;
      const transferred = j.migrated_messages || 0;
      const pct = total > 0 ? Math.min(100, Math.round((transferred / total) * 100)) : (j.status === "COMPLETED" ? 100 : 0);
      const isDry = j.dry_run ? ' <span style="font-size: 10px; color: #d97706; font-weight: 600;">[DRY-RUN]</span>' : '';
      const dateStr = j.started_at ? j.started_at.substring(11, 19) : (j.created_at ? j.created_at.substring(11, 19) : '--');

      return `
        <tr style="border-bottom: 1px solid #f1f5f9; font-size: 13px;">
          <td style="padding: 10px; font-weight: 700;">#${j.id}</td>
          <td style="padding: 10px;">
            <div><strong>${escapeHtml(j.source_user)}</strong></div>
            <div style="font-size: 11px; color: #64748b;">${escapeHtml(j.source_host)}:${j.source_port}</div>
          </td>
          <td style="padding: 10px;">
            <div><strong>${escapeHtml(j.target_user)}</strong></div>
            <div style="font-size: 11px; color: #64748b;">${escapeHtml(j.target_host)}:${j.target_port}</div>
          </td>
          <td style="padding: 10px;">${statusBadge}${isDry}${errSubtitle}</td>
          <td style="padding: 10px; min-width: 140px;">
            <div style="display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 3px;">
              <span>${transferred} / ${total || '--'} msgs</span>
              <span>${pct}%</span>
            </div>
            <div style="width: 100%; height: 6px; background: #e2e8f0; border-radius: 999px; overflow: hidden;">
              <div style="height: 100%; width: ${pct}%; background: #3b82f6; border-radius: 999px; transition: width 0.3s ease;"></div>
            </div>
          </td>
          <td style="padding: 10px; color: ${j.errors_count > 0 ? '#dc2626' : '#64748b'}; font-weight: ${j.errors_count > 0 ? '700' : 'normal'};">
            ${j.errors_count || 0}
          </td>
          <td style="padding: 10px; font-size: 11px; color: #64748b;">
            ${dateStr}
          </td>
          <td style="padding: 10px; text-align: right; white-space: nowrap;">
            <button class="btn btn-outline btn-xs" onclick="viewImapLog(${j.id})" title="View real-time console log">💻 Log</button>
            ${j.is_running ? `<button class="btn btn-danger btn-xs" onclick="stopImapJob(${j.id})" style="margin-left: 4px;">⏹️ Stop</button>` : ''}
            <button class="btn btn-secondary btn-xs" onclick="deleteImapJob(${j.id})" style="margin-left: 4px;" title="Delete record">🗑️</button>
          </td>
        </tr>
      `;
    }).join("");
  } catch (err) {
    console.warn("Could not load IMAP jobs:", err);
  }
}

async function viewImapLog(jobId) {
  currentViewingImapJobId = jobId;
  const modal = document.getElementById("imap-log-modal");
  const modalJobId = document.getElementById("imap-modal-job-id");
  const terminal = document.getElementById("imap-modal-terminal");

  if (modalJobId) modalJobId.innerText = `Job #${jobId}`;
  if (modal) modal.classList.remove("hidden");
  if (terminal) terminal.innerText = "Connecting to imapsync console output...";

  await refreshCurrentImapLog();

  if (imapLogInterval) clearInterval(imapLogInterval);
  imapLogInterval = setInterval(refreshCurrentImapLog, 3000);
}

async function refreshCurrentImapLog() {
  if (!currentViewingImapJobId) return;
  const terminal = document.getElementById("imap-modal-terminal");
  if (!terminal) return;

  try {
    const res = await apiRequest(`/api/imap/jobs/${currentViewingImapJobId}/log`);
    if (res && res.log) {
      terminal.innerText = res.log;
      terminal.scrollTop = terminal.scrollHeight;
    }
  } catch (err) {
    terminal.innerText += `\n[Error refreshing log: ${err.message}]`;
  }
}

function closeImapLogModal() {
  const modal = document.getElementById("imap-log-modal");
  if (modal) modal.classList.add("hidden");
  currentViewingImapJobId = null;
  if (imapLogInterval) {
    clearInterval(imapLogInterval);
    imapLogInterval = null;
  }
}

async function stopImapJob(jobId) {
  if (!confirm(`Are you sure you want to stop IMAP sync Job #${jobId}?`)) return;
  try {
    const res = await apiRequest(`/api/imap/jobs/${jobId}/stop`, { method: "POST" });
    if (res && res.stopped) {
      showToast(`Job #${jobId} stopped.`, "info");
      loadImapJobs();
    }
  } catch (err) {
    showToast(`Error stopping job: ${err.message}`, "error");
  }
}

async function deleteImapJob(jobId) {
  if (!confirm(`Delete record for Job #${jobId}?`)) return;
  try {
    await apiRequest(`/api/imap/jobs/${jobId}`, { method: "DELETE" });
    showToast(`Job #${jobId} deleted.`, "info");
    loadImapJobs();
  } catch (err) {
    showToast(`Error deleting job: ${err.message}`, "error");
  }
}

// Automatically refresh IMAP jobs table every 6 seconds when viewing IMAP tab
setInterval(() => {
  if (document.hidden) return;
  const activePane = document.querySelector(".tab-pane:not(.hidden)");
  if (activePane && activePane.id === "tab-admin-imap") {
    loadImapJobs();
  } else if (activePane && activePane.id === "tab-admin-chat") {
    loadChatImportSpaces();
  }
}, 6000);

// ------------------------------------------------------------------------------
// Google Chat Import Mode UI Controls (chat.import)
// ------------------------------------------------------------------------------
async function loadChatImportSpaces() {
  const tbody = document.getElementById("chat-spaces-table-body");
  if (!tbody) return;
  try {
    const res = await apiRequest("/api/chat/spaces");
    const spaces = (res && res.spaces) || [];
    if (spaces.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="8" style="text-align: center; color: var(--text-dim); padding: 26px;">
            No Chat Spaces imported yet. Use either tool above or select "Chat" in User Discovery &amp; Mapping.
          </td>
        </tr>`;
      return;
    }

    tbody.innerHTML = spaces.map(sp => {
      const st = (sp.status || "").toUpperCase();
      let badge = `<span class="badge badge-info">${escapeHtml(st)}</span>`;
      if (st === "COMPLETED") badge = `<span class="badge badge-success">COMPLETED</span>`;
      else if (st === "IMPORTING") badge = `<span class="badge badge-warning">IMPORTING</span>`;
      else if (st === "FAILED") badge = `<span class="badge badge-danger">FAILED</span>`;

      const timeStr = st === "COMPLETED"
        ? (sp.completed_at ? `Done: ${sp.completed_at.slice(0, 19).replace("T", " ")}` : "Finalized")
        : (sp.import_expire_time ? `Exp: ${sp.import_expire_time.slice(0, 10)}` : "In Import Mode");

      const completeBtn = st === "IMPORTING"
        ? `<button class="btn btn-success btn-sm" onclick="completeChatSpace(${sp.id})" style="padding: 3px 8px; font-size: 11px;">✅ Complete</button>`
        : "";

      return `
        <tr>
          <td><strong>${escapeHtml(sp.display_name || "Chat Space")}</strong><br><small style="color: var(--text-muted);">${escapeHtml(sp.source_space_id || "")}</small></td>
          <td style="font-family: monospace; font-size: 11.5px;">${escapeHtml(sp.target_space_name || "--")}</td>
          <td><span class="badge" style="background: #f1f5f9; color: #334155;">${escapeHtml(sp.space_type || "SPACE")}</span></td>
          <td style="font-size: 12px;">${escapeHtml(sp.target_user || sp.source_user || "--")}</td>
          <td>${badge}${sp.error ? `<div style="font-size: 10px; color: #ef4444; max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHtml(sp.error)}">${escapeHtml(sp.error)}</div>` : ""}</td>
          <td><strong>${(sp.message_count || 0).toLocaleString()}</strong></td>
          <td style="font-size: 11px; color: var(--text-muted);">${escapeHtml(timeStr)}</td>
          <td style="text-align: right; white-space: nowrap;">
            ${completeBtn}
            <button class="btn btn-outline-danger btn-sm" onclick="deleteChatSpaceRecord(${sp.id})" style="padding: 3px 7px; font-size: 11px; margin-left: 4px;">🗑️</button>
          </td>
        </tr>
      `;
    }).join("");
  } catch (err) {
    console.error("Failed loading Chat Import spaces:", err);
  }
}

document.getElementById("btn-refresh-chat-spaces")?.addEventListener("click", loadChatImportSpaces);

document.getElementById("btn-test-chat-import")?.addEventListener("click", async () => {
  const targetEmail = document.getElementById("chat-test-target")?.value.trim();
  const sourceEmail = document.getElementById("chat-test-source")?.value.trim();
  const box = document.getElementById("chat-test-result");

  if (!targetEmail || !targetEmail.includes("@")) {
    showToast("Enter a Target Workspace user email to test chat.import authorization.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/chat/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_email: targetEmail, source_email: sourceEmail || undefined })
    });
    const data = await res.json();
    if (box) {
      box.classList.remove("hidden");
      if (res.ok) {
        box.style.background = "#f0fdf4";
        box.style.border = "1px solid #bbf7d0";
        box.style.color = "#166534";
        box.innerHTML = `${escapeHtml(data.chat_import_message)}${data.source_read_message ? `<br>${escapeHtml(data.source_read_message)}` : ""}`;
        showToast("Google Chat Import API DWD check passed!", "success");
      } else {
        box.style.background = "#fef2f2";
        box.style.border = "1px solid #fecaca";
        box.style.color = "#991b1b";
        box.innerHTML = escapeHtml(data.detail || "Authorization test failed.");
        showToast("chat.import DWD check failed.", "error");
      }
    }
  } catch (err) {
    showToast(`Error testing Chat Import auth: ${err.message}`, "error");
  }
});

document.getElementById("btn-start-chat-user-migrate")?.addEventListener("click", async () => {
  const src = document.getElementById("chat-mig-source")?.value.trim();
  const tgt = document.getElementById("chat-mig-target")?.value.trim();
  if (!src || !src.includes("@")) {
    showToast("Please enter a valid Source User Email.", "error");
    return;
  }

  try {
    const res = await apiFetch("/api/chat/migrate-user", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_email: src, target_email: tgt || undefined })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`Google Chat migration started: ${data.source_email} -> ${data.target_email}`, "success");
      loadChatImportSpaces();
    } else {
      showToast(data.detail || "Failed to start Chat migration.", "error");
    }
  } catch (err) {
    showToast(`Error starting Chat migration: ${err.message}`, "error");
  }
});

document.getElementById("btn-load-sample-chat-json")?.addEventListener("click", () => {
  const actor = document.getElementById("chat-json-actor")?.value.trim() || "user@target-domain.com";
  const nowSec = Math.floor(Date.now() / 1000);
  const sample = {
    display_name: "Engineering Archive",
    space_type: "SPACE",
    space_create_time: new Date((nowSec - 86400 * 30) * 1000).toISOString(),
    description: "Imported historical messages via Google Chat Import API",
    members: [
      { email: actor }
    ],
    messages: [
      {
        id: "hist_msg_1",
        sender_email: actor,
        sender_name: actor.split("@")[0],
        text: "Welcome to the archived Engineering channel! Historical messages preserved.",
        create_time: new Date((nowSec - 86400 * 20) * 1000).toISOString(),
        thread_key: "thread-kickoff"
      },
      {
        id: "hist_msg_2",
        sender_email: actor,
        sender_name: actor.split("@")[0],
        text: "Replying directly inside the preserved historical thread.",
        create_time: new Date((nowSec - 86400 * 19) * 1000).toISOString(),
        thread_key: "thread-kickoff"
      }
    ]
  };
  const ta = document.getElementById("chat-json-payload");
  if (ta) ta.value = JSON.stringify(sample, null, 2);
});

document.getElementById("btn-inject-chat-json")?.addEventListener("click", async () => {
  const actor = document.getElementById("chat-json-actor")?.value.trim();
  const fileEl = document.getElementById("chat-json-file");
  const jsonText = document.getElementById("chat-json-payload")?.value.trim();
  const completeImport = document.getElementById("chat-json-complete")?.checked ?? true;

  if (!actor || !actor.includes("@")) {
    showToast("Please specify Target Space Owner / Actor Email.", "error");
    return;
  }

  const btn = document.getElementById("btn-inject-chat-json");
  if (btn) { btn.disabled = true; btn.innerText = "⏳ Injecting via chat.import..."; }

  try {
    let res;
    if (fileEl && fileEl.files && fileEl.files.length > 0) {
      const fd = new FormData();
      fd.append("file", fileEl.files[0]);
      res = await apiFetch(`/api/chat/import-json-file?actor_email=${encodeURIComponent(actor)}&complete_import=${completeImport}`, {
        method: "POST",
        body: fd
      });
    } else {
      if (!jsonText) {
        showToast("Paste historical Chat JSON payload or upload a .json file.", "error");
        return;
      }
      const parsed = JSON.parse(jsonText);
      parsed.actor_email = actor;
      if (parsed.complete_import === undefined) parsed.complete_import = completeImport;
      res = await apiFetch("/api/chat/import-json", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(parsed)
      });
    }
    const data = await res.json();
    if (res.ok) {
      showToast(`✅ Imported ${data.spaces_processed} space(s) & ${data.migrated_messages} message(s)!`, "success");
      loadChatImportSpaces();
    } else {
      showToast(data.detail || "Chat JSON import failed.", "error");
    }
  } catch (err) {
    showToast(`Chat import error: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.innerText = "⚡ Inject Historical Space & Messages"; }
  }
});

window.completeChatSpace = async function(rowId) {
  if (!confirm("Finalize this Import Mode Space via completeImport? Users will immediately see this Space in Google Chat.")) return;
  try {
    const res = await apiFetch(`/api/chat/spaces/${rowId}/complete`, { method: "POST" });
    const data = await res.json();
    if (res.ok) {
      showToast(`✅ Space finalized (${data.target_space_name})!`, "success");
      loadChatImportSpaces();
    } else {
      showToast(data.detail || "Failed to finalize space.", "error");
    }
  } catch (err) {
    showToast(`Error finalizing space: ${err.message}`, "error");
  }
};

window.deleteChatSpaceRecord = async function(rowId) {
  if (!confirm("Remove this Chat Space tracking record from the console DB?")) return;
  try {
    await apiRequest(`/api/chat/spaces/${rowId}`, { method: "DELETE" });
    showToast("Chat space record removed.", "info");
    loadChatImportSpaces();
  } catch (err) {
    showToast(`Error deleting record: ${err.message}`, "error");
  }
};
