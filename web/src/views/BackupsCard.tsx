// Settings → Backups: the nightly copy, the ones on this server, and restoring one.
import { useCallback, useEffect, useState } from "react";
import { DatabaseBackup, Download, RotateCcw } from "lucide-react";
import {
  downloadFile, exportKnowledge, getBackups, importKnowledge, restoreBackup, restoreServerBackup, runBackup, type BackupsInfo,
} from "../api";
import { Badge, Button, Callout, Card, ResultLine } from "../ui";
import { useConfirm } from "../ui/confirm";

const size = (n: number) => (!n ? "none" : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1e3))} KB`);
const when = (t: number) => new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
const KIND = { nightly: "Nightly", backup: "By hand", "before-restore": "Before a restore" };

export function BackupsCard({ docker, flash, reload }: { docker: boolean; flash: (m: string) => void; reload: () => void }) {
  const [info, setInfo] = useState<BackupsInfo | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState("");
  const [restored, setRestored] = useState(false);
  const confirm = useConfirm();

  const load = useCallback(() => getBackups().then((r) => { setInfo(r); setError(""); })
    .catch((e) => setError(e instanceof Error ? e.message : String(e))), []);
  useEffect(() => { load(); }, [load]);

  const during = async (what: string, work: () => Promise<void>) => {
    setBusy(what);
    try { await work(); } catch (e) { flash(`That failed: ${e instanceof Error ? e.message : String(e)}`); }
    setBusy(""); load();
  };
  const sure = () => confirm({
    title: "Restore this backup?", danger: true, confirmLabel: "Restore it",
    body: "Calls, contacts, campaigns, settings and logins go back to how they were then. What's here now is saved first. Campaigns are switched off until you switch them on. Everyone has to sign in again, and Xplogent needs a restart afterwards.",
  });
  const after = (r: { ok: boolean; error?: string }) => { if (r.ok) setRestored(true); else flash(`Restore failed: ${r.error}`); };

  const doExport = async () => {
    const data = await exportKnowledge();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    a.download = "xplogent-knowledge.json";
    a.click();
  };
  const doImport = async (file: File) => {
    const res = await importKnowledge(JSON.parse(await file.text()));
    setMsg(`+${res.facts_added} facts, +${res.skills_added} skills` + (res.warnings?.length ? ` · ⚠ ${res.warnings[0]}` : ""));
    reload();
  };

  const n = info?.nightly;
  return (
    <>
      {restored && <Callout tone="warn" title="Restored: now restart Xplogent">
        <p>On the server, run <code>{docker ? "sudo xplogent-docker restart" : "sudo systemctl restart xplogent"}</code>, then sign in again.</p>
      </Callout>}
      <Card title={<>Nightly backup {n && <Badge tone={!n.enabled || n.last_error ? "bad" : n.last_ok_at ? "ok" : "warn"}>
          {!n.enabled ? "off" : n.last_error ? "failed" : n.last_ok_at ? "working" : "not made yet"}</Badge>}</>}
        description={n?.enabled ? `Every night at ${n.at} (${n.timezone}). Each one is read back and checked, and the newest ${n.keep} are kept.` : undefined}
        actions={<Button variant="primary" icon={DatabaseBackup} loading={busy === "run"} disabled={!!busy}
          onClick={() => during("run", async () => { const r = await runBackup(); flash(r.ok ? `Backup made (${size(r.size ?? 0)})` : `Backup failed: ${r.error}`); })}>Back up now</Button>}>
        {error && <Callout tone="error">Could not load the backups: {error}</Callout>}
        {!!n?.last_ok_at && <ResultLine ok>Last good one: {when(n.last_ok_at)}, {size(n.last_size)}.</ResultLine>}
        {n?.last_error && <ResultLine ok={false}>The last try, {when(n.last_try_at)}, failed: {n.last_error}</ResultLine>}
        {info && <p className="fld-hint mt-3">Not included: call recordings ({size(info.left_out.recordings)}) and uploaded training files ({size(info.left_out.training)}).
          These copies are on the same server, so download one now and then and keep it somewhere else.</p>}
      </Card>

      <Card title="Backups on this server" description="They hold every call, and the nightly ones your API keys too: keep a downloaded one private.">
        <table className="data-table">
          <thead><tr><th>Made</th><th>Kind</th><th>Size</th><th><span className="sr-only">Actions</span></th></tr></thead>
          <tbody>
            {(info?.files ?? []).map((f) => (
              <tr key={f.name}>
                <td data-label="Made">{when(f.at)}</td>
                <td data-label="Kind"><Badge>{KIND[f.kind]}</Badge></td>
                <td data-label="Size" className="dim">{size(f.size)}</td>
                <td><div className="row wrap" style={{ gap: 6 }}>
                  <Button size="sm" icon={Download} loading={busy === `d${f.name}`} disabled={!!busy}
                    onClick={() => during(`d${f.name}`, () => downloadFile(`/backups/${f.name}`, f.name))}>Download</Button>
                  <Button size="sm" icon={RotateCcw} loading={busy === `r${f.name}`} disabled={!!busy} onClick={async () => {
                    if (await sure()) during(`r${f.name}`, async () => after(await restoreServerBackup(f.name)));
                  }}>Restore</Button>
                </div></td>
              </tr>
            ))}
            {info && !info.files.length && <tr><td colSpan={4} className="dim">None yet. The first nightly one is made a minute after the server starts.</td></tr>}
          </tbody>
        </table>
      </Card>

      <Card title="Files" description="A backup made now without your API keys, one from your computer, or just what the assistant learned.">
        <div className="row wrap" style={{ gap: 8 }}>
          <Button loading={busy === "full"} disabled={!!busy}
            onClick={() => during("full", () => downloadFile("/backup", "xplogent-backup.tar.gz"))}>Download without keys</Button>
          <label className="filebtn">Restore from a file
            <input type="file" accept=".gz,.tar.gz,application/gzip" style={{ display: "none" }} onChange={async (e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file && await sure()) during("upload", async () => after(await restoreBackup(await file.arrayBuffer())));
            }} />
          </label>
          <Button onClick={() => during("export", doExport)}>Export skills + memory</Button>
          <label className="filebtn">Import knowledge
            <input type="file" accept="application/json" style={{ display: "none" }}
              onChange={(e) => { const f = e.target.files?.[0]; if (f) during("import", () => doImport(f)); }} />
          </label>
        </div>
        {msg && <p className="ok mt-2">{msg}</p>}
      </Card>
    </>
  );
}
