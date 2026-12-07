import { useEffect, useState } from "react";
import { CallbackRow, callbackDone, cancelCallback, getCallbacks } from "../api";
import { Badge, Button, Card } from "../ui";
import { useConfirm } from "../ui/confirm";
import { visibleInterval } from "./calls/shared";

type Toaster = (m: string, kind?: any) => void;
const STATUS: Record<string, string> = {
  pending: "booked", dialled: "called back", failed: "call failed", missed: "missed", cancelled: "cancelled",
  replaced: "replaced by a newer time", done: "called",
};

/** Callbacks the agent agreed with callers: the AI places its own at the agreed time; a recruiter's is
 *  for a person to dial by hand (the hand-over list). */
export function CallbacksCard({ toast }: { toast: Toaster }) {
  const [rows, setRows] = useState<CallbackRow[] | null>(null);
  const confirm = useConfirm();
  const load = () => getCallbacks().then((r) => setRows(r.callbacks)).catch(() => {});
  useEffect(() => { load(); return visibleInterval(load, 30000); }, []);
  if (!rows || rows.length === 0) return null;
  const pending = rows.filter((r) => r.status === "pending").length;
  const forPeople = rows.filter((r) => r.status === "pending" && r.who === "recruiter").length;
  return (
    <Card title={<>Callbacks {pending > 0 && <Badge tone="info">{pending} booked</Badge>}
      {forPeople > 0 && <Badge tone="warn">{forPeople} for a recruiter</Badge>}</>}
      description="Times the agent agreed with callers. The AI rings its own callbacks at that time (inside calling hours). A callback for a recruiter is never dialled by the AI: ring it from your own phone, then mark it called.">
      <div className="table-scroll"><table className="data-table">
        <thead><tr><th>When</th><th>Who calls</th><th>Name</th><th>Number</th><th>Agreed as</th><th>Status</th><th><span className="sr-only">Actions</span></th></tr></thead>
        <tbody>{rows.slice(0, 25).map((r) => (
          <tr key={r.id}>
            <td data-label="When" style={{ whiteSpace: "nowrap" }}>{new Date(r.at * 1000).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })}</td>
            <td data-label="Who calls">{r.who === "recruiter"
              ? <Badge tone="warn" title="Ring them yourself: the AI never dials these">recruiter (dial yourself)</Badge>
              : <Badge>AI</Badge>}</td>
            <td data-label="Name">{r.name || <span className="dim">—</span>}
              {r.note && <div className="dim xsmall">{r.note}</div>}</td>
            <td data-label="Number" className="mono">{r.phone}</td><td data-label="Agreed as">{r.spoken}</td>
            <td data-label="Status"><Badge tone={r.status === "pending" ? "info" : r.status === "dialled" || r.status === "done" ? "ok" : "warn"}>{STATUS[r.status] ?? r.status}</Badge>
              {r.detail && <span className="dim xsmall"> {r.detail}</span>}</td>
            <td><span className="row wrap" style={{ gap: 6 }}>
              {r.status === "pending" && r.who === "recruiter" && <Button size="sm" onClick={async () => {
                await callbackDone(r.id); toast("marked as called", "success"); load();
              }}>Mark called</Button>}
              {r.status === "pending" && <Button size="sm" variant="ghost" onClick={async () => {
                if (!(await confirm({ title: "Cancel this callback?", body: `Nobody will call ${r.phone} back for this.`, confirmLabel: "Cancel callback", cancelLabel: "Keep it", danger: true }))) return;
                await cancelCallback(r.id); toast("callback cancelled", "success"); load();
              }}>Cancel</Button>}
            </span></td>
          </tr>))}</tbody>
      </table></div>
    </Card>
  );
}
