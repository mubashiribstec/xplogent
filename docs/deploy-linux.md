# Deploying Xplogent on a Linux server

Three supported ways. All of them **refuse to run without an access token**.

| | One command (Docker) | Docker Compose by hand | systemd on the host |
|---|---|---|---|
| Best for | most people | custom setups, existing Docker hosts | no Docker |
| Command | `curl … get.sh \| sudo bash` | `docker compose up -d` | `sudo ./deploy/install-server.sh` |
| HTTPS | built in (Caddy) or no-domain mode | same | add Caddy yourself |
| Data | Docker volume `xplogent_xplogent-data` | same | `/var/lib/xplogent` |
| Update | `xplogent-docker update` | `docker compose pull && docker compose up -d` | `git pull && sudo ./deploy/install-server.sh` |

## Before you start

- A Linux server (x86_64 or arm64; Debian/Ubuntu tested) with at least 2 GB RAM. No language
  model runs on it: Xplogent uses hosted models (OpenAI, Anthropic, Gemini, OpenRouter, ...)
  or your own Ollama server on another machine, so a small CPU-only server is enough.
- **With a domain (recommended for anything reachable from the internet):** a DNS **A record**
  for your hostname (for example `agent.example.com`) pointing at the server, and ports
  **80 and 443** open. Caddy uses them to get the HTTPS certificate.
- **Without a domain:** Xplogent serves plain HTTP on port 8765, either only on the server itself
  (reach it through an SSH tunnel: `ssh -L 8765:127.0.0.1:8765 you@server`) or on your LAN.
  Don't expose no-domain mode to the internet.
- For the phone agent: the carrier needs a public `https://` address, so use a domain.

## Option 1: one command (Docker)

```bash
curl -fsSL https://raw.githubusercontent.com/mubashiribstec/xplogent/main/get.sh | sudo bash
```

The installer:

1. installs Docker Engine + the Compose plugin if they are missing (official get.docker.com script);
2. downloads only the deploy files into `/opt/xplogent-docker` (no git, no build);
3. asks: **domain** (empty = no-domain mode, then whether to allow your LAN), **local voices**
   for the phone agent, **model** and its **API key** (optional; can be set later in Settings);
4. writes `/opt/xplogent-docker/deploy/docker/.env` (readable by root only) with a random
   access token, pulls the prebuilt image `ghcr.io/mubashiribstec/xplogent`, starts it and waits
   until it is healthy;
5. prints the address and the token, and installs the `xplogent-docker` command.

Running it again updates the install and keeps your settings and token
(`--reconfigure` asks the questions again).

Without questions (scripts, cloud-init):

```bash
curl -fsSL https://raw.githubusercontent.com/mubashiribstec/xplogent/main/get.sh \
  | sudo OPENAI_API_KEY=sk-... bash -s -- --yes --domain agent.example.com --model openai:gpt-4o-mini
# no domain, reachable on the LAN, a free OpenRouter model:
curl -fsSL https://raw.githubusercontent.com/mubashiribstec/xplogent/main/get.sh \
  | sudo OPENROUTER_API_KEY=sk-or-... bash -s -- --yes --mode local --lan --model openrouter:nvidia/nemotron-3-ultra-550b-a55b:free
```

Options: `--mode https|local`, `--domain NAME`, `--lan`, `--model SPEC`, `--speech` /
`--no-speech`, `--reconfigure`, `--dir PATH`, `--ref BRANCH_OR_TAG`, `--no-docker-install`,
`--dry-run`.

**Ollama is no longer part of the install** (it took disk space and CPU on the server). An
older install that ran it is tidied up by `xplogent-docker update` (or re-running the
installer): the Ollama container and its downloaded models are removed. Use a hosted model, or
your own Ollama server on another machine (see "Your own Ollama server" below); the backup
model is set in Settings → Backup model.

### Managing it: `xplogent-docker`

