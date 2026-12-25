// Thin client for the Xplogent backend: REST helpers + a typed WebSocket wrapper.

// ── Signing in ───────────────────────────────────────────────────────────────
// What is stored is a session token from /auth/login (it starts with "xps_"). A browser
// that was in use before people had logins may still hold the shared key itself: it is
// swapped for a session on the next load (upgradeStoredKey).
const TOKEN_KEY = "xplogent_token";
const _origFetch = window.fetch.bind(window);

// Storage may be blocked by browser privacy settings: degrade to "no saved token".
export function getToken(): string { try { return localStorage.getItem(TOKEN_KEY) || ""; } catch { return ""; } }
export function setToken(t: string) {
  try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch { /* not persisted */ }
}
export function wsTokenParam(): string { const t = getToken(); return t ? `&token=${encodeURIComponent(t)}` : ""; }

// Fired when the server rejects our token (rotated, or auth newly enabled): the app
// listens for it and shows the login screen instead of failing every call silently.
export const UNAUTHORIZED_EVENT = "xplogent:unauthorized";

// Inject the bearer token into every same-origin request so existing call sites
// don't each need to know about auth.
window.fetch = ((input: RequestInfo | URL, init: RequestInit = {}) => {
  const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  const sameOrigin = url.startsWith("/") || url.startsWith(location.origin);
  const tok = getToken();
  if (sameOrigin && tok) {
    const headers = new Headers(init.headers);
    if (!headers.has("Authorization")) headers.set("Authorization", `Bearer ${tok}`);
    init = { ...init, headers };
  }
  return _origFetch(input as RequestInfo, init).then((res) => {
    if (sameOrigin && res.status === 401 && !url.includes("/auth/check")) {
      window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    }
    return res;
  });
}) as typeof fetch;

// A malformed frame must not throw inside a socket handler (which kills the view).
function parseFrame(data: unknown): XplogentEvent | null {
  try {
    const ev = JSON.parse(String(data));
    return ev && typeof ev === "object" && typeof ev.type === "string" ? (ev as XplogentEvent) : null;
  } catch {
    return null;
  }
}

