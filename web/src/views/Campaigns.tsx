import { useEffect, useRef, useState } from "react";
import { Copy, Download, FlaskConical, ListChecks, Megaphone, PhoneCall, Plus, Save, ShieldCheck, Trash2 } from "lucide-react";
import {
  Campaign, CampaignItem, type CampaignUpload, CrmSale, type QaPair, clearCampaignItems, coldSignoff, copyCampaign, createCampaign,
  crmQueue, crmSales, deleteCampaign, deleteCampaignItem, deleteCampaignUpload, downloadCdrCsv, enableCampaign, getCampaign, getCampaignUploads,
  getCampaigns, getFullConfig, patchConfig, putSecrets, refillCampaign, stopAllCampaigns, testCampaignCall,
  updateCampaign, type UploadResult, uploadCampaignList,
} from "../api";
import { CardBoundary } from "../components/CardBoundary";
import { QaEditor } from "../components/QaEditor";
import { useToast } from "../components/Toast";
import { useSubRoute } from "../lib/router";
import { Badge, Button, Card, EmptyState, PageHeader, Tabs } from "../ui";
import { useConfirm } from "../ui/confirm";
import { TestCall } from "./CallControls";
import { visibleInterval } from "./calls/shared";

/** A cost cap field left: a blank or invalid entry puts the saved value back (it would
 *  otherwise save as 0, which means "no cap"). */
function capBlur(el: HTMLInputElement, current: number, save: (v: number) => void) {
  const raw = el.value.trim();
  const v = Number(raw);
  if (raw === "" || !Number.isFinite(v) || v < 0) { el.value = String(current ?? 0); return; }
  if (v !== current) save(v);
}

type Toaster = (m: string, k?: any) => void;
const STATE: Record<string, string> = {
  queued: "waiting", dialling: "ringing", in_call: "on a call", retry_wait: "try again later", done: "done",
  skipped: "skipped", failed: "failed",
};
const OUTCOME: Record<string, string> = {
  interested: "interested", callback: "callback", recruiter_callback: "recruiter callback",
  not_interested: "not interested", no_job: "not looking", do_not_call: "do not call", voicemail: "voicemail",
  no_answer: "no answer", busy: "busy", number_unobtainable: "bad number", wrong_person: "wrong person",
  abandoned: "hung up", screen_incomplete: "screen unfinished", interrupted: "cut off", transferred: "put through",
};
const COUNTERS: [string, string][] = [
  ["queued", "waiting"], ["retry_wait", "to try again"], ["dialling", "ringing"], ["in_call", "on a call"],
  ["outcome:transferred", "put through"], ["outcome:interested", "interested"], ["outcome:recruiter_callback", "recruiter callback"],
  ["outcome:callback", "callback"], ["outcome:not_interested", "not interested"], ["outcome:voicemail", "voicemail"],
  ["outcome:no_answer", "no answer"], ["skipped", "skipped"], ["done", "done"],
];
const when = (t: number) => (t ? new Date(t * 1000).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "");

/** The owner's example: a Kingsbury nurses outreach script with its objection branches. */
export const EXAMPLE_SCRIPT = `Hi [Name], my name is [Your Name], calling from Kingsbury Personnel Recruitment. I hope you're doing well today.
(If they ask who we are: we are a recruitment company and we recruit nurses for a number of healthcare settings across the UK.)
I'm calling because I just came across your CV online and I wanted to check whether you're currently open to options?

1. If they say "I'm not looking for a job":
"Absolutely, I completely understand. I'm not calling to suggest that you need to leave your current position. I just wanted to check whether you'd be open to hearing about something if it was potentially better suited to you."

2. If they say "I'm happy where I am":
"That's good to hear. Just out of curiosity, if something came up with better pay, a better location or more suitable shifts, would you ever consider looking?"`;
export const EXAMPLE_OPENING = "Good morning/afternoon, may I speak with [Candidate Name] please?";
const PLACEHOLDERS = "[Candidate Name] = their full name · [Name] = first name · [Your Name] = the agent's name (always said as the AI assistant) · Good morning/afternoon = the right time of day";

type Sub = "list" | "new" | "test" | "tps";
const SUBS = ["list", "new", "test", "tps"] as const;

