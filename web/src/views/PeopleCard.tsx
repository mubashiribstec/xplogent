// Settings → People: everyone's own login, and the shared key they replace.
import { FormEvent, useCallback, useEffect, useState } from "react";
import { KeyRound, Trash2, UserPlus } from "lucide-react";
import {
  addPerson, changePerson, getPeople, removePerson, resetPersonPassword, setSharedKey, signIn, type MeInfo, type Person,
} from "../api";
import { Badge, Button, Callout, Card, Dialog, Field, SelectField } from "../ui";
import { useConfirm } from "../ui/confirm";

const ROLES = [{ value: "staff", label: "Staff" }, { value: "admin", label: "Admin" }];
const when = (t: number | null) => (t ? new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "never");

export function PeopleCard({ me, flash }: { me: MeInfo; flash: (m: string) => void }) {
  const [people, setPeople] = useState<Person[] | null>(null);
  const [key, setKey] = useState({ set: me.key_set, on: me.shared_key });
  const [error, setError] = useState("");
  const [adding, setAdding] = useState(false);
  const [shown, setShown] = useState<{ username: string; password: string } | null>(null);
  const confirm = useConfirm();

  const load = useCallback(() => getPeople().then((r) => {
    setPeople(r.users); setKey({ set: r.key_set, on: r.shared_key }); setError("");
  }).catch((e) => setError(e instanceof Error ? e.message : String(e))), []);
  useEffect(() => { load(); }, [load]);

  const act = async (work: Promise<{ ok: boolean; error?: string }>, done: string) => {
    const r = await work;
    flash(r.ok ? done : `Could not do that: ${r.error}`);
    load();
    return r.ok;
  };

  if (error) return <Callout tone="error">Could not load the logins: {error}</Callout>;
  if (!people) return <div className="card"><div className="skeleton" style={{ height: 120 }} /></div>;
  if (!people.length) return <FirstLogin />;

  return (
    <>
      <Card title="People" description="Each person signs in with their own name, and the audit log shows who did what."
        actions={<Button variant="primary" icon={UserPlus} onClick={() => setAdding(true)}>Add a person</Button>}>
        <table className="data-table">
          <thead><tr><th>Name</th><th>User name</th><th>Role</th><th>Last sign-in</th><th><span className="sr-only">Actions</span></th></tr></thead>
          <tbody>
            {people.map((p) => {
              const self = p.id === me.user.id;
              return (
                <tr key={p.id}>
                  <td data-label="Name">{p.name || p.username}{self && <span className="dim"> (you)</span>}{" "}
                    {!p.active && <Badge tone="bad">Switched off</Badge>}{p.active && p.must_change && <Badge tone="warn">Temporary password</Badge>}</td>
                  <td data-label="User name" className="mono">{p.username}</td>
                  <td data-label="Role">
                    <select aria-label={`Role of ${p.username}`} value={p.role} disabled={self}
                      onChange={(e) => act(changePerson(p.id, { role: e.target.value }), `${p.username} is now ${e.target.value}`)}>
                      {ROLES.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
                    </select></td>
                  <td data-label="Last sign-in" className="dim">{when(p.last_login_at)}</td>
                  <td>{!self && <div className="row wrap" style={{ gap: 6 }}>
                    <Button size="sm" icon={KeyRound} onClick={async () => {
                      if (!(await confirm({ title: `New password for ${p.username}?`, body: "They are signed out, and get a temporary password to change on their next sign-in.", confirmLabel: "Make one" }))) return;
                      const r = await resetPersonPassword(p.id);
                      if (r.ok && r.password) setShown({ username: p.username, password: r.password }); else flash(`Could not do that: ${r.error}`);
                      load();
                    }}>New password</Button>
                    <Button size="sm" onClick={() => act(changePerson(p.id, { active: !p.active }), p.active ? `${p.username} is signed out and switched off` : `${p.username} can sign in again`)}>
                      {p.active ? "Switch off" : "Switch on"}</Button>
                    <button className="x" aria-label={`Remove ${p.username}`} title="Remove" onClick={async () => {
                      if (await confirm({ title: `Remove ${p.username}?`, body: "They are signed out and their login is gone. What they did stays in the audit log.", confirmLabel: "Remove", danger: true }))
                        act(removePerson(p.id), `${p.username} removed`);
                    }}><Trash2 size={14} /></button>
                  </div>}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        <p className="fld-hint mt-3"><b>Staff</b> use calls, reports, campaigns, contacts, training and knowledge.
          Only an <b>admin</b> can change settings, API keys, phone lines, people and backups, or use Chat, because Chat can run commands on the server.</p>
      </Card>

      {key.set && <Card title={<>Shared key <Badge tone={key.on ? "warn" : "ok"}>{key.on ? "still works" : "switched off"}</Badge></>}
        description={key.on
          ? "Anyone who has the old access key can still open the dashboard as an admin. Switch it off once everyone has their own login."
          : "The old access key no longer opens the dashboard. Commands on the server itself keep working."}
        actions={key.on
          ? <Button disabled={me.user.kind !== "user"} onClick={async () => {
              if (await confirm({ title: "Switch off the shared key?", body: "Everyone signed in with it is signed out now. You can switch it back on here, or on the server with: xplogent-docker users shared-key on", confirmLabel: "Switch it off", danger: true }))
                act(setSharedKey(false), "The shared key is switched off");
            }}>Switch it off</Button>
          : <Button onClick={() => act(setSharedKey(true), "The shared key works again")}>Switch it on</Button>}>
        {key.on && me.user.kind !== "user" && <p className="fld-hint">Sign in with your own admin login first, then you can switch it off.</p>}
      </Card>}

      <AddPerson open={adding} onClose={() => setAdding(false)} onAdded={(p) => { setAdding(false); setShown(p); load(); }} />
      <Dialog open={!!shown} onClose={() => setShown(null)} title="Temporary password"
        actions={<Button variant="primary" onClick={() => setShown(null)}>Done</Button>}>
        <p>Give this to <b>{shown?.username}</b>. It's shown only once, and they choose their own when they sign in.</p>
        <p className="mono" style={{ fontSize: "1.15em", userSelect: "all" }}>{shown?.password}</p>
      </Dialog>
    </>
  );
}

function AddPerson({ open, onClose, onAdded }: {
  open: boolean; onClose: () => void; onAdded: (p: { username: string; password: string }) => void;
}) {
  const [username, setUsername] = useState("");
  const [name, setName] = useState("");
  const [role, setRole] = useState("staff");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true); setError("");
    const r = await addPerson({ username, name, role });
    setBusy(false);
    if (r.ok && r.user && r.password) { onAdded({ username: r.user.username, password: r.password }); setUsername(""); setName(""); setRole("staff"); }
    else setError(r.error || "that didn't work");
  };
  return (
    <Dialog open={open} onClose={onClose} title="Add a person">
      <form onSubmit={submit} style={{ display: "grid", gap: 12 }}>
        <Field label="Name">{(id) => <input id={id} value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Sara Khan" />}</Field>
        <Field label="User name" hint="What they type to sign in.">
          {(id) => <input id={id} value={username} autoCapitalize="none" spellCheck={false} onChange={(e) => setUsername(e.target.value)} placeholder="e.g. sara" />}</Field>
        <SelectField label="Role" value={role} onChange={setRole} options={ROLES} />
        {error && <p className="err mb-0" role="alert">{error}</p>}
        <Button type="submit" variant="primary" loading={busy} disabled={!username.trim()}>Add</Button>
      </form>
    </Dialog>
  );
}

/** Nobody has a login yet (just updated, or a new install): the owner makes their own first. */
function FirstLogin() {
  const [username, setUsername] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (password !== again) { setError("the two passwords are different"); return; }
    setBusy(true); setError("");
    const r = await addPerson({ username, name, role: "admin", password });
    if (!r.ok) { setBusy(false); setError(r.error || "that didn't work"); return; }
    const s = await signIn({ username, password });
    if (s.ok) { location.reload(); return; }
    setBusy(false);
    setError(`your login is made, but signing in failed: ${s.error}`);
  };
  return (
    <Card title="Make your own login" description="Yours comes first and is an admin. Then you add everyone else here. The shared key keeps working until you switch it off.">
      <form onSubmit={submit}>
        <div className="form-grid">
          <Field label="Your name">{(id) => <input id={id} value={name} autoComplete="name" onChange={(e) => setName(e.target.value)} />}</Field>
          <Field label="User name" hint="What you type to sign in.">
            {(id) => <input id={id} value={username} autoComplete="username" autoCapitalize="none" spellCheck={false} onChange={(e) => setUsername(e.target.value)} />}</Field>
          <Field label="Password" hint="At least 10 characters.">
            {(id) => <input id={id} type="password" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} />}</Field>
          <Field label="Password again">
            {(id) => <input id={id} type="password" autoComplete="new-password" value={again} onChange={(e) => setAgain(e.target.value)} />}</Field>
        </div>
        {error && <p className="err mt-2" role="alert">{error}</p>}
        <div className="mt-3"><Button type="submit" variant="primary" loading={busy} disabled={!username.trim() || !password || !again}>Make my login</Button></div>
      </form>
    </Card>
  );
}
