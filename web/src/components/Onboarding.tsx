import { useEffect, useRef, useState } from "react";
import { Check, Cpu, KeyRound, Sparkles } from "lucide-react";
import { ModelTest, ollamaPull, patchConfig, putSecrets, saveOllama, testModel, testOllama } from "../api";
import { ModelTestResult } from "./ModelTest";
import { useToast } from "./Toast";

const PROVIDERS = [
  { id: "openai", label: "OpenAI", note: "GPT-4o and o-series", model: "openai:gpt-4o", keyEnv: "OPENAI_API_KEY" },
  { id: "anthropic", label: "Anthropic", note: "Claude via API key", model: "anthropic:claude-sonnet-4-6", keyEnv: "ANTHROPIC_API_KEY" },
  { id: "gemini", label: "Google Gemini", note: "Gemini 3.6 Flash and newer", model: "gemini:gemini-3.6-flash", keyEnv: "GEMINI_API_KEY" },
  { id: "vercel", label: "Vercel AI Gateway", note: "many providers' models, one key", model: "vercel:google/gemini-3.6-flash", keyEnv: "AI_GATEWAY_API_KEY" },
  { id: "openrouter", label: "OpenRouter", note: "200+ models, one key (free ones too)", model: "openrouter:google/gemma-4-31b-it:free", keyEnv: "OPENROUTER_API_KEY" },
  { id: "ollama", label: "Ollama", note: "Your own Ollama server on another machine", model: "ollama:llama3.1", keyEnv: "" },
];

export function Onboarding({ onDone }: { onDone: () => void }) {
  const toast = useToast();
  const [step, setStep] = useState(0);
  const [provider, setProvider] = useState(PROVIDERS[0]);
  const [model, setModel] = useState(PROVIDERS[0].model);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [ollamaUrl, setOllamaUrl] = useState("");
  const [ollamaToken, setOllamaToken] = useState("");

  const [failed, setFailed] = useState<ModelTest | null>(null);
  const box = useRef<HTMLDivElement>(null);
  // Keyboard users start inside the window (and stay there: see onKey), on each step.
  useEffect(() => { box.current?.querySelector<HTMLElement>(step ? "input" : "[aria-pressed=true]")?.focus(); }, [step]);
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key !== "Tab" || !box.current) return;
    const items = Array.from(box.current.querySelectorAll<HTMLElement>("button:not([disabled]), input:not([disabled])"));
    const [a, z] = [items[0], items[items.length - 1]];
    if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
    else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
  };
  const done = () => { localStorage.setItem("xplogent_onboarded", "1"); onDone(); };

  const pick = (p: typeof PROVIDERS[number]) => { setProvider(p); setModel(p.model); };

  const finish = async () => {
    setBusy(true); setFailed(null);
    let downloading = false;
    try {
      if (provider.keyEnv && key.trim()) await putSecrets({ [provider.keyEnv]: key.trim() });
      if (provider.id === "ollama") {
        if (!ollamaUrl.trim()) { toast("Enter your Ollama server's address (no Ollama runs inside Xplogent)", "error"); return; }
        const saved = await saveOllama(ollamaUrl.trim(), ollamaToken.trim());
        if (!saved.ok) { toast(saved.error || "Could not save the Ollama server", "error"); return; }
        const probe = await testOllama(ollamaUrl.trim(), ollamaToken.trim());
        if (!probe.ok) { toast(`Ollama: ${probe.error}`, "error"); return; }
        const name = model.split(":")[1];
        if (!probe.models.some((m) => m === name || m === `${name}:latest`)) {
          toast(`Downloading ${name} on the Ollama server in the background…`, "info");
          downloading = true;
          ollamaPull(name).catch(() => {});
        }
      }
      await patchConfig({ model });
      if (!downloading) {              // a saved key can still be a wrong one: ask the model something
        const res = await testModel(model);
        if (!res.ok) { setFailed(res); return; }
      }
      toast("You're all set!", "success");
      done();
    } catch (e) {
      toast(`Could not save settings${e instanceof Error && e.message ? `: ${e.message}` : ""}`, "error");
    } finally { setBusy(false); }
  };

  return (
    <div className="overlay center">
      <div ref={box} onKeyDown={onKey} className="modal onboard" role="dialog" aria-modal="true" aria-label="Get started">
        <div className="modal-body">
          <div className="steps">
            {[0, 1].map((i) => <div key={i} className={`step-dot ${i <= step ? "on" : ""}`} />)}
          </div>
          {step === 0 ? (
            <>
              <h3><Sparkles size={18} /> Welcome to Xplogent</h3>
              <p className="dim">Pick how you want to power the agent. You can change this any time in Settings.</p>
              <div className="provider-grid" style={{ marginTop: 16 }}>
                {PROVIDERS.map((p) => (
                  <button type="button" key={p.id} className={`opt ${provider.id === p.id ? "sel" : ""}`}
                    aria-pressed={provider.id === p.id} onClick={() => pick(p)}>
                    <b>{p.label}</b>
                    <span className="dim" style={{ display: "block", fontSize: 12, marginTop: 4 }}>{p.note}</span>
                  </button>
                ))}
              </div>
            </>
          ) : (
            <>
              <h3><Cpu size={18} /> {provider.label}</h3>
              <label className="field-l">Model
                <input value={model} onChange={(e) => setModel(e.target.value)} />
              </label>
              {provider.keyEnv ? (
                <label className="field-l"><span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <KeyRound size={14} /> {provider.keyEnv}</span>
                  <input type="password" placeholder="paste your API key" value={key}
                    onChange={(e) => setKey(e.target.value)} />
                </label>
              ) : (
                <>
                  <label className="field-l">Ollama server URL <span className="dim">(the machine running Ollama)</span>
                    <input value={ollamaUrl} placeholder="https://ai.example.com" onChange={(e) => setOllamaUrl(e.target.value)} />
                  </label>
                  <label className="field-l">Bearer token <span className="dim">(only if your server needs one)</span>
                    <input type="password" value={ollamaToken} onChange={(e) => setOllamaToken(e.target.value)} />
                  </label>
                  <p className="dim">We'll check the connection and download <code>{model.split(":")[1]}</code> there if it's missing.</p>
                </>
              )}
              {failed && <div role="alert" style={{ marginTop: 12 }}><ModelTestResult res={failed} /></div>}
            </>
          )}
        </div>
        <div className="modal-actions">
          <button className="btn ghost" onClick={done}>{failed ? "Use it anyway" : "Skip"}</button>
          {step === 1 && <button className="btn" onClick={() => { setStep(0); setFailed(null); }} disabled={busy}>Back</button>}
          {step === 0
            ? <button className="btn primary" onClick={() => setStep(1)}>Continue</button>
            : <button className="btn primary" onClick={finish} disabled={busy}>
                {busy ? "Checking the model…" : <><Check size={16} /> Finish</>}</button>}
        </div>
      </div>
    </div>
  );
}