export function wsUrl(path: string): string {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}${path}`;
}

// Validate a token (or the absence of auth) without going through the wrapper,
// so we can test a freshly typed token before storing it. Defaults to the stored
// token: checking with none made every reload of a token-protected server show the
// login screen again, even right after a successful login.
export async function checkAuth(token: string = getToken()): Promise<{ required: boolean; ok?: boolean; error?: string }> {
  const headers: Record<string, string> = {};
  if (token) headers["Authorization"] = `Bearer ${token}`;
  try { return await (await _origFetch("/auth/check", { headers })).json(); }
  catch { return { required: false, ok: true }; }
}

export interface Me {
  /** open = no sign-in needed here, key = the shared key, user = their own login. */
  kind: "open" | "key" | "user" | "cli"; id: number | null; username: string; name: string;
  role: "admin" | "staff"; must_change: boolean;
}
export interface MeInfo { user: Me; logins: boolean; key_set: boolean; shared_key: boolean }
export interface LoginResult { ok: boolean; token?: string; user?: Me; error?: string; code?: string }

export async function getSignInMethods(): Promise<{ logins: boolean; shared_key: boolean }> {
  try { return await (await _origFetch("/auth/methods")).json(); }
  catch { return { logins: false, shared_key: true }; }
}

/** Sign in with a name and password, or the shared key. Stores the session when it worked. */
export async function signIn(body: { username: string; password: string } | { key: string }): Promise<LoginResult> {
  try {
    const r = await _origFetch("/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const out = (await r.json().catch(() => ({}))) as LoginResult;
    if (r.ok && out.ok && out.token) { setToken(out.token); return out; }
    return { ok: false, error: out.error || `the server said ${r.status}`, code: out.code };
  } catch {
    return { ok: false, error: "the server isn't answering" };
  }
}

/** Swap a stored shared key for a session (once, after the update that brought logins). */
export async function upgradeStoredKey(): Promise<void> {
  const t = getToken();
  if (t && !t.startsWith("xps_")) await signIn({ key: t });
}

export async function getMe(): Promise<MeInfo> {
  const r = await fetch("/auth/me");
  if (!r.ok) throw new Error(`the server said ${r.status}`);
  return r.json();
}
export async function signOut(): Promise<void> {
  try { await _origFetch("/auth/logout", { method: "POST", headers: { Authorization: `Bearer ${getToken()}` } }); } catch { /* offline: forget it here */ }
  setToken("");
}
export const changeMyPassword = (current: string, next: string) =>
  postJSON<{ ok: boolean; error?: string }>("/auth/password", { current, new: next });

// ── People (admins) ──────────────────────────────────────────────────────────
export interface Person {
  id: number; username: string; name: string; role: "admin" | "staff"; active: boolean; must_change: boolean;
  created_at: number | null; last_login_at: number | null;
}
type PersonResult = { ok: boolean; error?: string; user?: Person; password?: string };
async function sendJSON<T>(method: string, url: string, body?: unknown): Promise<T> {
  const r = await fetch(url, { method, headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
  const out = await r.json().catch(() => ({}));
  return (r.ok ? out : { ...out, ok: false, error: out?.error || `the server said ${r.status}` }) as T;
}
export async function getPeople(): Promise<{ users: Person[]; key_set: boolean; shared_key: boolean }> {
  const r = await fetch("/users");
  if (!r.ok) throw new Error(`the server said ${r.status}`);
  return r.json();
}
export const addPerson = (b: { username: string; name: string; role: string; password?: string }) => sendJSON<PersonResult>("POST", "/users", b);
export const changePerson = (id: number, b: { name?: string; role?: string; active?: boolean }) => sendJSON<PersonResult>("PATCH", `/users/${id}`, b);
export const resetPersonPassword = (id: number) => sendJSON<PersonResult>("POST", `/users/${id}/password`);
export const removePerson = (id: number) => sendJSON<PersonResult>("DELETE", `/users/${id}`);
export const setSharedKey = (on: boolean) => sendJSON<{ ok: boolean; error?: string }>("POST", "/auth/shared-key", { on });

// ── Backups (admins) ─────────────────────────────────────────────────────────
export interface BackupFile { name: string; kind: "nightly" | "backup" | "before-restore"; size: number; at: number }
export interface BackupsInfo {
  nightly: { enabled: boolean; at: string; keep: number; timezone: string; next_at: number; last_ok_at: number;
    last_error: string; last_try_at: number; last_size: number; last_rows: number; last_file: string };
  files: BackupFile[]; left_out: { recordings: number; training: number };
}
export async function getBackups(): Promise<BackupsInfo> {
  const r = await fetch("/backups");
  if (!r.ok) throw new Error(`the server said ${r.status}`);
  return r.json();
}
export const runBackup = () => sendJSON<{ ok: boolean; error?: string; size?: number }>("POST", "/backups/run");
export const restoreServerBackup = (name: string) =>
  sendJSON<{ ok: boolean; error?: string; saved_first?: string }>("POST", `/backups/${encodeURIComponent(name)}/restore`);
/** Download through fetch: a plain link can't send the sign-in, so it answered "unauthorized". */
export async function downloadFile(url: string, filename: string): Promise<void> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`the server said ${r.status}`);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(await r.blob());
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60_000);
}

export interface XplogentEvent {
  type: string;
  [key: string]: unknown;
}

export interface ApprovalRequest {
  id: string;
  tool: string;
  risk: string;
  reason: string;
  arguments: Record<string, unknown>;
}

export async function getSkills(): Promise<{ skills: { name: string; description: string; uses: number }[] }> {
  const r = await fetch("/skills");
  return r.json();
}

export interface TaskOptions {
  model?: string;
  effort?: string;
  thinking?: boolean;
  temperature?: number;
}

export type ConnStatus = "connecting" | "online" | "offline";

export class XplogentSocket {
  private ws!: WebSocket;
  private closed = false;
  private retries = 0;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private outbox: string[] = [];   // sent before the socket opened; flushed on open

  constructor(
    private onEvent: (ev: XplogentEvent) => void,
    private sessionId?: number | null,
    private onStatus?: (s: ConnStatus) => void,
  ) {
    this.connect();
  }

  private connect() {
    this.timer = null;
    if (this.closed) return;
    const qs = this.sessionId ? `?session_id=${this.sessionId}` : "?";
    this.onStatus?.("connecting");
    const ws = new WebSocket(wsUrl(`/ws${qs}${wsTokenParam()}`));
    this.ws = ws;
    ws.onopen = () => {
      this.retries = 0;
      this.onStatus?.("online");
      for (const m of this.outbox.splice(0)) ws.send(m);
    };
    ws.onmessage = (m) => { const ev = parseFrame(m.data); if (ev) this.onEvent(ev); };
    ws.onclose = () => {
      if (this.closed || ws !== this.ws) return;
      this.onStatus?.("offline");
      const delay = Math.min(1000 * 2 ** this.retries++, 10000);
      this.timer = setTimeout(() => this.connect(), delay);
    };
    ws.onerror = () => ws.close();
  }

  private send(obj: unknown) {
    const msg = JSON.stringify(obj);
    if (this.ws.readyState === WebSocket.OPEN) this.ws.send(msg);
    else if (!this.closed && this.outbox.length < 20) this.outbox.push(msg);
  }

  sendTask(task: string, opts: TaskOptions & { images?: string[] } = {}) {
    this.send({ type: "task", task, ...opts });
  }

  cancel() { this.send({ type: "cancel" }); }
  sendSteer(text: string) { this.send({ type: "steer", text }); }
  resolveApproval(id: string, allowed: boolean) { this.send({ type: "approval", id, allowed }); }

  close() {
    // No reconnect after an explicit close (a pending retry timer would revive it).
    this.closed = true;
    if (this.timer) clearTimeout(this.timer);
    this.outbox = [];
    this.ws.close();
  }
}

// ── Settings / config ─────────────────────────────────────────────────────────
export async function getFullConfig(): Promise<Record<string, any>> {
  return (await fetch("/config/full")).json();
}

export async function patchConfig(updates: Record<string, any>) {
  const r = await fetch("/config", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ updates }),
  });
  if (!r.ok) {           // e.g. a cap that isn't a number: never shown as "saved"
    const out = await r.json().catch(() => ({}));
    throw new Error(out.error || (typeof out.detail === "string" ? out.detail : "") || `not saved (HTTP ${r.status})`);
  }
}

export async function putSecrets(keys: Record<string, string>) {
  await fetch("/secrets", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ keys }),
  });
}

export async function getTools(): Promise<{ tools: any[]; groups: string[] }> {
  return (await fetch("/tools")).json();
}

export async function getRoles(): Promise<{ roles: Record<string, any> }> {
  return (await fetch("/roles")).json();
}

export async function putRole(name: string, role: Record<string, any>) {
  await fetch(`/roles/${name}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(role),
  });
}

export async function getFacts(): Promise<{ facts: { id: number; content: string }[] }> {
  return (await fetch("/memory/facts")).json();
}

export async function addFact(content: string) {
  await fetch("/memory/facts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
}

export async function deleteFact(id: number) {
  await fetch(`/memory/facts/${id}`, { method: "DELETE" });
}

export async function deleteSkill(name: string) {
  await fetch(`/skills/${name}`, { method: "DELETE" });
}

// ── Persona (SOUL.md) + curated memory (MEMORY.md) ────────────────────────────
export async function getSoul(): Promise<{ content: string }> {
  return (await fetch("/persona/soul")).json();
}
export async function putSoul(content: string) {
  await fetch("/persona/soul", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content }) });
}
export async function getMemoryMd(): Promise<{ content: string }> {
  return (await fetch("/persona/memory")).json();
}
export async function putMemoryMd(content: string) {
  await fetch("/persona/memory", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ content }) });
}
export async function compactMemory(): Promise<{ ok: boolean; content?: string }> {
  return (await fetch("/memory/compact", { method: "POST" })).json();
}
export async function consolidateMemory(): Promise<{ ok: boolean; skills_saved: number; memory: string }> {
  return (await fetch("/memory/consolidate", { method: "POST" })).json();
}

