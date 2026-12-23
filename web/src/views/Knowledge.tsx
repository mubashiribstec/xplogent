import { useEffect, useMemo, useState } from "react";
import { BookText, FilePlus2, FileUp, HelpCircle, MessageCircleQuestion, Save, Search, Trash2, X } from "lucide-react";
import {
  DocInfo, KnowledgeGap, QaPair, answerKnowledgeGap, deleteDoc, dismissKnowledgeGap, getKnowledgeGaps, getCommonQa, getDoc, getDocs, ingestDocs, saveCommonQa, saveDoc, searchDocs, uploadDoc,
} from "../api";
import { QaEditor } from "../components/QaEditor";
import { useToast } from "../components/Toast";
import { hashParam } from "../lib/router";
import { Badge, Button } from "../ui";
import { useConfirm } from "../ui/confirm";

const KIND: Record<string, string> = {
  pasted: "typed or pasted", file: "file on the server", upload: "uploaded file", training: "from Call training", qa: "Q&A",
};
const size = (n?: number) => (!n ? "—" : n < 1024 ? `${n} chars` : `${(n / 1024).toFixed(1)}k chars`);
const day = (t: number) => new Date(t * 1000).toLocaleDateString();

/** Everything the agent can answer from: see it, edit it, add to it. */
export function Knowledge() {
  const toast = useToast();
  const confirm = useConfirm();
  const [docs, setDocs] = useState<DocInfo[] | null>(null);
  const [filter, setFilter] = useState("");
  const [open, setOpen] = useState<{ id: number | null; title: string; text: string; kind?: string; trainingId?: number } | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [path, setPath] = useState("");
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<any[]>([]);
  const [qa, setQa] = useState<QaPair[]>([]);

  const [gaps, setGaps] = useState<KnowledgeGap[]>([]);
  const loadGaps = () => getKnowledgeGaps().then((r) => setGaps(r.gaps ?? [])).catch(() => {});
  const reload = () => getDocs().then((r) => setDocs(r.documents ?? [])).catch(() => setDocs([]));
  useEffect(() => {
    reload();
    getCommonQa().then((r) => setQa(r.qa ?? [])).catch(() => {});
    loadGaps();
    const wanted = Number(hashParam("doc"));
    if (wanted) show(wanted);
  }, []);

  const shown = useMemo(() => {
    const f = filter.trim().toLowerCase();
    return (docs ?? []).filter((d) => !f || `${d.title} ${d.source} ${d.preview ?? ""}`.toLowerCase().includes(f));
  }, [docs, filter]);

  const leave = async () => !dirty || confirm({ title: "Drop your changes?", body: "The edits to this document are not saved.",
    confirmLabel: "Drop changes", danger: true });
  const show = async (id: number) => {
    if (!(await leave())) return;
    const r = await getDoc(id);
    if (!r.ok) { toast(r.error ?? "could not open it", "error"); return; }
    setOpen({ id, title: r.document.title, text: r.text, kind: r.document.kind, trainingId: r.document.training_id });
    setDirty(false);
  };
  const startNew = async () => {
    if (!(await leave())) return;
    setOpen({ id: null, title: "", text: "" }); setDirty(false);
  };
  const save = async () => {
    if (!open) return;
    if (!open.text.trim()) { toast("write something first", "error"); return; }
    setBusy(true);
    const r = open.id === null
      ? await ingestDocs({ content: open.text, title: open.title.trim() || "Note" })
      : await saveDoc(open.id, open.title.trim(), open.text);
    setBusy(false);
    if (!r.ok) { toast(r.error ?? "not saved", "error"); return; }
    toast(open.id === null ? "added: the agent can answer from it now" : "saved and re-indexed", "success");
    setDirty(false);
    if (open.id === null && r.doc_id) setOpen({ ...open, id: r.doc_id });
    reload();
  };
  const remove = async (d: { id: number; title: string }) => {
    if (!(await confirm({ title: `Delete "${d.title}"?`, body: "The agent stops answering from it. There is no undo.",
      confirmLabel: "Delete", danger: true }))) return;
    await deleteDoc(d.id);
    if (open?.id === d.id) { setOpen(null); setDirty(false); }
    toast("deleted", "success");
    reload();
  };
  const upload = async (files: FileList) => {
    setBusy(true);
    let added = 0;
    for (const f of Array.from(files)) {
      const r = await uploadDoc(f);
      if (r.ok) added += r.skipped ? 0 : 1;
      else toast(`${f.name}: ${r.error ?? "not added"}`, "error");
    }
    setBusy(false);
    if (added) toast(`${added} file${added === 1 ? "" : "s"} added`, "success");
    reload();
  };
  const ingestPath = async () => {
    if (!path.trim()) return;
    setBusy(true);
    const res = await ingestDocs({ path: path.trim() });
    setBusy(false);
    if (res.ok) { toast(`added ${res.ingested?.length ?? 0} file(s), ${res.chunks} chunks`, "success"); setPath(""); reload(); }
    else toast(res.error || "not added", "error");
  };
  const search = async () => { if (q.trim()) setHits((await searchDocs(q)).hits ?? []); };
  const saveQa = async (rows: QaPair[]) => {
    const r = await saveCommonQa(rows);
    if (!r.ok) { toast(r.error ?? "not saved", "error"); return false; }
    setQa(r.qa ?? rows);
    toast("saved: every call uses these answers from now on", "success");
    return true;
  };

  return (
    <div className="pane">
      <div className="pane-wide">
        <div className="page-head"><h1><BookText size={22} /> Knowledge</h1>
          <span className="dim">what the agent answers from, in chat and on calls</span></div>

        {gaps.length > 0 && (
          <div className="card">
            <h3><HelpCircle size={16} /> Callers asked, the agent couldn't answer ({gaps.length})</h3>
            <p className="dim">Nothing in the knowledge base covered these. Write the answer once: it joins the Common
              questions below, and every call uses it from then on.</p>
            {gaps.map((g) => (
              <GapRow key={g.query} gap={g}
                onAnswer={async (question, answer) => {
                  const r = await answerKnowledgeGap(g.query, question, answer);
                  if (!r.ok) { toast(r.error ?? "not saved", "error"); return; }
                  setQa(r.qa ?? []);
                  toast("added to the Common questions: every call uses it from now on", "success");
                  loadGaps();
                }}
                onDismiss={async () => {
                  const r = await dismissKnowledgeGap(g.query);
                  if (!r.ok) { toast(r.error ?? "failed", "error"); return; }
                  loadGaps();
                }} />))}
          </div>)}

        <div className="card">
          <h3><MessageCircleQuestion size={16} /> Common questions</h3>
          <p className="dim">Questions people ask on many calls, with the answer to give. Every call has them in mind (a
            campaign can add its own on its card). The agent answers in this sense, briefly, in its own words.</p>
          <QaEditor value={qa} onSave={saveQa} emptyHint="None yet. Add the questions callers ask most, e.g. “Do you pay weekly?”." />
        </div>

        <div className="card">
          <div className="row wrap" style={{ justifyContent: "space-between", gap: 8, alignItems: "center" }}>
            <h3 className="mb-0">Documents {docs ? `(${docs.length})` : ""}</h3>
            <div className="row wrap" style={{ gap: 8 }}>
              <Button icon={FilePlus2} onClick={startNew}>New document</Button>
              <label className="btn" style={{ cursor: "pointer" }}><FileUp size={14} /> Upload files
                <input type="file" multiple hidden accept=".txt,.md,.markdown,.csv,.pdf,.rst"
                  onChange={(e) => { const f = e.target.files; if (f?.length) upload(f); e.target.value = ""; }} /></label>
            </div>
          </div>
          <p className="dim small">Text, Markdown, PDF, or a CSV of question,answer rows. Click a document to read or edit it:
            saving re-indexes it, and the next call uses the new text.</p>
          {docs && docs.length > 4 && <input className="mt-2" placeholder="filter by title or text…" value={filter}
            onChange={(e) => setFilter(e.target.value)} style={{ width: "100%" }} />}
          {docs === null ? <p className="dim">Loading…</p> : docs.length === 0 ? (
            <div className="empty-state mt-2"><p>Nothing here yet. Add your price list, FAQ or policies: the agent answers only
              from what it knows.</p></div>
          ) : (
            <div className="table-scroll mt-2"><table className="doc-list">
              <thead><tr><th>Title</th><th>From</th><th>Size</th><th>Added</th><th /></tr></thead>
              <tbody>{shown.map((d) => (
                <tr key={d.id} className={open?.id === d.id ? "sel" : ""}>
                  <td><button type="button" className="linkx" onClick={() => show(d.id)}><b>{d.title || "untitled"}</b></button>
                    {d.preview && <div className="dim xsmall preview">{d.preview}</div>}</td>
                  <td><Badge tone={d.kind === "training" ? "info" : undefined}>{KIND[d.kind ?? ""] ?? d.kind ?? "—"}</Badge></td>
                  <td className="dim small">{size(d.size)} · {d.chunks} part{d.chunks === 1 ? "" : "s"}</td>
                  <td className="dim small">{day(d.created_at)}</td>
                  <td><button className="x" aria-label={`Delete ${d.title}`} title="Delete" onClick={() => remove(d)}><Trash2 size={14} /></button></td>
                </tr>))}
              </tbody></table></div>
          )}
        </div>

        {open && (
          <div className="card">
            <div className="row wrap" style={{ justifyContent: "space-between", gap: 8, alignItems: "center" }}>
              <h3 className="mb-0">{open.id === null ? "New document" : "Edit document"}</h3>
              <button className="x" aria-label="Close" onClick={async () => { if (await leave()) { setOpen(null); setDirty(false); } }}><X size={16} /></button>
            </div>
            {open.kind === "training" && <p className="dim small">From Call training. Editing it here changes what the agent
              knows; the original upload stays in <a href="#/training">Call training</a>.</p>}
            <label className="bud mt-2"><span className="lbl-sm">Title</span>
              <input value={open.title} maxLength={200} placeholder="e.g. Pay and shifts"
                onChange={(e) => { setOpen({ ...open, title: e.target.value }); setDirty(true); }} /></label>
            <label className="bud mt-2"><span className="lbl-sm">Text</span>
              <textarea className="md-edit" rows={16} value={open.text} placeholder="Write what the agent should know…"
                onChange={(e) => { setOpen({ ...open, text: e.target.value }); setDirty(true); }} /></label>
            <div className="row wrap mt-2" style={{ gap: 8, alignItems: "center" }}>
              <Button variant="primary" icon={Save} onClick={save} loading={busy} disabled={busy || !dirty}>
                {open.id === null ? "Add to the knowledge base" : "Save and re-index"}</Button>
              {open.id !== null && <Button variant="danger" icon={Trash2} onClick={() => remove({ id: open.id!, title: open.title })}>Delete</Button>}
              <span className="dim xsmall">{open.text.length.toLocaleString()} characters{dirty ? " · not saved yet" : ""}.
                Keys, passwords and tokens are refused.</span>
            </div>
          </div>
        )}

        <div className="card">
          <h3><Search size={16} /> Try a question</h3>
          <p className="dim small">What would the agent find for this? The top passages are what it answers from.</p>
          <div className="row" style={{ gap: 8 }}>
            <input placeholder="e.g. how much is the pay?" value={q}
              onChange={(e) => setQ(e.target.value)} onKeyDown={(e) => e.key === "Enter" && search()} />
            <button className="btn" onClick={search}>Search</button>
          </div>
          {hits.map((h, i) => (
            <div key={i} className="card" style={{ marginTop: 8, padding: 12 }}>
              <div className="badge">{h.source}</div>
              <p style={{ marginTop: 6, whiteSpace: "pre-wrap" }}>{String(h.content).slice(0, 600)}</p>
            </div>
          ))}
        </div>

        <details className="card">
          <summary><b>Add a file or folder from the server</b> <span className="dim small">(advanced)</span></summary>
          <div className="row wrap mt-2" style={{ gap: 8 }}>
            <input placeholder="path to a file or folder on the server…" value={path} onChange={(e) => setPath(e.target.value)} />
            <button className="btn" disabled={busy} onClick={ingestPath}>Add</button>
          </div>
        </details>
      </div>
    </div>
  );
}