| Command | What it does |
|---|---|
| `xplogent-docker status` | containers, health, address |
| `xplogent-docker logs [-f] [service]` | logs (default service: xplogent) |
| `xplogent-docker update` | backup, refresh the deploy files, pull the new image, restart (rolls the files back if the pull fails) |
| `xplogent-docker backup` | consistent backup incl. encrypted API keys into `/opt/xplogent-docker/backups` (newest 10 kept) |
| `xplogent-docker backups` | list the backups, and how the last nightly one went |
| `xplogent-docker restore FILE \| latest` | restore a backup, or the newest nightly one (checked first; the current data is saved, then replaced) |
| `xplogent-docker users …` | people's logins: `list`, `add NAME [--admin]`, `reset-password NAME`, `remove NAME`, `shared-key on\|off` |
| `xplogent-docker token [--rotate]` | show the shared access key, or replace it (the old one stops working) |
| `xplogent-docker config` | edit `.env` in your editor, then apply |
| `xplogent-docker https DOMAIN [--force]` | switch to HTTPS with a free Let's Encrypt certificate: checks DNS and ports first, waits for the certificate, says why if it fails, and sets the phone agent's public address |
| `xplogent-docker local [--lan]` | switch to no-domain mode |
| `xplogent-docker speech on [--gpu] \| off` | local voices for the phone agent (Kokoro) |
| `xplogent-docker sip on [--ip ADDR] \| off` | open UDP 5060 + 10000-10100 for the built-in SIP trunk client |
| `xplogent-docker crm link \| unlink \| status` | the CRM in Docker on this same server: one shared Docker network (below) |
| `xplogent-docker doctor` | read-only network check: internet and DNS on the host and in the container, the firewall (nftables, IP forwarding, Docker's NAT), the SIP/PBX server names; prints the fix for each problem |
| `xplogent-docker dns IP [IP2] \| auto \| off \| status` | the name servers the container uses (an office DNS that knows `pbx.office.local`, or the host's real servers instead of Docker's 8.8.8.8 fallback) |
| `xplogent-docker restart \| stop \| start` | |
| `xplogent-docker uninstall [--purge]` | remove containers; `--purge` also deletes all data |

### HTTPS on a home or office connection

Let's Encrypt proves you own the domain by connecting to it on **port 80** (or 443). A forward of
another port (such as 8765) alone can't get a certificate.

1. At your DNS provider, add an **A record**: the host (e.g. `xplogent` for
   `xplogent.example.com`) → your public IP.
2. On your router, forward **TCP 80** and **TCP 443** (UDP 443 optional) to the server's local IP.
3. `sudo xplogent-docker https xplogent.example.com`
4. Open `https://xplogent.example.com`. You can now remove the old 8765 forward: in HTTPS mode the
   dashboard is only served through Caddy on 443. The browser microphone (test calls) needs
   this HTTPS address.

Caddy renews the certificate by itself (port 80 must stay forwarded). If your provider blocks
port 80, ask them to open it, or use a DNS challenge with your own Caddy build (not built in).

Pin a version for production: set `XPLOGENT_IMAGE=ghcr.io/mubashiribstec/xplogent:1.2.3` in `.env`
(`xplogent-docker config`), then `xplogent-docker update`.

## Option 1b: Docker Compose by hand

```bash
git clone https://github.com/mubashiribstec/xplogent.git && cd xplogent/deploy/docker
cp .env.example .env
nano .env        # XPLOGENT_AUTH_TOKEN (openssl rand -hex 32), mode, DOMAIN, keys
docker compose up -d
docker compose logs -f xplogent
```

The base `docker-compose.yml` only defines the app. `COMPOSE_FILE` in `.env` picks how it is
reached, and `COMPOSE_PROFILES` adds extras (docker compose reads both from `.env`):

| Setting | Meaning |
|---|---|
| `COMPOSE_FILE=docker-compose.yml:compose.https.yml` | Caddy on 80/443 with automatic HTTPS for `DOMAIN` |
| `COMPOSE_FILE=docker-compose.yml:compose.local.yml` | port `XPLOGENT_PORT` (8765) on `XPLOGENT_BIND` (127.0.0.1, or 0.0.0.0 for LAN) |
| `COMPOSE_PROFILES=gpu-speech` | Whisper + Kokoro speech servers for the phone agent |

Compose pulls the prebuilt image; `docker compose build` (or `up --build`) builds it from your
checkout instead. Compose refuses to start without `XPLOGENT_AUTH_TOKEN` (and, in https mode, `DOMAIN`).

### GPU speech for the phone agent

```bash
# in .env: COMPOSE_PROFILES=gpu-speech
xplogent-docker restart
```

This starts a Whisper speech-to-text server and a Kokoro text-to-speech server, both with
OpenAI-compatible APIs. Then add this to `config.yaml` in the data directory (`/data/config.yaml`
inside the container; `docker compose exec xplogent sh -c 'cat >> /data/config.yaml'`), and restart:

```yaml
voip:
  stt: { provider: openai-compatible, base_url: "http://whisper:8000/v1", model: "Systran/faster-whisper-small.en" }
  tts: { base_url: "http://kokoro:8880/v1", model: kokoro, voice: af_heart }
```

The Whisper image has been renamed upstream (faster-whisper-server is now "speaches"); if the
default image fails to pull, set `WHISPER_IMAGE` in `.env` to the current one from its README.
Pin a Kokoro release tag for production.

### The prebuilt image

`.github/workflows/docker-publish.yml` builds `ghcr.io/mubashiribstec/xplogent` for amd64 and
arm64, smoke-tests it, and publishes `:latest` from `main` and `:1.2.3` / `:1.2` / `:1` from
`v1.2.3` tags. **One-time step for the repository owner:** after the first run, open GitHub →
your profile → Packages → `xplogent` → Package settings → *Change visibility* → **Public**.
New packages start private, and servers then can't pull without `docker login`.

## Option 2: systemd on the host

```bash
git clone https://github.com/mubashiribstec/xplogent.git && cd xplogent
sudo ./deploy/install-server.sh
```

The script creates an `xplogent` system user, installs the pinned dependencies from
`requirements/server.lock` into `/opt/xplogent/.venv`, builds the dashboard (if Node.js is
installed), writes `/etc/xplogent/xplogent.env` with a generated access token, and starts the
service on `127.0.0.1:8765`. It prints the token once; it is also in the env file. Re-running
keeps the existing token.

Install Caddy (see caddyserver.com/docs/install), then:

```bash
sudo DOMAIN=agent.example.com caddy run --config /opt/xplogent/deploy/caddy/Caddyfile
# or copy the file to /etc/caddy/Caddyfile, set DOMAIN in Caddy's environment, and `systemctl reload caddy`
```

Useful: `journalctl -u xplogent -f`, `systemctl restart xplogent`, `systemctl status xplogent`.
Provider keys go in Settings (stored encrypted in the data directory) or in `/etc/xplogent/xplogent.env`.

## Phone agent (Telnyx Voice API or SIP trunk)

Everything is set in the dashboard's **Calls** view; its checklist shows what is still missing.
Choose the **Phone line** under Setup:

- **Telnyx Voice API** needs a public `https://` address (webhook + call audio): point a domain
  at the server, open ports 80/443, run `xplogent-docker https agent.example.com`, then fill in
  the Telnyx card (API key, application ID, number) and press **Test Telnyx**.
- **SIP trunk** (FreePBX/Asterisk extension, Telnyx SIP connection, other providers) needs no
  domain: run `sudo xplogent-docker sip on` (add `--ip <public IP>` if the provider reaches you
  over the internet through a router, and forward the UDP ports), allow UDP 5060 and
  10000-10100 in the firewall, then enter server, extension and password in the SIP trunk card
  and press **Save & connect**.

Then: `xplogent-docker speech on` and **Local on this server** in the Speech card; pick the call
model; switch the phone agent on. Use **Test call in the browser** before going live.

See [voip.md](voip.md) for both phone lines, training uploads, live call control, manual and test
calls, cost notes and safety defaults.

## Connecting the CRM (crm_laravel_sass)
The CRM and Xplogent call each other, so **both directions** must work. Both use one shared
token: `XPLOGENT_API_TOKEN` in the CRM's `.env`, and the same value in Xplogent (Calls → Call
agent → CRM, or `XPLOGENT_CRM_API_TOKEN` in `.env`). Plain `http://` is fine inside your office
network.