// ── Skill activity history ────────────────────────────────────────────────────
export interface SkillEvent { name: string; action: string; level: string; stars: number; detail: string; created_at: number; }
export async function getSkillHistory(limit = 50): Promise<{ events: SkillEvent[] }> {
  return (await fetch(`/skills/history?limit=${limit}`)).json();
}

// ── Documents / RAG ───────────────────────────────────────────────────────────
export interface DocInfo {
  id: number; source: string; title: string; chunks: number; created_at: number;
  /** Where it came from: pasted, file (a server path), upload (from the browser), training. */
  kind?: "pasted" | "file" | "upload" | "training" | "qa"; size?: number; preview?: string; training_id?: number;
}
export async function getDocs(): Promise<{ documents: DocInfo[] }> {
  return (await fetch("/docs")).json();
}
export async function ingestDocs(body: { path?: string; content?: string; title?: string }): Promise<any> {
  return (await fetch("/docs/ingest", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json();
}
export async function searchDocs(q: string): Promise<{ hits: any[] }> {
  return (await fetch(`/docs/search?q=${encodeURIComponent(q)}`)).json();
}
export async function deleteDoc(id: number) {
  await fetch(`/docs/${id}`, { method: "DELETE" });
}
async function jsonOrError(r: Response): Promise<any> {
  const out = await r.json().catch(() => ({}));
  if (r.ok) return out;
  return { ...out, ok: false, error: out?.error || (typeof out?.detail === "string" ? out.detail : "") || `HTTP ${r.status}` };
}
/** One document's full text, for reading and editing. */
export async function getDoc(id: number): Promise<{ ok: boolean; error?: string; document: DocInfo; text: string; pieces: string[] }> {
  return jsonOrError(await fetch(`/docs/${id}`));
}
/** Save an edited document: checked (no secrets, size) and re-indexed. */
export async function saveDoc(id: number, title: string, content: string): Promise<{ ok: boolean; error?: string; chunks?: number }> {
  return jsonOrError(await fetch(`/docs/${id}`, { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title, content }) }));
}
/** A .txt / .md / .csv (question,answer) / .pdf file from this computer. */
export async function uploadDoc(file: File): Promise<{ ok: boolean; error?: string; chunks?: number; skipped?: number }> {
  const form = new FormData();
  form.append("file", file);
  return jsonOrError(await fetch("/docs/upload", { method: "POST", body: form }));
}

// ── Approved answers (Common questions for every call; a campaign has its own too) ──
export interface QaPair { q: string; a: string }
export async function getCommonQa(): Promise<{ qa: QaPair[]; limits: { pairs: number; question: number; answer: number } }> {
  return (await fetch("/voip/qa")).json();
}
export interface KnowledgeGap { query: string; count: number; last_ts: number }
export async function getKnowledgeGaps(): Promise<{ gaps: KnowledgeGap[] }> {
  return (await fetch("/voip/knowledge-gaps")).json();
}
export const answerKnowledgeGap = (gap: string, q: string, a: string) =>
  postJSON<{ ok: boolean; error?: string; qa?: QaPair[] }>("/voip/qa/add", { gap, q, a });
export const dismissKnowledgeGap = (query: string) =>
  postJSON<{ ok: boolean; error?: string }>("/voip/knowledge-gaps/dismiss", { query });
export async function saveCommonQa(qa: QaPair[]): Promise<{ ok: boolean; error?: string; qa?: QaPair[] }> {
  return jsonOrError(await fetch("/voip/qa", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ qa }) }));
}

// ── Analytics ─────────────────────────────────────────────────────────────────
export interface UsageBucket {
  input_tokens: number; output_tokens: number; cost: number; turns: number;
  day?: string; model?: string;
}
export interface Analytics {
  totals: UsageBucket;
  by_day: UsageBucket[];
  by_model: UsageBucket[];
}
export async function getAnalytics(days = 30): Promise<Analytics> {
  return (await fetch(`/analytics?days=${days}`)).json();
}

// ── Budget / cost guardrails ──────────────────────────────────────────────────
export interface Budget { daily_usd?: number; session_usd?: number; on_exceed?: string; downgrade_model?: string; }
export async function getBudget(): Promise<{ budget: Budget; today_spend: number }> {
  return (await fetch("/budget")).json();
}
export async function setBudget(b: Budget): Promise<{ ok: boolean; budget: Budget }> {
  const r = await fetch("/budget", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) });
  const out = await r.json().catch(() => ({}));
  if (!r.ok || out.ok === false) throw new Error(out.error || `budget not saved (HTTP ${r.status})`);
  return out;
}

