import { clearSession, session } from "../stores/session.js";

const MARK_KEY = "db-workbench-consistency";
let mark = sessionStorage.getItem(MARK_KEY) || "";
let lastSource = "";

function lsnValue(text) {
  const [high, low] = text.split("/");
  return (BigInt(`0x${high}`) << 32n) | BigInt(`0x${low}`);
}

function trackConsistency(response) {
  const token = response.headers.get("X-Consistency-Token");
  try {
    if (token && (!mark || lsnValue(token) > lsnValue(mark))) {
      mark = token;
      sessionStorage.setItem(MARK_KEY, mark);
    }
  } catch {
    // 无法解析的水位不推进，保持原会话水位。
  }
  const source = response.headers.get("X-Read-Source");
  if (source && source !== lastSource) {
    lastSource = source;
    window.dispatchEvent(new CustomEvent("readsourcechange", {detail: source}));
  }
}

export function readSource() {
  return lastSource;
}

export async function request(path, {method = "GET", data, raw = false, signal} = {}) {
  const headers = new Headers();
  const current = session();
  if (current) headers.set("Authorization", `Bearer ${current.token}`);
  if (mark) headers.set("X-Min-Consistency", mark);
  if (data !== undefined) headers.set("Content-Type", "application/json");
  const response = await fetch(`/api${path}`, {method, headers, signal, body: JSON.stringify(data)});
  trackConsistency(response);
  if (response.ok) return raw ? response : response.json();
  const error = await response.json().catch(() => ({}));
  if (response.status === 401 && current) {
    clearSession();
    window.dispatchEvent(new Event("sessionchange"));
  }
  const detail = Array.isArray(error.detail)
    ? error.detail.map(entry => entry.msg).join("；")
    : error.detail;
  throw new Error(detail || `请求失败（${response.status}）`);
}