/** Automatic calling: an uploaded list (no CRM) or a CRM vacancy's candidates, with hard limits. */
export function Campaigns() {
  const toast = useToast();
  const confirm = useConfirm();
  const [sub, setSub] = useSubRoute<Sub>("campaigns", SUBS, "list");
  const [testId, setTestId] = useState<number | null>(null);
  const [data, setData] = useState<{ campaigns: Campaign[]; stop_all: boolean; agent_on: boolean } | null>(null);
  const load = () => getCampaigns().then(setData).catch(() => {});
  useEffect(() => { load(); return visibleInterval(load, 5000); }, []);
  if (!data) return <div className="pane"><div className="pane-wide"><div className="card"><div className="skeleton" style={{ height: 120 }} /></div></div></div>;
  const on = data.campaigns.filter((c) => c.enabled).length;
  const tabs = [
    { id: "list" as Sub, label: "Campaigns", icon: ListChecks, badge: on ? <Badge tone="ok">{on} on</Badge> : undefined },
    { id: "new" as Sub, label: "New campaign", icon: Plus },
    { id: "test" as Sub, label: "Test a campaign", icon: FlaskConical },
    { id: "tps" as Sub, label: "TPS screening", icon: ShieldCheck },
  ];
  return (
    <div className="pane">
      <div className="pane-wide">
        <PageHeader icon={Megaphone} title="Campaigns"
          description="Calls a list of people for you inside the calling hours: an uploaded Excel / CSV list (no CRM), or a CRM vacancy's candidates."
          actions={<>
            <Badge tone={data.agent_on ? "ok" : "bad"}>{data.agent_on ? "Phone agent on" : "Phone agent off"}</Badge>
            <Button variant={data.stop_all ? "secondary" : "danger"} onClick={async () => {
              if (!data.stop_all && !(await confirm({ title: "Stop every campaign?", body: "Calls in progress finish; nothing new is dialled.", confirmLabel: "Stop all", danger: true }))) return;
              await stopAllCampaigns(!data.stop_all); toast(data.stop_all ? "campaigns may dial again" : "all campaigns stopped",
                data.stop_all ? "success" : "error"); load();
            }}>{data.stop_all ? "Resume campaigns" : "Stop all"}</Button>
          </>} />
        {data.stop_all && <div className="warn-banner">Stop all is on: no campaign dials until you resume.</div>}
        {!data.agent_on && <div className="warn-banner">The phone agent is off (Calls → Go live): campaigns don't dial. Tests still work.</div>}
        <Tabs<Sub> label="Campaign sections" value={sub} onChange={setSub} tabs={tabs} />
        {sub === "list" && (data.campaigns.length === 0
          ? <Card><EmptyState icon={Megaphone} title="No campaigns yet"
              actions={<Button variant="primary" icon={Plus} onClick={() => setSub("new")}>New campaign</Button>}>
              Upload a list of names and numbers, write the script, test it here, then switch it on.</EmptyState></Card>
          : data.campaigns.map((c) => (
            <CardBoundary key={c.id} name={c.name}>
              <CampaignCard c={c} onChange={load} toast={toast} onTest={() => { setTestId(c.id); setSub("test"); }} />
            </CardBoundary>)))}
        {sub === "new" && <CardBoundary name="New campaign"><NewCampaign onMade={() => { load(); setSub("list"); }} toast={toast} /></CardBoundary>}
        {sub === "test" && <CardBoundary name="Test a campaign">
          <TestCampaign campaigns={data.campaigns} initial={testId} toast={toast} onChange={load} /></CardBoundary>}
        {sub === "tps" && <CardBoundary name="TPS screening"><TpsCard toast={toast} /></CardBoundary>}
      </div>
    </div>
  );
}

function NewCampaign({ onMade, toast }: { onMade: () => void; toast: Toaster }) {
  const [kind, setKind] = useState<"crm" | "upload">("upload");
  return (
    <Card title="New campaign" description="Where do the people come from?">
      <div className="row wrap" role="radiogroup" aria-label="Where the people come from" style={{ gap: 8, marginBottom: 12 }}>
        <button type="button" role="radio" aria-checked={kind === "upload"} className={`btn sm ${kind === "upload" ? "primary" : ""}`}
          onClick={() => setKind("upload")}>Upload a list (Excel / CSV)</button>
        <button type="button" role="radio" aria-checked={kind === "crm"} className={`btn sm ${kind === "crm" ? "primary" : ""}`}
          onClick={() => setKind("crm")}>From a CRM vacancy</button>
      </div>
      {kind === "upload" ? <NewUploadCampaign onMade={onMade} toast={toast} /> : <NewCrmCampaign onMade={onMade} toast={toast} />}
    </Card>
  );
}

function NewUploadCampaign({ onMade, toast }: { onMade: () => void; toast: Toaster }) {
  const [f, setF] = useState({ name: "", line: "extension", consent_basis: "applied", transfer_to: "", agent_name: "",
    opening: EXAMPLE_OPENING, script: "" });
  const set = (u: Partial<typeof f>) => setF({ ...f, ...u });
  return (
    <div>
      <p className="dim small mt-0">Xplogent runs this one by itself, with no CRM: it rings each person on your list, follows
        your script with short replies, answers questions about the company from the knowledge base, puts interested people
        through to the number below, and books a callback for a recruiter when asked. It never states job details or pay.</p>
      <div className="row wrap" style={{ gap: 10, alignItems: "flex-end" }}>
        <label className="bud"><span className="lbl-sm">Campaign name</span>
          <input value={f.name} onChange={(e) => set({ name: e.target.value })} placeholder="Nurses outreach · December" style={{ width: 220 }} /></label>
        <label className="bud"><span className="lbl-sm">Agent's name ([Your Name])</span>
          <input value={f.agent_name} onChange={(e) => set({ agent_name: e.target.value })} placeholder="Emma" style={{ width: 140 }} /></label>
        <label className="bud"><span className="lbl-sm">Line</span>
          <select value={f.line} onChange={(e) => set({ line: e.target.value })}>
            <option value="extension">PBX extension</option><option value="sip">SIP trunk</option><option value="telnyx">Telnyx</option>
          </select></label>
        <label className="bud"><span className="lbl-sm">Put interested people through to</span>
          <input value={f.transfer_to} onChange={(e) => set({ transfer_to: e.target.value })} placeholder="201 (extension) or 600 (queue)"
            style={{ width: 200 }} /></label>
        <label className="bud"><span className="lbl-sm">Why we may call them</span>
          <select value={f.consent_basis} onChange={(e) => set({ consent_basis: e.target.value })} style={{ minWidth: 240 }}>
            <option value="applied">they applied for this kind of role</option>
            <option value="registered">they registered with us</option>
            <option value="cold">cold (no prior contact)</option></select></label>
      </div>
      <ScriptFields opening={f.opening} script={f.script} onOpening={(v) => set({ opening: v })} onScript={(v) => set({ script: v })} />
      <button className="btn primary mt-2" disabled={!f.name.trim() || !f.transfer_to.trim()} onClick={async () => {
        const r = await createCampaign({ source: "upload", ...f, script: f.script.trim() || EXAMPLE_SCRIPT });
        if (!r.ok) { toast(r.error ?? "could not create", "error"); return; }
        toast("campaign created (off): upload your list, test it, then switch it on", "success");
        onMade();
      }}>Create campaign (starts off)</button>
    </div>
  );
}

/** The opening line and the script, with the placeholders explained and the example one click away. */
function ScriptFields({ opening, script, onOpening, onScript, commit }: {
  opening: string; script: string; onOpening: (v: string) => void; onScript: (v: string) => void;
  commit?: boolean;   // edit in place (save on blur) instead of a controlled form
}) {
  return (
    <div className="mt-2">
      <label className="bud" style={{ display: "block" }}><span className="lbl-sm">Opening line (who you ask for; the AI disclosure is
        added after the greeting if it isn't in it)</span>
        {commit
          ? <input defaultValue={opening} maxLength={300} style={{ width: "100%" }} onBlur={(e) => onOpening(e.target.value)} />
          : <input value={opening} maxLength={300} style={{ width: "100%" }} onChange={(e) => onOpening(e.target.value)} />}</label>
      <label className="bud mt-2" style={{ display: "block" }}>
        <span className="lbl-sm row wrap" style={{ justifyContent: "space-between", gap: 8 }}>
          <span>Script (after they answer: what to say, what to ask, and how to answer what people usually say)</span>
          {!commit && <button type="button" className="linkx" onClick={() => onScript(EXAMPLE_SCRIPT)}>Use the example (Kingsbury nurses)</button>}
        </span>
        {commit
          ? <textarea key={script.length} rows={9} defaultValue={script} maxLength={2000} style={{ width: "100%" }} onBlur={(e) => onScript(e.target.value)} />
          : <textarea rows={9} value={script} maxLength={2000} placeholder={EXAMPLE_SCRIPT} style={{ width: "100%" }} onChange={(e) => onScript(e.target.value)} />}
      </label>
      <p className="dim xsmall mt-0">{PLACEHOLDERS}. Write the branches as "If they say …: …": the agent follows them, keeps
        each reply to one or two sentences, and if someone else answers it asks their name and talks to them instead (never
        about the candidate).</p>
    </div>
  );
}

function NewCrmCampaign({ onMade, toast }: { onMade: () => void; toast: Toaster }) {
  const [search, setSearch] = useState("");
  const [sales, setSales] = useState<CrmSale[] | null>(null);
  const [problem, setProblem] = useState("");
  const [pick, setPick] = useState<CrmSale | null>(null);
  const [radius, setRadius] = useState(15);
  const [preview, setPreview] = useState<{ n: number; skipped: Record<string, number>; error?: string } | null>(null);
  const find = async () => {
    const r = await crmSales(search);
    setProblem(r.ok ? "" : `${r.reason ?? r.error} ${r.fix ?? ""}`); setSales(r.sales ?? []);
  };
  const choose = async (s: CrmSale) => {
    setPick(s); setPreview(null);
    const q = await crmQueue(s.sale_id, radius);
    setPreview({ n: q.candidates?.length ?? 0, skipped: q.skipped ?? {},
                 error: q.ok ? "" : q.reason ? `${q.reason} ${q.fix ?? ""}` : (q.message || q.error) });
  };
  return (
    <div>
      <div className="row wrap" style={{ gap: 8, alignItems: "flex-end" }}>
        <label className="bud"><span className="lbl-sm">Find an open vacancy in the CRM</span>
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="care leeds"
            onKeyDown={(e) => e.key === "Enter" && find()} style={{ width: 240 }} /></label>
        <button className="btn sm" onClick={find}>Search</button>
        <label className="bud"><span className="lbl-sm">Radius (km)</span>
          <input type="number" min={1} max={80} value={radius} onChange={(e) => setRadius(Number(e.target.value) || 15)}
            style={{ width: 70 }} /></label>
      </div>
      {problem && <p className="warn">{problem}</p>}
      {sales && sales.length === 0 && !problem && <p className="dim">No open vacancies match.</p>}
      {sales && sales.length > 0 && (
        <div className="table-scroll"><table className="data-table mt-2">
          <thead><tr><th></th><th>Vacancy</th><th>Area</th><th>Pay</th><th>CVs sent</th></tr></thead>
          <tbody>{sales.map((s) => (
            <tr key={s.sale_id} onClick={() => choose(s)} style={{ cursor: "pointer" }}>
              <td><input type="radio" readOnly checked={pick?.sale_id === s.sale_id} /></td>
              <td>{s.job_title} <span className="dim">· {s.unit_name || s.office_name}</span></td>
              <td>{s.postcode_district}</td><td>{s.salary}</td><td>{s.cvs_sent} / {s.cv_limit}</td>
            </tr>))}</tbody>
        </table></div>)}
      {pick && preview && (
        <div className="mt-2">
          {preview.error ? <p className="warn">{preview.error}</p> : <p>
            <b>{preview.n}</b> candidates to call within {radius} km
            {Object.entries(preview.skipped).filter(([, n]) => n > 0).length > 0 && <span className="dim"> · not called: {
              Object.entries(preview.skipped).filter(([, n]) => n > 0).map(([k, n]) => `${n} ${k.replace(/_/g, " ")}`).join(", ")}</span>}
          </p>}
          <button className="btn" disabled={!!preview.error} onClick={async () => {
            const r = await createCampaign({ sale_id: pick.sale_id, sale: pick, radius_km: radius,
              name: `${pick.job_title} · ${pick.postcode_district}` });
            if (!r.ok) { toast(r.error ?? "could not create", "error"); return; }
            toast("campaign created (off): check its settings, then switch it on", "success");
            setPick(null); setSales(null); onMade();
          }}>Create campaign (starts off)</button>
        </div>)}
    </div>
  );
}

function CampaignCard({ c, onChange, toast, onTest }: { c: Campaign; onChange: () => void; toast: Toaster; onTest: () => void }) {
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<CampaignItem[] | null>(null);
  const [signer, setSigner] = useState("");
  const [who, setWho] = useState("");
  const loadItems = () => getCampaign(c.id).then((r) => setItems(r.items)).catch(() => {});
  useEffect(() => { if (open) loadItems(); }, [open, c.counts]);
  const save = async (body: Record<string, any>) => {
    const r = await updateCampaign(c.id, body);
    if (!r.ok) toast(r.error ?? "could not save", "error"); else { toast("saved", "success"); onChange(); }
  };
  const toggle = async () => {
    const r = await enableCampaign(c.id, !c.enabled);
    if (!r.ok) toast(r.error ?? "could not switch on", "error");
    else toast(c.enabled ? "campaign off" : "campaign on: it dials inside the calling hours", "success");
    onChange();
  };
  const n = c.counts ?? {};
  const upload = c.source === "upload";
  return (
    <Card title={<>{c.name} <Badge tone={upload ? "info" : undefined}>{upload ? "uploaded list · no CRM" : "CRM vacancy"}</Badge></>}
      description={<>
        {c.enabled ? <span className="ok">● On</span> : <span className="dim">● Off</span>}
        {c.paused_reason && <span className="warn"> · paused: {c.paused_reason}</span>}
        {!c.enabled && c.enable_problem && <span className="dim"> · to switch on: {c.enable_problem}</span>}
        <span className="dim"> · spent today ${c.spend_today.toFixed(2)}{c.daily_cost_cap ? ` of $${c.daily_cost_cap.toFixed(2)}` : ""}
          {c.sale?.salary ? ` · ${c.sale.salary}` : ""}</span></>}
      actions={<>
        <Button icon={FlaskConical} onClick={onTest}>Test</Button>
        <Button icon={Copy} title="A new campaign with the same script, answers and settings" onClick={async () => {
          const r = await copyCampaign(c.id);
          toast(r.ok ? `"${r.campaign?.name}" created: switched off, with an empty list` : r.error ?? "could not copy", r.ok ? "success" : "error");
          onChange();
        }}>Copy</Button>
        <Button icon={Trash2} disabled={c.enabled} title={c.enabled ? "Switch it off first" : "Delete this campaign"} onClick={async () => {
          if (!(await confirm({ title: `Delete "${c.name}"?`, body: "The campaign, its script and its list are deleted. Its calls stay in the CDR Report, and anyone promised a call back goes on the callback list for a person. There is no undo.", confirmLabel: "Delete", danger: true }))) return;
          const r = await deleteCampaign(c.id);
          toast(r.ok ? `deleted${r.callbacks_moved ? ` · ${r.callbacks_moved} promised callback(s) moved to the callback list` : ""}` : r.error ?? "could not delete", r.ok ? "success" : "error");
          onChange();
        }}>Delete</Button>
        <Button variant={c.enabled ? "secondary" : "primary"} onClick={toggle}
          title={!c.enabled && c.enable_problem ? c.enable_problem : ""}>{c.enabled ? "Switch off" : "Switch on"}</Button>
      </>}>
      <div className="row wrap" style={{ gap: 6 }}>
        {COUNTERS.filter(([k]) => n[k]).map(([k, label]) => <span key={k} className="badge">{n[k]} {label}</span>)}
        {Object.keys(n).length === 0 && <span className="dim">{upload ? "No one yet: upload a list below."
          : "No candidates yet: switch it on, or Refill now."}</span>}
      </div>

      {Object.keys(n).some((k) => k.startsWith("outcome:")) && (
        <div className="row wrap mt-2" style={{ gap: 14, alignItems: "center" }}>
          <Button size="sm" icon={Download} onClick={() => downloadCdrCsv({ campaign_id: c.id })
            .catch(() => toast("the download failed", "error"))}>Download results</Button>
          <a href={`#/cdr?campaign=${c.id}`} className="small">See its calls in the CDR Report</a>
        </div>)}

      {upload && (
        <section className="mt-3">
          <h4 className="mb-0">Script</h4>
          <div className="row wrap" style={{ gap: 10, marginTop: 8, alignItems: "flex-end" }}>
            <label className="bud"><span className="lbl-sm">Agent's name ([Your Name])</span>
              <input defaultValue={c.agent_name ?? ""} placeholder="Emma" style={{ width: 140 }}
                onBlur={(e) => e.target.value.trim() !== (c.agent_name ?? "") && save({ agent_name: e.target.value.trim() })} /></label>
            <label className="bud"><span className="lbl-sm">Put interested people through to</span>
              <input defaultValue={c.transfer_to ?? ""} placeholder="201 or 600" style={{ width: 160 }}
                onBlur={(e) => e.target.value.trim() !== (c.transfer_to ?? "") && save({ transfer_to: e.target.value.trim() })} /></label>
            <label className="bud"><span className="lbl-sm">Most sentences per call (0 = no cap)</span>
              <input type="number" min={0} max={30} defaultValue={c.max_sentences ?? 0} style={{ width: 80 }}
                onBlur={(e) => Number(e.target.value) !== (c.max_sentences ?? 0) && save({ max_sentences: Number(e.target.value) })} /></label>
          </div>
          <ScriptFields commit opening={c.opening || EXAMPLE_OPENING} script={c.script ?? ""}
            onOpening={(v) => v.trim() !== (c.opening ?? "") && save({ opening: v.trim() })}
            onScript={(v) => v.trim() !== (c.script ?? "") && save({ script: v.trim() })} />
          {!c.script && <button type="button" className="btn sm" onClick={() => save({ script: EXAMPLE_SCRIPT, opening: c.opening || EXAMPLE_OPENING })}>
            Use the example script (Kingsbury nurses)</button>}
          {c.opening_preview && <p className="small mt-2"><span className="dim">The first thing they hear (for "Sarah Khan", now):</span>{" "}
            <i>"{c.opening_preview}"</i></p>}
        </section>)}

      {!upload && (
        <section className="mt-3">
          <h4 className="mb-0">Opening line</h4>
          <OpeningField c={c} save={save} />
        </section>)}

      <section className="mt-3">
        <h4 className="mb-0">Questions and answers</h4>
        <p className="dim xsmall mt-0">What people often ask on this campaign's calls, with the answer to give. Added to the
          Common questions (Knowledge page); these come first.</p>
        <QaEditor value={c.faq ?? []} onSave={(rows) => saveFaq(c.id, rows, toast, onChange)}
          emptyHint="None yet for this campaign." />
      </section>

      {upload && (
        <section className="mt-3">
          <h4 className="mb-0">List</h4>
          <UploadBox c={c} onChange={onChange} toast={toast} />
        </section>)}

      <section className="mt-3">
        <h4 className="mb-0">Calling</h4>
        <div className="row wrap" style={{ gap: 10, marginTop: 8 }}>
          <label className="bud"><span className="lbl-sm">Line</span>
            <select value={c.line} onChange={(e) => save({ line: e.target.value })}>
              <option value="telnyx">Telnyx</option><option value="sip">SIP trunk</option><option value="extension">PBX extension</option>
            </select></label>
          <label className="bud"><span className="lbl-sm">Calls at once</span>
            <input type="number" min={1} max={20} defaultValue={c.max_concurrent} style={{ width: 60 }}
              onBlur={(e) => Number(e.target.value) !== c.max_concurrent && save({ max_concurrent: Number(e.target.value) })} /></label>
          <label className="bud"><span className="lbl-sm">New calls / minute</span>
            <input type="number" min={1} max={60} defaultValue={c.calls_per_min} style={{ width: 60 }}
              onBlur={(e) => Number(e.target.value) !== c.calls_per_min && save({ calls_per_min: Number(e.target.value) })} /></label>
          {!upload && <label className="bud"><span className="lbl-sm">Radius (km)</span>
            <input type="number" min={1} max={80} defaultValue={c.radius_km} style={{ width: 60 }}
              onBlur={(e) => Number(e.target.value) !== c.radius_km && save({ radius_km: Number(e.target.value) })} /></label>}
          <label className="bud"><span className="lbl-sm">Tries per person{upload ? " (2 a day at most)" : ""}</span>
            <input type="number" min={1} max={5} defaultValue={c.retry_policy?.max_attempts ?? 3} style={{ width: 60 }}
              onBlur={(e) => save({ retry_policy: { ...c.retry_policy, max_attempts: Number(e.target.value) } })} /></label>
          <label className="bud"><span className="lbl-sm">Daily cap ($)</span>
            <input type="number" min={0} step={1} defaultValue={c.daily_cost_cap} style={{ width: 70 }}
              onBlur={(e) => capBlur(e.target, c.daily_cost_cap, (v) => save({ daily_cost_cap: v }))} /></label>
          <label className="bud"><span className="lbl-sm">Cap per call ($)</span>
            <input type="number" min={0} step={0.05} defaultValue={c.per_call_cost_cap} style={{ width: 70 }}
              onBlur={(e) => capBlur(e.target, c.per_call_cost_cap, (v) => save({ per_call_cost_cap: v }))} /></label>
          <label className="bud"><span className="lbl-sm">Why we may call them</span>
            <select value={c.consent_basis} onChange={(e) => save({ consent_basis: e.target.value })} style={{ minWidth: 250 }}>
              <option value="applied">they applied for this kind of role</option>
              <option value="registered">they registered with us</option>
              <option value="cold">cold (no prior contact)</option></select></label>
        </div>
      </section>
      {c.consent_basis === "cold" && !c.cold_signoff?.by && (
        <div className="warn-banner mt-2">
          Cold calling needs every number screened against TPS/CTPS and a lawful basis for the call. An admin must
          confirm that before this campaign can run.
          <div className="row" style={{ gap: 6, marginTop: 6 }}>
            <input placeholder="Your name" value={signer} onChange={(e) => setSigner(e.target.value)} />
            <button className="btn sm" disabled={!signer.trim()} onClick={async () => {
              if (!(await confirm({ title: "Sign off cold calling?", body: "You confirm cold calling for this campaign is lawful and TPS screening is in place. This is recorded in the audit log.", confirmLabel: "I confirm" }))) return;
              const r = await coldSignoff(c.id, signer); toast(r.ok ? "signed off (audited)" : r.error ?? "failed", r.ok ? "success" : "error");
              onChange();
            }}>I confirm</button>
          </div>
        </div>)}
      {c.consent_basis === "cold" && c.cold_signoff?.by && <p className="dim small">
        Cold calling signed off by {c.cold_signoff.by}{c.cold_signoff.at ? ` on ${new Date(c.cold_signoff.at * 1000).toLocaleDateString()}` : ""}.</p>}

      <div className="row" style={{ gap: 8, marginTop: 12 }}>
        <button className="btn ghost sm" onClick={() => setOpen(!open)}>{open ? "Hide people" : "Show people"}</button>
        {!upload && <button className="btn ghost sm" onClick={async () => {
          const r = await refillCampaign(c.id);
          toast(r.ok ? `${r.added} new candidate(s) from the CRM` : r.error ?? "CRM not reachable", r.ok ? "success" : "error");
          onChange();
        }}>Refill now</button>}
      </div>
      {open && items && (
        <div className="row wrap mt-2" style={{ gap: 8, alignItems: "center" }}>
          <input placeholder="find a name or number…" value={who} onChange={(e) => setWho(e.target.value)} style={{ maxWidth: 260 }} />
          <span className="dim small">{items.length} on the list{items.length >= 200 ? " (the latest 200 shown)" : ""}</span>
          {items.length > 0 && <Button variant="danger" icon={Trash2} onClick={async () => {
            if (!(await confirm({ title: `Clear the list of "${c.name}"?`, body: "Everyone on it is removed, and the upload history with them. Anyone being called right now stays. Call records are kept (delete those in the CDR Report). There is no undo.", confirmLabel: "Clear list", danger: true }))) return;
            const r = await clearCampaignItems(c.id);
            toast(r.ok ? `${r.removed} removed${r.kept_live ? ` · ${r.kept_live} in a call kept` : ""}` : r.error ?? "failed", r.ok ? "success" : "error");
            loadItems(); onChange();
          }}>Clear list</Button>}
        </div>)}
      {open && items && (
        <div className="table-scroll"><table className="data-table mt-2">
          <thead><tr><th>Person</th><th>Number</th>{!upload && <th>Miles</th>}<th>Status</th><th>Tries</th><th>Result</th><th>Next try</th><th>Call</th><th /></tr></thead>
          <tbody>{items.filter((it) => !who.trim() || `${it.name} ${it.phone}`.toLowerCase().includes(who.trim().toLowerCase())).map((it) => (
            <tr key={it.id}>
              <td data-label="Person">{it.name || (it.applicant_id ? `#${it.applicant_id}` : "—")}</td>
              <td data-label="Number" className="mono">{it.phone}</td>
              {!upload && <td data-label="Miles">{it.distance_miles ?? ""}</td>}
              <td data-label="Status">{STATE[it.state] ?? it.state}{it.skip_reason && <span className="dim small"> · {it.skip_reason}</span>}</td>
              <td data-label="Tries">{it.attempts}</td><td data-label="Result">{OUTCOME[it.last_outcome] ?? it.last_outcome}</td>
              <td data-label="Next try">{it.state === "retry_wait" ? when(it.next_at) : ""}</td>
              <td data-label="Call">{it.last_call_id ? <span className="mono dim">#{it.last_call_id}</span> : ""}</td>
              <td><button className="x" aria-label={`Remove ${it.name || it.phone}`} title="Remove from the list"
                disabled={it.state === "dialling" || it.state === "in_call"} onClick={async () => {
                  if (!(await confirm({ title: `Remove ${it.name || it.phone} from the list?`, body: "They won't be called by this campaign (unless uploaded again). Call records are kept.", confirmLabel: "Remove", danger: true }))) return;
                  const r = await deleteCampaignItem(c.id, it.id);
                  toast(r.ok ? "removed" : r.error ?? "failed", r.ok ? "success" : "error");
                  loadItems(); onChange();
                }}><Trash2 size={14} /></button></td>
            </tr>))}</tbody>
        </table></div>)}
    </Card>
  );
}

/** Try a campaign before it rings anyone: in the browser (you answer as the person), or on your
 *  own test phone. Tests use no dial lock, aren't counted and never change the list. */
function TestCampaign({ campaigns, initial, toast, onChange }: {
  campaigns: Campaign[]; initial: number | null; toast: Toaster; onChange: () => void;
}) {
  const [id, setId] = useState<number | null>(initial ?? campaigns[0]?.id ?? null);
  const [person, setPerson] = useState("Sarah Khan");
  const [number, setNumber] = useState("");
  const [busy, setBusy] = useState(false);
  const c = campaigns.find((x) => x.id === id) ?? null;
  if (campaigns.length === 0) return <Card><EmptyState icon={FlaskConical} title="Nothing to test yet">
    Create a campaign first (New campaign).</EmptyState></Card>;
  return (
    <div className="stack">
      <Card title="Test a campaign" description="Hear the campaign exactly as the people on the list will: the same opening line, script, knowledge base and transfer. A test uses no dial lock, isn't counted, doesn't touch anyone on the list, and isn't limited to two calls a day.">
        <div className="row wrap" style={{ gap: 10, alignItems: "flex-end" }}>
          <label className="bud"><span className="lbl-sm">Campaign</span>
            <select value={id ?? ""} onChange={(e) => setId(Number(e.target.value))} style={{ minWidth: 240 }}>
              {campaigns.map((x) => <option key={x.id} value={x.id}>{x.name}{x.source === "upload" ? "" : " (CRM)"}</option>)}
            </select></label>
          <label className="bud"><span className="lbl-sm">You play (the person on the list)</span>
            <input value={person} onChange={(e) => setPerson(e.target.value)} style={{ width: 200 }} /></label>
        </div>
      </Card>
      {c && <Card title="What the agent says" description="Change the opening line, script and answers here and test again straight away: the next test (and every real call) uses them.">
        {c.source === "upload" ? (
          <ScriptFields key={c.id} commit opening={c.opening || EXAMPLE_OPENING}
            script={c.script ?? ""}
            onOpening={(v) => v.trim() !== (c.opening ?? "") && saveCampaign(c.id, { opening: v.trim() }, toast, onChange)}
            onScript={(v) => v.trim() !== (c.script ?? "") && saveCampaign(c.id, { script: v.trim() }, toast, onChange)} />
        ) : <OpeningField key={c.id} c={c} save={(b) => saveCampaign(c.id, b, toast, onChange)} />}
        {c.opening_preview && <p className="small mt-2"><span className="dim">The first thing they hear:</span> <i>"{c.opening_preview}"</i></p>}
        {c.source === "upload" && !c.script && <p className="warn small">No script yet: write one above, or use the example on the campaign's card.</p>}
        <h4 className="mt-3 mb-0">Questions and answers</h4>
        <QaEditor value={c.faq ?? []} onSave={(rows) => saveFaq(c.id, rows, toast, onChange)} emptyHint="None yet for this campaign." />
      </Card>}
      {c && <TestCall key={c.id} campaign={{ id: c.id, person: person.trim() || "Sarah Khan" }} />}
      {c && (
        <Card title="Call my phone with this campaign"
          description={`Rings one of your saved test numbers (Calls → Setup → Test numbers) on the campaign's line (${c.line}), as a test. Answer as ${person.trim() || "the person"}.`}>
          <div className="row wrap" style={{ gap: 8, alignItems: "flex-end" }}>
            <label className="bud"><span className="lbl-sm">Your test number</span>
              <input value={number} onChange={(e) => setNumber(e.target.value)} placeholder="+44 7700 900123 or 201" style={{ width: 220 }} /></label>
            <Button variant="primary" icon={PhoneCall} loading={busy} disabled={!number.trim()} onClick={async () => {
              setBusy(true);
              try {
                const r = await testCampaignCall(c.id, number.trim(), person.trim());
                toast(r.ok ? "ringing your phone: answer as the person on the list" : r.error ?? "could not call", r.ok ? "success" : "error");
              } finally { setBusy(false); }
            }}>Call my phone</Button>
          </div>
        </Card>)}
    </div>
  );
}

/** Upload an Excel / CSV list of Name + Phone into an upload campaign, and show what happened. */
function UploadBox({ c, onChange, toast }: { c: Campaign; onChange: () => void; toast: Toaster }) {
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<UploadResult | null>(null);
  const [again, setAgain] = useState(false);
  const [sent, setSent] = useState(0);
  const send = async (file: File) => {
    setBusy(true);
    try {
      const r = await uploadCampaignList(c.id, file, again);
      setRes(r);
      setSent((n) => n + 1);
      if (r.ok) { toast(`${r.added} added${r.requeued ? `, ${r.requeued} to call again` : ""}`, "success"); onChange(); }
      else toast(r.error ?? "upload failed", "error");
    } finally {
      setBusy(false);
      if (input.current) input.current.value = "";
    }
  };
  return (
    <div className="mt-2">
      <div className="row wrap" style={{ gap: 8, alignItems: "center" }}>
        <input ref={input} type="file" accept=".xlsx,.csv,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
          aria-label="Excel or CSV list" disabled={busy} onChange={(e) => { const f = e.target.files?.[0]; if (f) send(f); }} />
        <span className="dim small">Columns <b>Name</b> and <b>Phone</b> (or Number); other columns are kept as notes.
          UK numbers like 07700 900123 are fine. Up to 10,000 rows, 5 MB.</span>
      </div>
      <label className="row mt-2" style={{ gap: 6, alignItems: "center" }}>
        <input type="checkbox" checked={again} onChange={(e) => setAgain(e.target.checked)} />
        <span className="small">Call numbers already on this list again <span className="dim">(they start fresh; never a
          do-not-call number). Handy for testing with your own extension.</span></span></label>
      {busy && <p className="dim small">Reading the file…</p>}
      {res && (res.ok ? (
        <div className="small mt-2">
          <span className="ok">{res.added} added</span>
          {!!res.requeued && <span className="ok"> · {res.requeued} to be called again</span>}
          {!!res.duplicates_skipped && <span className="dim"> · {res.duplicates_skipped} already on the list, skipped
            {again ? "" : " (tick “Call numbers already on this list again” to call them again)"}</span>}
          {!!res.dnc_skipped && <span className="warn"> · {res.dnc_skipped} on the do-not-call list, not called</span>}
          {!!res.invalid_total && <span className="warn"> · {res.invalid_total} row(s) with a bad number</span>}
          {!!res.invalid?.length && (
            <details className="mt-2"><summary>Rows not added</summary>
              <ul className="list">{res.invalid.map((x) => <li key={x.row}>row {x.row}: {x.reason}</li>)}</ul>
              {res.invalid_total! > res.invalid.length && <p className="dim xsmall">…and {res.invalid_total! - res.invalid.length} more.</p>}
            </details>)}
        </div>) : <p className="warn small mt-2">{res.error}</p>)}
      <UploadHistory c={c} refresh={sent} onChange={onChange} toast={toast} />
    </div>
  );
}

/** Where TPS / CTPS screening is configured (needed for cold campaigns, optional otherwise). */
export function TpsCard({ toast }: { toast: Toaster }) {
  const [cfg, setCfg] = useState<{ tps: Record<string, any>; keySet: boolean } | null>(null);
  const load = () => getFullConfig().then((c) => setCfg({ tps: c.voip?.tps ?? {}, keySet: !!c.secrets?.XPLOGENT_TPS_API_KEY }))
    .catch(() => {});
  useEffect(() => { load(); }, []);
  if (!cfg) return null;
  const save = async (tps: Record<string, any>) => {
    try { await patchConfig({ voip: { tps } }); toast("saved", "success"); }
    catch (e) { toast(`Could not save: ${errText(e)}`, "error"); }
    load();                                     // show what is actually stored
  };
  return (
    <div className="card">
      <h3>TPS screening</h3>
      <p className="explain">Numbers registered with the Telephone Preference Service (or CTPS for businesses) must not get
        unsolicited calls. Cold campaigns are always screened; switch on "screen every campaign" to screen the others too.
        Results are kept for {cfg.tps.cache_days ?? 28} days. If the service can't answer, the number is not dialled.</p>
      <div className="row wrap" style={{ gap: 10, alignItems: "flex-end" }}>
        <label className="bud"><span className="lbl-sm">Screening service address</span>
          <input defaultValue={cfg.tps.url ?? ""} placeholder="https://your-tps-service/check" style={{ width: 280 }}
            onBlur={(e) => {
              const v = e.target.value.trim();
              if (v === (cfg.tps.url ?? "")) return;
              if (v && !/^https?:\/\//.test(v)) { toast("the address must start with https://", "error"); return; }
              save({ url: v });
            }} /></label>
        <label className="bud"><span className="lbl-sm">API key {cfg.keySet ? <span className="secret-state set">saved</span> : <span className="secret-state unset">not set</span>}</span>
          <input type="password" autoComplete="off" placeholder={cfg.keySet ? "•••••• (paste to replace)" : "the service's key"}
            onBlur={async (e) => {
              const v = e.target.value.trim();
              if (!v) return;
              await putSecrets({ XPLOGENT_TPS_API_KEY: v }); e.target.value = ""; toast("TPS key saved", "success"); load();
            }} /></label>
        <label className="bud"><span className="lbl-sm">Screen every campaign</span>
          <select value={cfg.tps.enabled ? "on" : "off"} onChange={(e) => save({ enabled: e.target.value === "on" })}>
            <option value="off">cold campaigns only</option><option value="on">every campaign</option></select></label>
      </div>
      <p className="dim small">The service gets <span className="mono">POST {"{"}"numbers": [...]{"}"}</span> with
        the key as a bearer token and answers <span className="mono">{"{"}"results": {"{"}"+447…": {"{"}"tps": false, "ctps": false{"}"}{"}"}{"}"}</span>.
        See docs/voip.md for wiring a provider with another format.</p>
    </div>
  );
}

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

async function saveCampaign(id: number, body: Record<string, any>, toast: Toaster, onChange: () => void): Promise<boolean> {
  const r = await updateCampaign(id, body);
  if (!r.ok) { toast(r.error ?? "could not save", "error"); return false; }
  toast("saved: the next call uses it", "success");
  onChange();
  return true;
}

const saveFaq = (id: number, faq: QaPair[], toast: Toaster, onChange: () => void) => saveCampaign(id, { faq }, toast, onChange);

/** A CRM campaign's own first line (blank: the identity line from Calls → Setup). */
function OpeningField({ c, save }: { c: Campaign; save: (body: Record<string, any>) => unknown }) {
  const [text, setText] = useState(c.opening ?? "");
  const [agent, setAgent] = useState(c.agent_name ?? "");
  const changed = text.trim() !== (c.opening ?? "") || agent.trim() !== (c.agent_name ?? "");
  return (
    <div className="mt-2">
      <div className="row wrap" style={{ gap: 10, alignItems: "flex-end" }}>
        <label className="bud" style={{ flex: "3 1 320px" }}><span className="lbl-sm">Opening line (blank: the identity line from Calls → Setup)</span>
          <input value={text} maxLength={300} placeholder={EXAMPLE_OPENING} onChange={(e) => setText(e.target.value)} /></label>
        <label className="bud" style={{ flex: "1 1 140px" }}><span className="lbl-sm">Agent's name</span>
          <input value={agent} maxLength={40} placeholder="Emma" onChange={(e) => setAgent(e.target.value)} /></label>
        <Button icon={Save} disabled={!changed} onClick={() => save({ opening: text.trim(), agent_name: agent.trim() })}>Save</Button>
      </div>
      <p className="dim xsmall mt-0">{PLACEHOLDERS}. The AI disclosure is added if the line doesn't say it.</p>
    </div>
  );
}

/** Everything uploaded to a campaign: when, what it added, and a way to take it back out. */
function UploadHistory({ c, refresh, onChange, toast }: { c: Campaign; refresh: number; onChange: () => void; toast: Toaster }) {
  const confirm = useConfirm();
  const [rows, setRows] = useState<CampaignUpload[] | null>(null);
  const load = () => getCampaignUploads(c.id).then((r) => setRows(r.uploads ?? [])).catch(() => setRows([]));
  useEffect(() => { load(); }, [c.id, refresh, c.counts]);
  if (!rows || rows.length === 0) return null;
  return (
    <details className="mt-2" open={rows.length <= 3}>
      <summary><b>Uploads ({rows.length})</b></summary>
      <div className="table-scroll"><table className="data-table mt-2">
        <thead><tr><th>File</th><th>When</th><th>Added</th><th>Called again</th><th>Skipped</th><th>Bad rows</th><th>Still on the list</th><th /></tr></thead>
        <tbody>{rows.map((u) => (
          <tr key={u.id}>
            <td data-label="File">{u.filename}</td>
            <td data-label="When">{new Date(u.created_at * 1000).toLocaleString()}</td>
            <td data-label="Added">{u.added}</td><td data-label="Called again">{u.requeued}</td>
            <td data-label="Skipped">{u.duplicates}</td><td data-label="Bad rows">{u.invalid}</td>
            <td data-label="Still on the list">{u.on_list}</td>
            <td><button className="x" aria-label={`Delete upload ${u.filename}`} title="Delete this upload and its people" onClick={async () => {
              if (!(await confirm({ title: `Delete the upload "${u.filename}"?`, body: `The ${u.on_list} people it put on the list are removed (anyone being called right now stays). Call records are kept. There is no undo.`, confirmLabel: "Delete upload", danger: true }))) return;
              const r = await deleteCampaignUpload(c.id, u.id);
              toast(r.ok ? `${r.removed} removed${r.kept_live ? ` · ${r.kept_live} in a call kept` : ""}` : r.error ?? "failed", r.ok ? "success" : "error");
              load(); onChange();
            }}><Trash2 size={14} /></button></td>
          </tr>))}</tbody>
      </table></div>
    </details>
  );
}