// ── Phone calling agent (VoIP) ────────────────────────────────────────────────
export interface CallRow {
  id: number; direction: string; contact_name?: string | null; from_number: string; to_number: string;
  status: string; outcome?: string | null; summary?: string | null; cost: number;
  started_at: number; ended_at?: number | null; test?: number; transport?: string; recording?: string;
  line?: string; via_queue?: number; original_called_number?: string; queue_wait_s?: number | null;
  crm_status?: string; crm_detail?: string; demo?: number;
}
export interface CallTurn { speaker: string; text: string; created_at: number; }
export interface Contact {
  id: number; name: string; phone: string; email: string; timezone: string; status: string;
  notes: string; fields: Record<string, string>;
}
export interface VoipStatus {
  enabled: boolean; public_url: string; has_secret: boolean; contacts: number; calls: number;
  active: LiveCallInfo[]; spend_today?: number; daily_cost_cap?: number;
}
export interface LiveCallInfo {
  call_id: number; number: string; direction: string; transport: string; test: boolean;
  contact_name: string; started: number; paused: boolean; notes: string[]; can_transfer: boolean; via_queue?: boolean;
}
export async function getVoipStatus(): Promise<VoipStatus> { return (await fetch("/voip/status")).json(); }
export async function getCalls(): Promise<{ calls: CallRow[] }> { return (await fetch("/voip/calls")).json(); }
export async function getCall(id: number): Promise<{ call: (CallRow & { turns: CallTurn[] }) | null }> {
  return (await fetch(`/voip/calls/${id}`)).json();
}
// ── CDR report: every AI call, searchable ───────────────────────────────────
export interface CdrRow {
  id: number; direction: string; from_number: string; to_number: string; number: string; name: string;
  status: string; outcome?: string | null; summary?: string | null; cost: number; started_at: number;
  ended_at?: number | null; duration_s: number; answered: boolean; end_reason?: string; job: string;
  campaign_id?: number | null; applicant_id?: number | null; line_label: string; transport?: string;
  line?: string; test?: number; demo?: number; via_queue?: number; crm_status?: string; crm_detail?: string;
  recording: boolean;
}
export interface CdrTotals { calls: number; answered: number; inbound: number; outbound: number; talk_s: number; cost: number }
export interface CdrFilters {
  q?: string; direction?: string; outcome?: string; line?: string; answered?: string; from?: number; to?: number;
  campaign_id?: number; test?: boolean; transcripts?: boolean; sort?: string;
}
function cdrQuery(f: CdrFilters, extra: Record<string, string | number> = {}): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...f, ...extra })) {
    if (v === undefined || v === "" || v === false || v === null) continue;
    p.set(k, v === true ? "1" : String(v));
  }
  return p.toString();
}
export async function getCdr(f: CdrFilters, page = 1, perPage = 50): Promise<{
  ok: boolean; rows: CdrRow[]; total: number; totals: CdrTotals; outcomes: string[]; page: number; per_page: number;
}> {
  return (await fetch(`/voip/cdr?${cdrQuery(f, { page, per_page: perPage })}`)).json();
}
export async function downloadCdrCsv(f: CdrFilters): Promise<void> {
  const r = await fetch(`/voip/cdr.csv?${cdrQuery(f)}`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const name = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "")?.[1] || "xplogent-cdr.csv";
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a");
  a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

export async function getContacts(q = ""): Promise<{ contacts: Contact[]; total: number }> {
  return (await fetch(`/voip/contacts?q=${encodeURIComponent(q)}`)).json();
}
export async function importContactsCsv(csv: string): Promise<{ ok: boolean; imported: number; skipped: number; dnc?: number; error?: string; errors?: string[] }> {
  return (await fetch("/voip/contacts/import", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ csv }) })).json();
}
export async function deleteContact(id: number) { await fetch(`/voip/contacts/${id}`, { method: "DELETE" }); }
export async function addDnc(phone: string) {
  await fetch("/voip/dnc", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ phone }) });
}

// ── Audit log ─────────────────────────────────────────────────────────────────
export interface AuditEntry {
  actor: string; action: string; target: string; risk: string;
  allowed: number | null; detail: string; created_at: number;
}
export async function getAudit(action = "", risk = ""): Promise<{ entries: AuditEntry[] }> {
  const qs = new URLSearchParams();
  if (action) qs.set("action", action);
  if (risk) qs.set("risk", risk);
  return (await fetch(`/audit?${qs.toString()}`)).json();
}

// ── Skills hub ────────────────────────────────────────────────────────────────
export interface SkillPack { name: string; description: string; trigger: string; tools: string[]; path?: string; }
export async function getSkillLibrary(): Promise<{ packs: SkillPack[] }> {
  return (await fetch("/skills/library")).json();
}
export async function installSkill(body: { src?: string; skill_md?: string }): Promise<any> {
  return (await fetch("/skills/install", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json();
}

export async function health(): Promise<boolean> {
  try {
    return (await fetch("/health")).ok;
  } catch {
    return false;
  }
}

// ── Status / health aggregate ─────────────────────────────────────────────────
export interface StatusInfo {
  status: string;
  model: string;
  providers: string[];
  secrets: Record<string, boolean>;
  ollama: { host: string; reachable: boolean; auth?: boolean; error?: string; in_use?: boolean };
  capabilities?: { display: boolean; docker: boolean; git: boolean };
  version?: string;
  revision?: string;
  /** Parts of the status that failed on the server (part → error). */
  errors?: Record<string, string>;
}

async function postJSON<T>(url: string, body: unknown = {}): Promise<T> {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                               body: JSON.stringify(body) });
  const out = await r.json().catch(() => ({}));
  if (r.ok) return out;
  // An HTTP error is never a success: "Stop all" used to report done on a 403. Callers read
  // ``ok`` / ``error``; FastAPI's own errors only carry ``detail``.
  const detail = typeof out?.detail === "string" ? out.detail : "";
  return { ...out, ok: false, error: out?.error || detail || `the server said ${r.status}` } as T;
}

// ── Ollama server (remote, optional bearer token) ─────────────────────────────
export interface OllamaProbe { ok: boolean; models: string[]; error?: string }
export const testOllama = (host: string, token: string, server = "") =>
  postJSON<OllamaProbe>("/providers/ollama/test", { host, token, ...(server ? { server } : {}) });
export interface OllamaServer { name: string; host: string; token_set: boolean; }
export async function listOllamaServers(): Promise<{ servers: OllamaServer[] }> {
  return (await fetch("/providers/ollama/servers")).json();
}
export const saveOllamaServer = (s: { name: string; host: string; token?: string }) =>
  postJSON<{ ok: boolean; error?: string; servers?: OllamaServer[] }>("/providers/ollama/servers", s);
export async function deleteOllamaServer(name: string): Promise<{ ok: boolean; servers?: OllamaServer[]; error?: string; used_by?: string[] }> {
  return (await fetch(`/providers/ollama/servers/${encodeURIComponent(name)}`, { method: "DELETE" })).json();
}
export const saveOllama = (host: string, token: string) =>
  postJSON<{ ok: boolean; host?: string; error?: string }>("/providers/ollama/settings", { host, token });

// ── Backup model (any model; nothing runs locally) ──────────────────────────────
/** The backup model: any provider:model spec (hosted, or on one of your Ollama servers). */
export interface BackupStatus {
  enabled: boolean; model: string; ready: boolean; problem: string; server?: string; models?: string[];
}
export async function getBackupModel(): Promise<BackupStatus> { return (await fetch("/providers/backup")).json(); }
export const saveBackupModel = (u: { enabled?: boolean; model?: string }) =>
  postJSON<Record<string, any>>("/providers/backup", u);
