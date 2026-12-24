import { useEffect, useRef, useState } from "react";
import { FileUp, Plus, Save, Trash2 } from "lucide-react";
import type { QaPair } from "../api";
import { Button } from "../ui";
import { useToast } from "./Toast";

const MAX_PAIRS = 50;
const MAX_Q = 200;
const MAX_A = 600;

/** Questions people often ask on calls, with the answer to give. Used for the shared Common
 *  questions (every call) and for a campaign's own list. Rows are edited locally, then saved. */
export function QaEditor({ value, onSave, emptyHint }: {
  value: QaPair[]; onSave: (rows: QaPair[]) => Promise<boolean>; emptyHint?: string;
}) {
  const toast = useToast();
  const [rows, setRows] = useState<QaPair[]>(value);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const before = useRef(value);
  useEffect(() => {
    // Saved elsewhere meanwhile (e.g. an answer added from a caller's question): with edits in
    // progress, take in what is new, or saving them would drop it.
    const known = new Set(before.current.map((r) => r.q));
    const added = value.filter((r) => !known.has(r.q));
    before.current = value;
    if (!dirty) setRows(value);
    else if (added.length) setRows((rs) => [...rs, ...added.filter((a) => !rs.some((r) => r.q === a.q))]);
  }, [value, dirty]);

  const edit = (i: number, part: Partial<QaPair>) => {
    setRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...part } : r)));
    setDirty(true);
  };
  const remove = (i: number) => { setRows((rs) => rs.filter((_, j) => j !== i)); setDirty(true); };
  const add = () => { setRows((rs) => [...rs, { q: "", a: "" }]); setDirty(true); };
  const importCsv = async (file: File) => {
    const pairs = parseQaCsv(await file.text());
    if (!pairs.length) {
      toast(/^PK/.test(await file.slice(0, 2).text())
        ? "That is an Excel file: save it as CSV first (two columns: question, answer)."
        : "No questions found. The CSV needs two columns: question, then answer.", "error");
      return;
    }
    const room = Math.max(0, MAX_PAIRS - rows.length);
    setRows((rs) => [...rs, ...pairs].slice(0, MAX_PAIRS)); setDirty(true);
    toast(pairs.length > room ? `Only ${room} of ${pairs.length} added: ${MAX_PAIRS} questions at most. Press Save to keep them.`
      : `${pairs.length} question${pairs.length === 1 ? "" : "s"} added. Press Save to keep them.`, "success");
  };
  const save = async () => {
    setBusy(true);
    const ok = await onSave(rows.filter((r) => r.q.trim() || r.a.trim()));
    setBusy(false);
    if (ok) setDirty(false);
  };
  const half = rows.find((r) => (r.q.trim() && !r.a.trim()) || (!r.q.trim() && r.a.trim()));

  return (
    <div className="qa-editor">
      {rows.length === 0 && <p className="dim small">{emptyHint ?? "No questions yet."}</p>}
      {rows.map((r, i) => (
        <div key={i} className="qa-row">
          <label className="bud"><span className="lbl-sm">Question</span>
            <input value={r.q} maxLength={MAX_Q} placeholder="Do you pay weekly?" onChange={(e) => edit(i, { q: e.target.value })} /></label>
          <label className="bud"><span className="lbl-sm">Answer to give</span>
            <textarea rows={2} value={r.a} maxLength={MAX_A} placeholder="Yes, every Friday."
              onChange={(e) => edit(i, { a: e.target.value })} /></label>
          <button type="button" className="x" aria-label={`Remove question ${i + 1}`} title="Remove" onClick={() => remove(i)}>
            <Trash2 size={14} /></button>
        </div>
      ))}
      <div className="row wrap mt-2" style={{ gap: 8, alignItems: "center" }}>
        <Button icon={Plus} onClick={add} disabled={rows.length >= MAX_PAIRS}>Add a question</Button>
        <label className="btn" style={{ cursor: "pointer" }}><FileUp size={14} /> Import CSV
          <input type="file" accept=".csv,text/csv" hidden onChange={(e) => {
            const f = e.target.files?.[0]; e.target.value = ""; if (f) importCsv(f); }} /></label>
        <Button variant="primary" icon={Save} onClick={save} disabled={!dirty || busy || !!half} loading={busy}>Save</Button>
        <span className="dim xsmall">{rows.length} of {MAX_PAIRS}{dirty ? " · not saved yet" : ""}
          {half ? " · each row needs a question and its answer" : ""}</span>
      </div>
    </div>
  );
}

/** "question,answer" rows (a header row is skipped; quotes are allowed). */
export function parseQaCsv(text: string): QaPair[] {
  const out: QaPair[] = [];
  for (const line of text.replace(/\r\n/g, "\n").split("\n")) {
    const cells = splitCsvLine(line);
    if (cells.length < 2) continue;
    const [q, a] = [cells[0].trim(), cells.slice(1).join(",").trim()];
    if (!q || !a || /^(q|question)$/i.test(q)) continue;
    out.push({ q: q.slice(0, MAX_Q), a: a.slice(0, MAX_A) });
  }
  return out;
}

function splitCsvLine(line: string): string[] {
  const cells: string[] = [];
  let cur = "", quoted = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quoted) {
      if (ch === '"' && line[i + 1] === '"') { cur += '"'; i++; }
      else if (ch === '"') quoted = false;
      else cur += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") { cells.push(cur); cur = ""; }
    else cur += ch;
  }
  cells.push(cur);
  return cells;
}
