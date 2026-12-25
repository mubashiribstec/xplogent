import { FormEvent, ReactNode, useEffect, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import { changeMyPassword, getSignInMethods, signIn, signOut, type Branding } from "../api";
import { Button, Field } from "../ui";

function LoginFrame({ brand, title, children }: { brand?: Branding | null; title: string; children: ReactNode }) {
  return (
    <div className="overlay center">
      <div className="modal login" role="dialog" aria-modal="true" aria-label={title}>
        <div className="modal-body">
          {brand?.logo
            ? <img src={`/branding/logo?v=${brand.logo_version}`} alt={brand.company || "logo"} style={{ maxHeight: 56, maxWidth: 200, objectFit: "contain" }} />
            : <div className="login-icon"><ShieldCheck size={28} aria-hidden /></div>}
          <h2>{title}</h2>
          {children}
        </div>
      </div>
    </div>
  );
}

// Shown when the server wants a sign-in and this browser has none that works: your own name
// and password, or the shared access key while it is still switched on.
export function Login({ onAuthed, brand }: { onAuthed: () => void; brand?: Branding | null }) {
  const [methods, setMethods] = useState<{ logins: boolean; shared_key: boolean } | null>(null);
  const [withKey, setWithKey] = useState(false);
  const [username, setUsername] = useState("");
  const [secret, setSecret] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => { getSignInMethods().then((m) => { setMethods(m); setWithKey(!m.logins); }); }, []);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy || !secret.trim() || (!withKey && !username.trim())) return;
    setBusy(true); setError("");
    const res = await signIn(withKey ? { key: secret.trim() } : { username: username.trim(), password: secret });
    setBusy(false);
    if (res.ok) { onAuthed(); return; }
    setSecret("");
    setError(res.error || "that didn't work");
  };

  return (
    <LoginFrame brand={brand} title={brand?.company ? `Sign in to ${brand.company}` : "Sign in"}>
      {methods && <form onSubmit={submit} style={{ textAlign: "left", display: "grid", gap: 12, marginTop: 12 }}>
        {withKey
          ? <Field label="Shared access key" hint={methods.logins ? undefined
              : "The key made when Xplogent was installed. On the server, xplogent-docker token shows it."}>
              {(id) => <input id={id} key="key" autoFocus type="password" autoComplete="off" value={secret} onChange={(e) => setSecret(e.target.value)} />}
            </Field>
          : <>
              <Field label="User name">
                {(id) => <input id={id} autoFocus autoComplete="username" autoCapitalize="none" spellCheck={false} value={username}
                  onChange={(e) => setUsername(e.target.value)} />}
              </Field>
              <Field label="Password">
                {(id) => <input id={id} key="password" type="password" autoComplete="current-password" value={secret}
                  onChange={(e) => setSecret(e.target.value)} />}
              </Field>
            </>}
        {error && <p className="err mb-0" role="alert">{error[0].toUpperCase() + error.slice(1)}.</p>}
        <Button type="submit" variant="primary" block loading={busy}>Sign in</Button>
        {methods.logins && methods.shared_key &&
          <Button variant="ghost" size="sm" icon={KeyRound} onClick={() => { setWithKey(!withKey); setSecret(""); setError(""); }}>
            {withKey ? "Use my own login" : "Use the shared key"}</Button>}
        {!withKey && <p className="dim small mb-0">Forgot your password? An admin can give you a new one under Settings, People.</p>}
      </form>}
    </LoginFrame>
  );
}

/** Two boxes for a new password; used on first sign-in and in My login. */
export function NewPasswordForm({ onDone, onCancel, submitLabel }: { onDone: () => void; onCancel?: () => void; submitLabel: string }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (next !== again) { setError("the two new passwords are different"); return; }
    setBusy(true); setError("");
    const res = await changeMyPassword(current, next);
    setBusy(false);
    if (res.ok) onDone(); else setError(res.error || "that didn't work");
  };
  return (
    <form onSubmit={submit} style={{ textAlign: "left", display: "grid", gap: 12, marginTop: 12 }}>
      <Field label="Password you signed in with">
        {(id) => <input id={id} type="password" autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} />}
      </Field>
      <Field label="New password" hint="At least 10 characters.">
        {(id) => <input id={id} type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />}
      </Field>
      <Field label="New password again">
        {(id) => <input id={id} type="password" autoComplete="new-password" value={again} onChange={(e) => setAgain(e.target.value)} />}
      </Field>
      {error && <p className="err mb-0" role="alert">{error[0].toUpperCase() + error.slice(1)}.</p>}
      <div className="row wrap" style={{ gap: 8 }}>
        <Button type="submit" variant="primary" loading={busy} disabled={!current || !next || !again}>{submitLabel}</Button>
        {onCancel && <Button onClick={onCancel}>Cancel</Button>}
      </div>
    </form>
  );
}

/** First sign-in with a temporary password: nothing else opens until it is replaced. */
export function ChoosePassword({ brand, onDone }: { brand?: Branding | null; onDone: () => void }) {
  return (
    <LoginFrame brand={brand} title="Choose your own password">
      <p className="dim">Yours was a temporary one. Pick a password only you know.</p>
      <NewPasswordForm onDone={onDone} submitLabel="Save and continue" onCancel={() => { signOut().then(() => location.reload()); }} />
    </LoginFrame>
  );
}