export const testBackupModel = () => postJSON<Record<string, any>>("/providers/backup/test");

// ── Phone agent setup ─────────────────────────────────────────────────────────
export interface CallingHours {
  ok?: boolean; error?: string; status?: string;
  enabled: boolean; timezone: string; now: string; open_now: boolean; reason: string;
  next_allowed: string | null; week: { day: string; name: string; window: string }[];
  bank_holidays: "closed" | "open"; bank_holiday_region: string;
  upcoming_bank_holidays: { date: string; name: string }[]; bank_holidays_fetched_at: number | null;
}
export async function getCallingHours(): Promise<CallingHours> {
  return (await fetch("/voip/hours")).json();
}
export async function saveCallingHours(body: Record<string, any>): Promise<CallingHours> {
  return (await fetch("/voip/hours", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body) })).json();
}
export async function refreshBankHolidays(): Promise<CallingHours> {
  return (await fetch("/voip/hours/refresh", { method: "POST" })).json();
}
export interface AlertRow { at: number; kind: string; text: string; detail: string }
export async function getAlerts(): Promise<{ alerts: AlertRow[]; webhook_set: boolean; min_gap_minutes: number }> {
  return (await fetch("/voip/alerts")).json();
}
export async function testAlert(): Promise<{ ok: boolean; status?: string; error?: string }> {
  return (await fetch("/voip/alerts/test", { method: "POST" })).json();
}
export interface CallbackRow { id: number; call_id: number; phone: string; via: string; at: number; spoken: string;
  status: string; detail: string; next_call_id: number | null; who: "ai" | "recruiter"; name: string; note?: string }
export async function getCallbacks(): Promise<{ callbacks: CallbackRow[] }> {
  return (await fetch("/voip/callbacks")).json();
}
export async function cancelCallback(id: number): Promise<{ ok: boolean }> {
  return (await fetch(`/voip/callbacks/${id}/cancel`, { method: "POST" })).json();
}
export async function callbackDone(id: number): Promise<{ ok: boolean }> {
  return (await fetch(`/voip/callbacks/${id}/done`, { method: "POST" })).json();
}
// ── Campaigns (automatic calling, CRM v2) ─────────────────────────────────────
export interface Campaign {
  id: number; name: string; sale_id: number; sale: Record<string, any>; template: string; line: string;
  enabled: boolean; max_concurrent: number; calls_per_min: number; radius_km: number;
  retry_policy: { max_attempts?: number; gaps_hours?: number[] }; daily_cost_cap: number; per_call_cost_cap: number;
  max_call_seconds: number; consent_basis: "applied" | "registered" | "cold"; cold_signoff: { by?: string; at?: number };
  paused_reason: string; counts: Record<string, number>; spend_today: number; calls_last_minute: number;
  enable_problem: string; source?: "crm" | "upload"; script?: string; transfer_to?: string;
  agent_name?: string; opening?: string; max_sentences?: number; opening_preview?: string; faq?: QaPair[];
}
/** Ring a test number with a campaign's script (a test: no dial lock, not counted, the list unchanged). */
export const testCampaignCall = (id: number, number: string, name: string) =>
  postJSON<{ ok: boolean; error?: string; state?: string; call_id?: number }>(`/voip/campaigns/${id}/test-call`, { number, name });
export interface UploadResult {
  ok: boolean; error?: string; added?: number; requeued?: number; duplicates_skipped?: number; dnc_skipped?: number;
  invalid?: { row: number; reason: string }[]; invalid_total?: number;
}
/** An Excel (.xlsx) or CSV list of Name + Phone for an upload campaign. ``requeue``: numbers
 *  already on the list are called again (never a do-not-call number). */
export async function uploadCampaignList(id: number, file: File, requeue = false): Promise<UploadResult> {
  const form = new FormData();
  form.append("file", file);
  const r = await fetch(`/voip/campaigns/${id}/items/upload${requeue ? "?requeue=1" : ""}`, { method: "POST", body: form });
  try { return await r.json(); } catch { return { ok: false, error: `upload failed (HTTP ${r.status})` }; }
}
export interface CampaignUpload {
  id: number; filename: string; added: number; requeued: number; duplicates: number; invalid: number;
  on_list: number; created_at: number;
}
export const getCampaignUploads = async (id: number): Promise<{ uploads: CampaignUpload[] }> =>
  (await fetch(`/voip/campaigns/${id}/uploads`)).json();
export const deleteCampaignUpload = async (id: number, uploadId: number):
  Promise<{ ok: boolean; error?: string; removed?: number; kept_live?: number }> =>
  jsonOrError(await fetch(`/voip/campaigns/${id}/uploads/${uploadId}`, { method: "DELETE" }));
export const copyCampaign = (id: number) =>
  postJSON<{ ok: boolean; error?: string; campaign?: Campaign }>(`/voip/campaigns/${id}/copy`);
export const deleteCampaign = async (id: number): Promise<{ ok: boolean; error?: string; callbacks_moved?: number }> =>
  jsonOrError(await fetch(`/voip/campaigns/${id}`, { method: "DELETE" }));
export const deleteCampaignItem = async (id: number, itemId: number): Promise<{ ok: boolean; error?: string }> =>
  jsonOrError(await fetch(`/voip/campaigns/${id}/items/${itemId}`, { method: "DELETE" }));
export const clearCampaignItems = async (id: number): Promise<{ ok: boolean; error?: string; removed?: number; kept_live?: number }> =>
  jsonOrError(await fetch(`/voip/campaigns/${id}/items`, { method: "DELETE" }));

// ── Call records: delete, or use one to train the agent ───────────────────────
export const deleteCall = async (id: number): Promise<{ ok: boolean; error?: string }> =>
  jsonOrError(await fetch(`/voip/calls/${id}`, { method: "DELETE" }));
export const deleteCalls = (ids: number[]) =>
  postJSON<{ ok: boolean; error?: string; deleted?: number[]; refused_live?: number[]; kept_unsent?: number[] }>("/voip/calls/delete", { ids });
export const deleteTestCalls = () =>
  postJSON<{ ok: boolean; error?: string; deleted?: number[]; refused_live?: number[]; kept_unsent?: number[] }>("/voip/calls/delete-tests");
