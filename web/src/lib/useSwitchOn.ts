import { useState } from "react";
import { testModel } from "../api";
import { useConfirm } from "../ui/confirm";

/** Before the phone agent goes live: one real request to the call model. A saved key can still be
 *  refused, and callers would hear nothing but apologies. Returns true to go ahead. */
export function useSwitchOnCheck(): { checking: boolean; check: () => Promise<boolean> } {
  const [checking, setChecking] = useState(false);
  const confirm = useConfirm();
  const check = async () => {
    setChecking(true);
    try {
      const r = await testModel().catch(() => null);      // our own server: the save will say so
      if (!r || r.ok) return true;
      return await confirm({ title: "The call model isn't answering", confirmLabel: "Switch on anyway",
        body: `${r.reason ?? "It gave no answer."}${r.fix ? `\n\n${r.fix}` : ""}\n\nCallers would only hear an apology until this is fixed.` });
    } finally { setChecking(false); }
  };
  return { checking, check };
}
