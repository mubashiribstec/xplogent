# People and backups

## Give each person their own login

Settings → **People**. Until someone has a login, everyone opens the dashboard with the
**shared key** made at install time.

1. Sign in with the shared key, as you do now.
2. Open Settings → People and make **your own login**. It is an admin.
3. **Add a person** for everyone else. Each gets a temporary password, shown once, and
   chooses their own when they first sign in.
4. When everyone is in, press **Switch it off** next to the shared key. You can switch it
   back on there, or on the server.

| | Staff | Admin |
|---|---|---|
| Calls, reports, campaigns, contacts, call training, knowledge | yes | yes |
| Settings, API keys, phone lines, calling hours, audit log | no | yes |
| Chat (it can run commands on the server) | no | yes |
| People and backups | no | yes |

The audit log shows who did what. A sign-in ends after a week unused, or 30 days at most.
Changing a password signs you out on your other devices; switching someone off signs them
out at once. There is always at least one admin.

**Wrong tries.** After 5 wrong passwords for a name, that name waits up to 15 minutes from
that address (30 wrong tries from one address, whatever the names; 50 for one name from
anywhere). After 10 different wrong keys from one address, more wrong keys are refused for
the same time. People already signed in are not affected, and neither is the right shared
key when it is 32 characters or longer, as the installer's is. Restarting Xplogent clears
the counts.

**Forgot the only admin password?** On the server:

```bash
sudo xplogent-docker users reset-password NAME     # prints a temporary one
sudo xplogent-docker users list                    # who has a login
sudo xplogent-docker users shared-key on           # let the shared key in again
```

(Without Docker: `xplogent users …`, as the user Xplogent runs as.)

## The nightly backup

On by default, at 02:30 UK time (the calling-hours time zone). It is caught up when the
server was off, and the first one is made a minute after the first start with this version.
Settings → **Backups** shows the last good one, makes one now, downloads and restores.

- **In it:** the database (calls, transcripts, contacts, campaigns, do-not-call list,
  logins), skills, settings, the call playbook, persona, logo and the encrypted API keys
  with the file that opens them.
- **Not in it:** call recordings and uploaded training files, which can be many GB.
- **Checked:** each file is read back in full, database included, before it counts.
- **Kept:** the newest 14. An old one goes only after a new good one. If the disk is nearly
  full, older ones go sooner, but never the last three.
- **If one fails:** the Backups page says so and an alert is raised (Calls → alerts, and
  your alert webhook if you set one). It tries again every hour.

Change the time or the number in `config.yaml` (Docker: `/data/config.yaml`):

```yaml
backup:
  enabled: true
  at: "02:30"
  keep: 14
```

These copies are **on the same server**. Download one now and then and keep it somewhere
else, privately: it has every call and your API keys.

## Restore

From the dashboard: Settings → Backups → **Restore**, then restart Xplogent. On the server:

```bash
sudo xplogent-docker backups              # what there is
sudo xplogent-docker restore latest       # the newest nightly one, and restarts
sudo xplogent-docker restore FILE         # or a file, also from another server
```

The file is checked first, so a damaged one changes nothing. What is there now is saved as
"Before a restore", so a wrong pick can be undone. Everyone signs in again.

A restore never starts calling people: campaigns are switched off until you check their
lists and switch them on, a callback whose time has passed goes to the recruiter list, and
anyone who opted out after the backup was made stays on the do-not-call list.

An old backup also brings back the logins of that day, so check People afterwards for anyone who has left.