export const callToTraining = (id: number) =>
  postJSON<{ ok: boolean; error?: string; item_id?: number }>(`/voip/calls/${id}/training`);
export interface CampaignItem {
  id: number; applicant_id: number; phone: string; name: string; state: string; attempts: number; next_at: number;
  last_outcome: string; last_call_id: number | null; skip_reason: string; updated_at: number; distance_miles?: number;
}
export interface CrmSale { sale_id: number; job_title: string; postcode_district: string; office_name: string;
  unit_name: string; salary: string; position_type: string; cvs_sent: number; cv_limit: number }
export const getCampaigns = async (): Promise<{ campaigns: Campaign[]; stop_all: boolean; agent_on: boolean }> =>
  (await fetch("/voip/campaigns")).json();
export const getCampaign = async (id: number): Promise<{ ok: boolean; campaign: Campaign; items: CampaignItem[] }> =>
  (await fetch(`/voip/campaigns/${id}`)).json();
export const createCampaign = (body: Record<string, any>) =>
  postJSON<{ ok: boolean; error?: string; campaign?: Campaign }>("/voip/campaigns", body);
export const updateCampaign = async (id: number, body: Record<string, any>): Promise<{ ok: boolean; error?: string; campaign?: Campaign }> =>
  (await fetch(`/voip/campaigns/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body) })).json();
export const enableCampaign = (id: number, on: boolean) =>
  postJSON<{ ok: boolean; error?: string; campaign?: Campaign }>(`/voip/campaigns/${id}/enable`, { on });
export const coldSignoff = (id: number, by: string) =>
  postJSON<{ ok: boolean; error?: string }>(`/voip/campaigns/${id}/cold-signoff`, { by, confirm: true });
export const refillCampaign = (id: number) =>
  postJSON<{ ok: boolean; error?: string; added?: number; skipped?: Record<string, number> }>(`/voip/campaigns/${id}/refill`);
export const stopAllCampaigns = (stop: boolean) => postJSON<{ ok: boolean; stop_all: boolean }>("/voip/campaigns/stop-all", { stop });
export const crmSales = (search: string) =>
  postJSON<{ ok: boolean; sales: CrmSale[]; error?: string; reason?: string; fix?: string }>("/voip/crm/sales", { search, limit: 50 });
export const crmQueue = (sale_id: number, radius_km: number) =>
  postJSON<{ ok: boolean; candidates: any[]; skipped: Record<string, number>; error?: string; message?: string;
             reason?: string; fix?: string }>(
    "/voip/crm/queue", { sale_id, radius_km, limit: 50 });

export interface ReadinessItem { id: string; label: string; ok: boolean; detail: string; required: boolean }
export async function getVoipReadiness(): Promise<{ ready: boolean; items: ReadinessItem[] }> {
  return (await fetch("/voip/readiness")).json();
}
export interface CallAgentInfo {
  templates: { name: string; direction: string; fields: string[] }[];
  template: string;
  crm: { enabled: boolean; base_url: string; token_env: string; token_set: boolean;
         deliveries: { ts: number; call_id: number; attempt: number; status: string; detail: string }[];
         /** How the CRM reaches Xplogent (its XPLOGENT_BASE_URL) and whether another machine can. */
         callback?: { url: string; mode: string; warning: string; note: string };
         /** A CRM address that can't work from here (e.g. 127.0.0.1 inside Docker). */
         address_problem?: string };
  knowledge_gaps: { query: string; count: number; last_ts: number }[];
}
export async function getCallAgent(): Promise<CallAgentInfo> {
  return (await fetch("/voip/agent")).json();
}
export interface CrmV2Check { ok: boolean; status: number; ms: number; error: string; api_version?: number;
  open_vacancies_seen: number; reason: string; fix: string }
export const testCrm = () => postJSON<{ ok: boolean; status?: string; detail?: string; error?: string; v2?: CrmV2Check }>("/voip/crm/test");
export const clearSipBusy = (line = "") => postJSON<{ ok: boolean }>("/voip/sip/busy/clear", line ? { line } : {});
export async function getVoices(provider = ""): Promise<{ ok: boolean; voices: { id: string; name: string }[]; error?: string }> {
  return (await fetch(`/voip/speech/voices${provider ? `?provider=${encodeURIComponent(provider)}` : ""}`)).json();
}
export interface CallDebugData {
  ok: boolean; live: boolean; kept: boolean; call: CallRow & Record<string, any>;
  debug: {
    timeline?: { t: number; kind: string; detail: string }[];
    turns?: Record<string, any>[];
    providers?: { stt_fallbacks: number; tts_fallbacks: number };
    line?: string;
    sip?: { messages?: { t: number; dir: string; line: string; peer: string; headers: Record<string, string>; sdp: boolean }[]; dropped?: number };
    rtp?: Record<string, any>;
    telnyx_events?: { t: number; event: string; leg: string; digit?: string }[];
    media?: Record<string, any>;
    guard_blocked?: { text: string; claims: string[] }[];
    errors?: string[];
  };
}
export async function getCallDebug(id: number): Promise<CallDebugData> {
  return (await fetch(`/voip/calls/${id}/debug`)).json();
}
export async function downloadDebugBundle(id: number): Promise<void> {
  const r = await fetch(`/voip/calls/${id}/debug/bundle`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a");
  a.href = url; a.download = `call-${id}-debug.json`; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
export const resendCrm = (id: number) =>
  postJSON<{ ok: boolean; status?: string; detail?: string; error?: string }>(`/voip/calls/${id}/crm/resend`);
// ── Branding, tour, demo mode ─────────────────────────────────────────────────
export interface Branding { company: string; accent: string; logo: boolean; logo_version: number; }
export async function getBranding(): Promise<Branding> {
  return (await fetch("/branding")).json();
}
export const saveBranding = (b: { accent?: string; company?: string }) =>
  postJSON<Branding & { ok: boolean; error?: string }>("/branding", b);
export async function uploadLogo(file: File): Promise<Branding & { ok: boolean; error?: string }> {
  const fd = new FormData();
  fd.append("file", file);
  return (await fetch("/branding/logo", { method: "POST", body: fd })).json();
}
export async function deleteLogo(): Promise<void> {
  await fetch("/branding/logo", { method: "DELETE" });
}
export const setTourDone = (done = true) => postJSON<{ ok: boolean }>("/ui/tour", { done });
export const setDemo = (on: boolean) => postJSON<{ ok: boolean; demo_calls: number }>("/voip/demo", { on });
export const testTelnyx = () => postJSON<Record<string, any>>("/voip/telnyx/test");
export interface SpeechTest {
  ok: boolean; error?: string; sentence?: string; tts_ms?: number; audio_seconds?: number;
  transcript?: string; stt_ms?: number; /** base64 WAV, when asked for with play: true */ wav?: string;
}
/** Speak a test sentence (and hear it back when stt). ``tts`` previews another voice without saving it. */
export const testSpeech = (stt = true, extra: { play?: boolean; text?: string; tts?: Record<string, any> } = {}) =>
  postJSON<SpeechTest & Record<string, any>>("/voip/speech/test", { stt, ...extra });
/** Play a base64 WAV in the browser (the voice previews). */
export function playWav(b64: string): Promise<void> {
  const audio = new Audio(`data:audio/wav;base64,${b64}`);
  return new Promise((resolve, reject) => {
    audio.onended = () => resolve();
    audio.onerror = () => reject(new Error("the browser could not play the sample"));
    audio.play().catch(reject);
  });
}
// ── Deepgram Voice Agent ─────────────────────────────────────────────────────
export interface ThinkModel { provider: string; model: string; name: string }
export async function getVoiceAgentModels(): Promise<{ ok: boolean; models: ThinkModel[] }> {
  return (await fetch("/voip/voice-agent/models")).json();
}
export async function getVoiceAgentVoices(provider = "deepgram"): Promise<{ ok: boolean; voices: { id: string; name: string }[]; error?: string }> {
  return (await fetch(`/voip/voice-agent/voices?provider=${encodeURIComponent(provider)}`)).json();
}
export interface VoiceAgentTest {
  ok: boolean; model?: string; voice?: string; connect_ms?: number; first_audio_ms?: number; reply?: string;
  audio_seconds?: number; error?: string;
}
export const testVoiceAgent = () => postJSON<VoiceAgentTest>("/voip/voice-agent/test");

/** Thrown when the backend answered, but not with a usable status (so it isn't "unreachable"). */
export class StatusError extends Error {}

export async function getStatus(): Promise<StatusInfo> {
  const res = await fetch("/status");
  const text = await res.text();
  if (!res.ok) throw new StatusError(`HTTP ${res.status}: ${text.slice(0, 200) || res.statusText}`);
  try { return JSON.parse(text) as StatusInfo; }
  catch { throw new StatusError(`not JSON: ${text.slice(0, 120)}`); }
}

export async function ollamaPull(model: string): Promise<{ ok: boolean; output?: string; error?: string }> {
  return (await fetch("/providers/ollama/pull", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  })).json();
}

// ── Provider model discovery ──────────────────────────────────────────────────
export async function getProviderModels(name: string): Promise<{ models: string[]; error: string }> {
  return (await fetch(`/providers/${encodeURIComponent(name)}/models`)).json();
}

// ── Models & sessions ─────────────────────────────────────────────────────────
export interface ModelPreset {
  label: string;
  model: string;
  temperature?: number;
  effort?: string;
  thinking?: boolean;
}

export async function getModels(): Promise<{ models: ModelPreset[]; active: string }> {
  return (await fetch("/models")).json();
}

export async function getSessions(): Promise<{ sessions: any[] }> {
  return (await fetch("/sessions")).json();
}

export async function newSession(): Promise<{ id: number }> {
  return (await fetch("/sessions", { method: "POST" })).json();
}

export async function getSessionMessages(id: number): Promise<{ messages: any[] }> {
  return (await fetch(`/sessions/${id}/messages`)).json();
}

export async function deleteSession(id: number) {
  await fetch(`/sessions/${id}`, { method: "DELETE" });
}

export async function undoTurns(id: number, n = 1): Promise<{ ok: boolean; removed: number }> {
  return (await fetch(`/sessions/${id}/undo?n=${n}`, { method: "POST" })).json();
}

export async function renameSession(id: number, title: string) {
  await fetch(`/sessions/${id}`, {
    method: "PATCH", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
}

export async function searchMemory(q: string): Promise<{ facts: string[]; messages: any[] }> {
  return (await fetch(`/memory/search?q=${encodeURIComponent(q)}`)).json();
}

// ── Knowledge export / import + backup ────────────────────────────────────────
export async function exportKnowledge(): Promise<any> {
  return (await fetch("/export/knowledge")).json();
}

export async function importKnowledge(data: any): Promise<any> {
  return (await fetch("/import/knowledge", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  })).json();
}

export async function restoreBackup(file: ArrayBuffer): Promise<any> {
  return (await fetch("/restore", {
    method: "POST", headers: { "Content-Type": "application/gzip" }, body: file,
  })).json();
}

// ── Scheduler ─────────────────────────────────────────────────────────────────
// ── Guide ─────────────────────────────────────────────────────────────────────
export async function getGuidePages(): Promise<{ pages: { slug: string; title: string }[] }> {
  return (await fetch("/guide")).json();
}

export async function getGuidePage(slug: string): Promise<{ content: string }> {
  return (await fetch(`/guide/${slug}`)).json();
}

// ── Phone agent training ─────────────────────────────────────────────────────
export interface TrainingItem {
  id: number; kind: "recording" | "document" | "qa" | "call"; filename: string; size: number;
  status: "queued" | "processing" | "done" | "error"; progress: number; error: string;
  chunks: number; doc_id: number | null; options: { layout?: string }; has_transcript?: boolean;
  transcript?: string; created_at: number;
}
export interface PlaybookJob { status: "idle" | "running" | "done" | "error"; progress: number; draft: string; error: string }
export async function getTraining(): Promise<{ items: TrainingItem[]; busy: boolean }> {
  return (await fetch("/voip/training")).json();
}
export async function getTrainingItem(id: number): Promise<{ item: TrainingItem | null }> {
  return (await fetch(`/voip/training/${id}`)).json();
}
export async function deleteTrainingItem(id: number): Promise<{ ok: boolean; error?: string }> {
  return (await fetch(`/voip/training/${id}`, { method: "DELETE" })).json();
}
export const retryTrainingItem = (id: number, layout?: string) =>
  postJSON<{ ok: boolean; error?: string }>(`/voip/training/${id}/retry`, layout ? { layout } : {});
/** Multipart upload with progress (XHR: fetch can't report upload progress). */
export function uploadTraining(files: File[], layout: string, onProgress: (f: number) => void):
    Promise<{ ok: boolean; added: { id: number; file: string; kind: string }[]; rejected: { file: string; error: string }[] }> {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    files.forEach((f) => form.append("files", f, f.name));
    form.append("layout", layout);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/voip/training/upload");
    const tok = getToken();
    if (tok) xhr.setRequestHeader("Authorization", `Bearer ${tok}`);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      if (xhr.status === 401) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
      try { resolve(JSON.parse(xhr.responseText)); } catch { reject(new Error(`upload failed (HTTP ${xhr.status})`)); }
    };
    xhr.onerror = () => reject(new Error("upload failed: network error"));
    xhr.send(form);
  });
}
export async function getPlaybook(): Promise<{ content: string; job: PlaybookJob }> {
  return (await fetch("/voip/playbook")).json();
}
export async function savePlaybook(content: string): Promise<{ ok: boolean; error?: string }> {
  return (await fetch("/voip/playbook", { method: "PUT", headers: { "Content-Type": "application/json" },
                                          body: JSON.stringify({ content }) })).json();
}
export const buildPlaybook = () => postJSON<{ ok: boolean; job: PlaybookJob }>("/voip/playbook/build");

// ── Live call control, manual + test calls ──────────────────────────────────
export type CallResult = { ok: boolean; error?: string; hours?: boolean; [k: string]: any };
export const hangupCall = (id: number) => postJSON<CallResult>(`/voip/calls/${id}/hangup`);
export const transferCall = (id: number, to = "") => postJSON<CallResult>(`/voip/calls/${id}/transfer`, to ? { to } : {});
export const sayOnCall = (id: number, text: string) => postJSON<CallResult>(`/voip/calls/${id}/say`, { text });
export const instructCall = (id: number, text: string) => postJSON<CallResult>(`/voip/calls/${id}/instruct`, { text });
export const pauseAI = (id: number, paused: boolean) => postJSON<CallResult>(`/voip/calls/${id}/pause-ai`, { paused });
export const dialCall = (b: { number?: string; contact_id?: number; via?: string; test?: boolean; ignore_hours?: boolean }) =>
  postJSON<CallResult>("/voip/dial", b);

// Test calls only ring these (plus PBX test extensions and short internal extensions).
export interface TestNumbers { ok?: boolean; error?: string; numbers: string[]; per_day?: number }
export async function getTestNumbers(): Promise<TestNumbers> { return (await fetch("/voip/test-numbers")).json(); }
export const saveTestNumber = (b: { add?: string; remove?: string }) => postJSON<TestNumbers>("/voip/test-numbers", b);

// ── SIP trunk ────────────────────────────────────────────────────────────────
export interface SipExtensionStatus {
  enabled: boolean; configured: boolean; password_set: boolean; running: boolean; registered: boolean;
  error: string; server?: string; username?: string; local_port?: number; contact_ip?: string; rtp?: string;
  calls?: number; last_error?: string; expires?: number; line?: string;
}
export interface SipStatus {
  telephony: string; configured: boolean; password_set: boolean; running: boolean; registered: boolean;
  error: string; server?: string; username?: string; local_port?: number; contact_ip?: string; rtp?: string;
  calls?: number; last_error?: string; expires?: number;
  extension?: SipExtensionStatus;
}
export async function getSipStatus(): Promise<SipStatus> { return (await fetch("/voip/sip/status")).json(); }
export const saveSip = (b: Record<string, any>) => postJSON<{ ok: boolean; error?: string; status?: SipStatus }>("/voip/sip/settings", b);
export const testSip = () => postJSON<{ ok: boolean; error?: string; note?: string; status: SipStatus }>("/voip/sip/test");
export const saveSipExtension = (b: Record<string, any>) => postJSON<{ ok: boolean; error?: string; status?: SipExtensionStatus }>("/voip/sip/extension/settings", b);
export const testSipExtension = () => postJSON<{ ok: boolean; error?: string; note?: string; status: SipExtensionStatus }>("/voip/sip/extension/test");
export async function detectSipIp(): Promise<{ lan: string; internet: string; note: string }> {
  return (await fetch("/voip/sip/detect-ip")).json();
}

// ── Call recordings ──────────────────────────────────────────────────────────
/** The WAV as a blob URL (an <audio> tag can't send the access token itself). */
export async function getRecordingUrl(callId: number): Promise<string> {
  const r = await fetch(`/voip/calls/${callId}/recording`);
  if (!r.ok) throw new Error("no recording");
  return URL.createObjectURL(await r.blob());
}
export async function deleteRecording(callId: number): Promise<void> {
  await fetch(`/voip/calls/${callId}/recording`, { method: "DELETE" });
}
export const trainOnRecording = (callId: number) =>
  postJSON<{ ok: boolean; error?: string }>(`/voip/calls/${callId}/recording/train`);

// ── model test (the way a call uses the model: system prompt + a tool) ─────────
export interface ModelTest {
  spec: string; ok: boolean; reply?: string; tool_call?: { name: string; arguments: Record<string, any> } | null;
  ms_first?: number; ms_total?: number; code?: string; reason?: string; fix?: string;
  quota?: { free_used?: number; free_limit?: number; free_remaining?: number; is_free_tier?: boolean; limit_remaining?: number | null };
}
export const testModel = (spec = "") => postJSON<ModelTest>("/providers/test-model", { spec });

export const forgetLearnedFacts = (hours = 24) =>
  postJSON<{ ok: boolean; removed: number }>("/memory/facts/forget-learned", { hours });