**The CRM on another machine on your LAN (the usual setup):**

| Direction | What to set | Needs |
|---|---|---|
| Xplogent → CRM (summaries, vacancies, dial locks) | Calls → Call agent → CRM address: `http://<CRM machine's LAN IP>:8000` | the CRM's port open to this server |
| CRM → Xplogent (**Call with AI** on the CRM's Agent call page) | the CRM's `.env`: `XPLOGENT_BASE_URL=http://<this server's LAN IP>:8765` | Xplogent open to the LAN: `sudo xplogent-docker local --lan`, and port 8765 allowed from the CRM machine |

```bash
# On the Xplogent server: open the port to the LAN, then allow only the CRM machine.
sudo xplogent-docker local --lan
sudo ufw allow from 192.168.1.20 to any port 8765 proto tcp      # the CRM machine's IP
```

In https mode (`xplogent-docker https your.domain`), the CRM uses `XPLOGENT_BASE_URL=https://your.domain`
instead. The CRM machine must resolve that name to this server; if your router doesn't loop
public addresses back, add a local DNS entry.

**The CRM on this same server, both in Docker (the CRM's `docker compose` setup):**
one command puts both on a shared Docker network (`xplogent-crm`), so they call each other
by name. No port is opened, and the CRM's database stays on its own network.

```bash
sudo xplogent-docker crm link        # creates the network, joins it, attaches the running CRM
```

| Direction | What to set |
|---|---|
| Xplogent → CRM | Calls → CRM → CRM address: `http://crm` |
| CRM → Xplogent | the CRM's `.env`: `XPLOGENT_BASE_URL=http://xplogent:8765` |

So the CRM stays on the network after its containers are recreated, add to the CRM's `.env`:
`COMPOSE_FILE=docker-compose.yml:docker-compose.xplogent.yml`, then in the CRM folder run
`docker compose up -d` and `docker compose exec app php artisan config:clear`. Check both ways:
**Test connection** in the dashboard, and `docker compose exec app php artisan xplogent:check` on
the CRM. `sudo xplogent-docker crm status` shows who is on the network.

**The CRM on this same server, outside Docker:** Xplogent reaches it at
`http://host.docker.internal:8000`. `docker-compose.yml` maps that name to the host; the CRM
must listen on `0.0.0.0`, not only `127.0.0.1`. The CRM reaches Xplogent at
`http://127.0.0.1:8765` (local mode) or your https address. Inside the container,
`127.0.0.1` / `localhost` is the container itself, never the CRM: Test connection says so.

**Checking both directions:**
- Xplogent → CRM: Calls → Call agent → **Test connection**.
- CRM → Xplogent: `php artisan xplogent:check` on the CRM, or **Test connection to Xplogent** on
  its Agent call page.

The Call agent card shows the exact `XPLOGENT_BASE_URL` to give the CRM. It warns when the port
is open to this server only. Go live → All checks lists the same as "The CRM can reach
Xplogent".

## Your own Ollama server

Ollama doesn't run inside Xplogent; if you have it on another machine (for example a GPU box),
connect it in Settings → **Ollama servers**: enter its URL (for example `https://ai.example.com`)
and, if it is behind a proxy that requires one, the bearer token (stored encrypted). Add as many
named servers as you like, each with its own token. **Test connection** lists its models; use the
buttons to pick the chat, embedding, reflection and call models (a model on a named server is
written `ollama:qwen2.5:14b@gpu`). Settings made in the dashboard take precedence over
`XPLOGENT_MODEL` / `OLLAMA_HOST` in `.env`.

Caddy forwards WebSockets automatically, which the call audio stream needs.

## Security: read this

- **The dashboard agent can run shell commands and Python, and control files** (inside the
  container with Docker; on the host with systemd). An admin login, or the shared access token,
  controls it. Give each person their own login (Settings → People), then switch the shared
  token off there. Until then, keep the token secret and serve it over HTTPS. The deployment files make the token mandatory.
  To **rotate** it: `xplogent-docker token --rotate`, or change `XPLOGENT_AUTH_TOKEN` in
  `/etc/xplogent/xplogent.env` and restart (the env variable overrides `xplogent token`).
- `.env` (Docker) and `/etc/xplogent/xplogent.env` (systemd) hold your API keys and token and are
  readable by root only. Backups made by `xplogent-docker backup` include the encrypted keys and
  their key file: store them privately.
- Only ports 80/443 should be reachable. Do not publish port 8765.
- To limit the blast radius, in Settings you can switch the **execution backend** to Docker or
  SSH (so shell/python run in a container), disable tool groups you don't need, and tighten the
  approval policy (`safety.policy`). The phone agent itself uses only a small fixed tool set
  (log outcome, callback, transfer, lookup, end call) and cannot run commands.
- A nightly backup runs by itself (Settings → Backups; guide: People and backups). It is on the
  same disk, so copy one elsewhere now and then. By hand: back up the data directory (database, skills, secrets, key file) together; secrets are useless
  without the key file next to them, and the key file is useless without being kept private.
- The carrier webhook is public by necessity and is protected by its secret path; use a long
  random secret and regenerate it if exposed.
- **One instance per data directory.** Xplogent keeps its state in one SQLite database and
  runs its background work (the campaign dialler, promised callbacks, the CRM outbox, SIP
  registration) in its own process. Run exactly one container or service against a data
  directory: two copies would both dial the same campaign and send the same summaries.
  Several replicas behind a load balancer are not supported; for more calls at once, give the
  one instance more CPU and raise the lines' `max_calls` (`voip.sip.max_calls`, `voip.sip_extension.max_calls`).
- **Recordings and transcripts** are stored unencrypted in the data directory
  (`voip/recordings/`, the database) and pruned after `voip.recording.retention_days`.
  Keep the data directory on an encrypted disk if your policy requires encryption at rest.
- **Role folders** (`roles.<name>.allowed_paths`) confine that role's file reads, listings
  and writes, and switch shell off for it (a shell can't be confined without an OS sandbox).

## Packages and reproducibility

- `requirements/server.lock` pins every Python dependency (Python 3.11 to 3.13, all platforms).
  Both deployments install from it, so two servers always get identical versions.
  Regenerate with `make lock`; review the diff and run the tests before committing.
- `web/package-lock.json` pins the dashboard build (`npm ci`).
- Installing without the lock (`pip install xplogent[server]`) works too but picks the newest
  allowed versions.

## Troubleshooting

| Symptom | Check |
|---|---|
| Browser shows a certificate error | DNS not pointing at the server yet, or ports 80/443 not forwarded / blocked; `xplogent-docker https DOMAIN` checks both and explains, or see `xplogent-docker logs caddy` / `journalctl -u caddy` |
| `401` everywhere | Paste the token from `.env` / `/etc/xplogent/xplogent.env` (not the one printed by an old `xplogent token`) |
| Dashboard blank, API works | Dashboard not built: install Node.js and re-run the installer (the Docker image includes it) |
| `could not download the Xplogent image` | The GHCR package is still private (see "The prebuilt image"), or no internet; `docker compose build` builds it locally from a checkout |
| No-domain mode not reachable from another PC | `xplogent-docker local --lan`, and allow port 8765 in the firewall (`ufw allow 8765`) |
| Lost the token | `xplogent-docker token` (Docker) or `/etc/xplogent/xplogent.env` (systemd) |
| Calls never connect | Webhook URL in Telnyx must be exactly the one shown in Calls; `public_url` must be `https://` |
| WebSocket drops after a minute | Another proxy in front of Caddy with a short timeout; raise it or remove it |
| SIP line: `could not start: can't look up '…' (DNS)` (older builds: `[Errno -3] Temporary failure in name resolution`), or cloud speech/models fail | The container has no DNS or no internet: see "Containers have no internet" below |

### Containers have no internet (or no DNS)

Inside the container `/etc/resolv.conf` says `nameserver 127.0.0.11`: that is normal, it is
Docker's own DNS, which forwards to the host's name servers (or to 8.8.8.8 when the host lists
only a local stub such as 127.0.0.53). When the **host has internet but containers don't**,
Docker's forwarding is broken, and DNS fails with it. Run:

```bash
sudo xplogent-docker doctor
```

It names the cause and the fix. The usual ones:

- **Debian's nftables service wiped Docker's rules.** `/etc/nftables.conf` starts with `flush
  ruleset`, so when nftables loads (at boot, or on a reload after Docker started) Docker's NAT
  rules are gone. Quick check: `sudo systemctl restart docker && sudo xplogent-docker restart`
  brings the internet back until the next reload. Permanent fix: `sudo systemctl disable --now
  nftables` if you don't use your own firewall rules, or replace `flush ruleset` with `flush table
  inet filter` in `/etc/nftables.conf`; then restart Docker.
- **IP forwarding is off:** `echo 'net.ipv4.ip_forward=1' | sudo tee /etc/sysctl.d/99-docker.conf
  && sudo sysctl --system && sudo systemctl restart docker`.
- **`"iptables": false` in `/etc/docker/daemon.json`:** remove it and restart Docker.
- **The PBX has a name only the office knows** (`pbx.office.local`, or a line in the host's
  `/etc/hosts`, which containers never see): enter the PBX's **IP address** in Calls → Phone
  lines, or `sudo xplogent-docker dns <office DNS IP>`.
- **Docker's 8.8.8.8 fallback is blocked** on your network: `sudo xplogent-docker dns auto` (the
  host's real name servers) or `dns <IP>`. `dns off` goes back to Docker's default.