/** One question from a call the agent couldn't answer: answer it here, or take it off the list. */
function GapRow({ gap, onAnswer, onDismiss }: {
  gap: KnowledgeGap; onAnswer: (question: string, answer: string) => Promise<void>; onDismiss: () => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [question, setQuestion] = useState(gap.query.slice(0, 200));
  const [answer, setAnswer] = useState("");
  const [busy, setBusy] = useState(false);
  const run = async (what: () => Promise<void>) => { setBusy(true); try { await what(); } finally { setBusy(false); } };
  return (
    <div className="gap-row">
      <div className="row wrap" style={{ justifyContent: "space-between", gap: 8, alignItems: "center" }}>
        <span><b>{gap.query}</b> <span className="dim small">asked {gap.count === 1 ? "once" : `${gap.count} times`}, last on {day(gap.last_ts)}</span></span>
        <span className="row" style={{ gap: 6 }}>
          <Button size="sm" variant={open ? "secondary" : "primary"} aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "Close" : "Add answer"}</Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => run(onDismiss)}>Dismiss</Button>
        </span>
      </div>
      {open && (
        <div className="mt-2">
          <label className="bud"><span className="lbl-sm">Question (tidy it up if you like)</span>
            <input value={question} maxLength={200} onChange={(e) => setQuestion(e.target.value)} /></label>
          <label className="bud mt-2"><span className="lbl-sm">Answer to give</span>
            <textarea rows={2} autoFocus value={answer} maxLength={600} onChange={(e) => setAnswer(e.target.value)} /></label>
          <Button className="mt-2" icon={Save} variant="primary" loading={busy} disabled={busy || !question.trim() || !answer.trim()}
            onClick={() => run(() => onAnswer(question.trim(), answer.trim()))}>Save answer</Button>
        </div>)}
    </div>
  );
}
