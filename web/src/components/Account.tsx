import { useState } from "react";
import { LogOut } from "lucide-react";
import { signOut, type Me } from "../api";
import { Badge, Button, Dialog } from "../ui";
import { NewPasswordForm } from "./Login";
import { useToast } from "./Toast";

/** Who is signed in, their password, and Sign out (top bar). */
export function AccountDialog({ me, open, onClose }: { me: Me; open: boolean; onClose: () => void }) {
  const [changing, setChanging] = useState(false);
  const toast = useToast();
  const close = () => { setChanging(false); onClose(); };
  return (
    <Dialog open={open} onClose={close} title="My login"
      actions={<Button icon={LogOut} onClick={() => { signOut().then(() => location.reload()); }}>Sign out</Button>}>
      {me.kind === "user"
        ? <>
            <p><b>{me.name || me.username}</b> <span className="dim">{me.name ? me.username : ""}</span>{" "}
              <Badge>{me.role === "admin" ? "Admin" : "Staff"}</Badge></p>
            {changing
              ? <NewPasswordForm submitLabel="Change password" onCancel={() => setChanging(false)}
                  onDone={() => { setChanging(false); toast("Password changed. You're signed out on other devices.", "success"); }} />
              : <Button onClick={() => setChanging(true)}>Change my password</Button>}
          </>
        : <p>You're signed in with the shared key, so the audit log can't tell who you are. Make your own login under
            Settings, People.</p>}
    </Dialog>
  );
}
