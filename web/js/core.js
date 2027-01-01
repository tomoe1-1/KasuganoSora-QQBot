/* 面板前端共享状态、DOM 工具与 API 请求封装 */

export const state = {
  config: {},
  pause: false,
  personaDir: "persona",
  personaProfile: {},
  mcpServers: [],
  faqEntries: [],
  hasRunningMuseTask: false,
  museTick: 0,
  lastMuseSig: "",
  lastQrFetchMs: 0,
  pollBusy: false,
  pollFailCount: 0,
  stickerCacheBust: Date.now(),
  dirty: false,
  logTimer: null,
};

export const $ = (id) => document.getElementById(id);

export function setDisconnectBanner(disconnected) {
  const el = $("disconnectBanner");
  if (el) el.classList.toggle("hidden", !disconnected);
}

export function updateLogViewer(el, text) {
  if (!el || !text) return;
  if (el.textContent === text) return;
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
  el.textContent = text;
  if (nearBottom) {
    el.scrollTop = el.scrollHeight;
  }
}

export async function withBtnBusy(btn, fn) {
  if (!btn) return fn();
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    return await fn();
  } finally {
    btn.disabled = false;
  }
}

export function toast(msg, type = "ok") {
  const box = $("toastContainer");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    setTimeout(() => el.remove(), 220);
  }, 3200);
}

export function setDirty(flag) {
  state.dirty = flag;
  $("unsavedBadge").classList.toggle("hidden", !flag);
}

export function splitList(str) {
  return String(str || "")
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function splitKeywordList(str) {
  return String(str || "")
    .split(/[\n,，、\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function joinList(arr) {
  return Array.isArray(arr) ? arr.join(", ") : "";
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function fmtNum(n) {
  const num = Number(n || 0);
  return Number.isFinite(num) ? num.toLocaleString("zh-CN") : "0";
}

export function fmtTimeShort(ts) {
  if (!ts) return "-";
  const d = new Date(Number(ts) * 1000);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

export async function apiGet(url) {
  const res = await fetch(url, { cache: "no-store" });
  const text = await res.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (_) {
      data = { message: text.slice(0, 160) };
    }
  }
  if (!res.ok) throw new Error(data.message || `HTTP ${res.status}`);
  return data;
}

export async function apiPost(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (_) {
      data = { message: text.slice(0, 160) };
    }
  }
  if (!res.ok) throw new Error(data.message || `HTTP ${res.status}`);
  return data;
}
