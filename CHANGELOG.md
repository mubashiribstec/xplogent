# Changelog

All notable changes to Xplogent. Format follows
[Keep a Changelog](https://keepachangelog.com); versions are tagged on GitHub.

## [Unreleased]

### Added
- **People's own logins** (Settings → People, `xplogent users`): admin or staff, temporary
  passwords, sign-out, and the person's name in the audit log. Staff use the phone agent;
  settings, API keys, Chat, people and backups are for admins.
- **Limits on wrong tries** for passwords and the shared key (guide: People and backups).
- **A nightly backup**, on by default: 02:30 UK time, read back and checked, newest 14 kept
  (`backup:` in the config). Settings → Backups lists, makes, downloads and restores them;
  `xplogent-docker backups` and `restore latest` do it on the server.

### Changed
- **The shared access key still works after updating**, and makes the first admin. An admin
  can switch it off for the dashboard; it comes back by itself if no admin is left.
- **Backups now include** the call playbook, persona files, logo and CRM delivery log, which
  were left out. A restore checks the file first, saves the current data, switches campaigns off,
  keeps later opt-outs, and signs everyone out.

### Fixed
- **Download backup** answered "unauthorized" on every server with an access key: the link
  couldn't send the key.

### Changed (CRM)
- **CRM link: clearer when the CRM has no Xplogent AI user.** The CRM now refuses its candidate
  queue as well as call summaries without that user (503 `ai_user_missing`). Settings → CRM and
  the campaign preview now say to run `php artisan xplogent:make-ai-user` and set
  `XPLOGENT_AI_USER_ID`, instead of "the CRM's API is switched off".
- **Mock CRM** follows the CRM's current replies: `ok: true` on every success, and `dial-unlock`
  answers released / nothing left to release / 409 `not_your_lock`.

### Removed
- **The bundled local Ollama.** It took disk space and CPU on the server, so no language
  model runs next to Xplogent any more:
  - gone: the Docker `ollama` / `ollama-gpu` services, the installer's local-models question
    and `--ollama` / `--backup-model`, and `xplogent-docker ollama | backup-model | pull-model`;
  - `xplogent-docker update` (or re-running the installer) tidies up an older install: it
    removes the Ollama container and its downloaded models, and clears `OLLAMA_HOST`;
  - defaults: `openai:gpt-4o-mini` as the model; reflection uses the main model; no
    embedding model (memory and knowledge use full-text search until you set one);
  - the backup model is any `provider:model` (Settings → Backup model), best on another
    provider;
  - your own Ollama servers elsewhere (Settings → Ollama servers, `model@server`) work as
    before.

### Added
- **CRM and Xplogent on different machines (or the same one):**
  - Docker maps `host.docker.internal` to the host, for a CRM on the same server (muse);
  - the Call agent card and Go live show the exact `XPLOGENT_BASE_URL` the CRM should use, and
    warn when Xplogent's port is open to this server only (`xplogent-docker local --lan`);
  - Test connection explains a `127.0.0.1` / `localhost` CRM address inside Docker (that's the
    container);
  - `POST /voip/crm/dial` takes `{"test": true}`, which dials nothing, so the CRM can check the way
    back (`php artisan xplogent:check`);
  - docs: deploy-linux.md → Connecting the CRM.
- **The CRM can ask the AI to call** (`POST /voip/crm/dial`): the Agent call page in
  `crm_laravel_sass` sends a candidate and a vacancy. The request is signed with the same CRM
  token and accepted once; the call follows every Call now rule and takes the CRM dial lock.
  Audited (actor `crm`), 20 a minute at most, and off while Settings → CRM is off.
- **CV excerpt in the call brief:** when the CRM shares a redacted excerpt (`cv_excerpt`, off
  by default on the CRM side), the agent sees it as read-only CANDIDATE BACKGROUND.
- **Queue context (FreePBX)**: on calls from the PBX, the caller's number comes from
  P-Asserted-Identity / Remote-Party-ID, and the number they dialled from the oldest
  Diversion (or History-Info). A call is marked "via queue" when it comes from a
  configured queue number or carries `X-Xplogent-Via: queue`; the queue wait comes from
  `X-Xplogent-Queue-Wait`. These headers are believed only from the PBX itself. The
  agent thanks the caller once for waiting, `voip.queue_greeting` can replace the
  greeting, the call row shows a badge, and the CRM payload carries the fields. A
  tested custom-destination dialplan is in `docs/voip.md`.
- **Capacity safety**: each SIP line counts callers who got "busy" (last 24 h). The
  readiness checklist warns when a line is nearly full, and the docs describe the
  FreePBX fallback behind the AI.
- **Speech upgrade**:
  - real per-stage timings on every turn (speech-to-text, model, voice, total), with the
    provider that served each stage and any fallback or error;
  - Deepgram streaming speech-to-text, which never loses words: the recorded utterance
    goes through the batch chain if the stream fails;
  - built-in Whisper `auto` (large-v3-turbo on a GPU, small.en on CPU);
  - ElevenLabs and Cartesia voices with a voice picker.
- **Call Debug view**: per call, a timeline, stage timings, the SIP ladder (login
  headers never stored), RTP quality and Telnyx events. The redacted debug bundle
  download is audited; from a terminal, `xplogent voip debug <id>`.
- **Pre-call CRM lookup**: a signed `contact-lookup` runs while the call rings or
  before dialling, capped at 1.5 s and failing open. The caller is greeted by name,
  CRM notes are treated as data only, and the CRM's do-not-call blocks dialling.
- **CRM delivery status on each call**, with a **Resend** that sends the stored payload
  again (the receiver dedupes on `call_id`).
- **Sale-ready dashboard**:
  - glass theme with a tested contrast floor;
  - a "Go live" checklist and health row;
  - a product tour;
  - demo mode (badged; never counted or sent);
  - branding (logo, colour, company name);
  - actionable empty states;
  - phone layout.
- **Named Ollama servers**: any number of Ollama servers, each with its own bearer token
  (stored encrypted), in Settings → Ollama servers. Use one for any task as
  `ollama:<model>@<server>`; the backup model can run on one too.
- **Free OpenRouter models**: Gemma 4 31B (free) and Nemotron 3 Ultra (free) as presets
  (both support tools), and a **Model for calls** picker in Calls. The picker lists free
  models, your presets and each Ollama server's models.
- **Browser test call**: Start asks for the microphone; a failing voice is reported once,
  then the call continues as text; an "agent is thinking" status; clear reasons when the
  call can't start (bad model, WebSocket blocked by a reverse proxy, expired sign-in);
  over plain HTTP a disabled mic button explains HTTPS or an SSH tunnel.
- **`xplogent-docker https`** checks DNS and ports 80/443 first, waits for the Let's
  Encrypt certificate and explains a failure (e.g. port 80 not forwarded), and sets the
  phone agent's public address. Docs: HTTPS on a home or office connection.
- **Run checks** in the test-call card. **Test this model** and **Test key** buttons send one
  request the way a call does and explain any failure with a fix: bad key, credits, the
  upstream rate limit vs. the free daily cap (with today's free requests left), unknown model,
  provider down.
- The running build is shown in Settings → Status, in `/health` and in
  `xplogent-docker status`. The dashboard page is never served from a stale cache. A card
  that fails to draw shows its error alone, instead of blanking the whole page.
- Go-live checklist: "Call model speed" warns when calls run on a CPU-only local model.
- **Realtime speech-to-speech mode** (optional, `voip.mode: realtime`, OpenAI). The
  greeting, field guard, Pause AI, transfers and recording are kept, and the call falls
  back to the normal mode if OpenAI can't be reached.

### Fixed
- Training recordings failed to transcribe in the Docker image (PyAV 19 vs
  faster-whisper 1.2): pinned `av<19`.
- Windows ignored the contact's time zone for calling hours: added `tzdata`.
- The Calls page crashed with newer Kokoro images (their voice list has objects).
- API keys pasted with a stray space or newline were refused by the provider; they are trimmed.
- **Vercel AI Gateway** provider (`vercel:<creator>/<model>`, key `AI_GATEWAY_API_KEY`):
  one key for the gateway's ~500 models. Browse lists them; **Test key** picks the
  cheapest paid model with tool support and makes one call-style request.
- **PBX extension only** phone-line mode, for testing on FreePBX without Telnyx, a public
  address or a webhook. The checklist asks only for the extension, and Call now dials
  extensions (e.g. `201`). **Test extensions** are still answered (as test calls) while
  the agent is off. Go live has a real **Switch on / Switch off** for the phone agent and
  says what "off" means (incoming calls get "unavailable").
- Gemini: a 404 ("models/gemini-2.5-flash is not found") now says why and what to use.
  Google shut down Gemini 1.x and 2.0, and serves 2.5 only to keys that used it before. The
  defaults (preset, onboarding, CLI setup, Test key) moved to `gemini-3.6-flash`; the
  readiness check flags a shut-down Gemini model; chat errors carry the same explanation
  and fix.
- Fixes from a deployment audit:
  - The Guide page was empty in Docker: the image now ships the guide pages.
  - Dashboard chat ran file tools on a greeting and learned junk facts. Small talk now gets
    no tools; only tool calls that worked feed reflection, which may no longer learn from
    errors or the assistant's own claims. Settings → Memory shows where each fact came
    from and can forget the facts learned in the last 24 h.
  - The PBX/SIP password label flashed "not set" on every load. Disabled buttons now say why,
    and an extension that's switched off says how to register it.
  - Go-live shows "Model speed" (a CPU-only call model, including a named server on this
    machine) and the placeholder company name in words. A slow test call (first word
    after more than 3 s) says why and what to change.
  - Greetings are no longer logged as knowledge gaps.
  - The debug view explains why a browser test call has no SIP or audio data.
  - One accent colour (Branding) instead of two.
  - Run checks no longer leaves a test call behind (it uses `/ws/voip/ping`); model tests say
    they use a free OpenRouter request.
- A provider error now includes the provider's reason (e.g. "temporarily rate-limited
  upstream"), and a turn whose voice failed still records what the agent said.
- A caller speaking over the greeting cut off the AI/recording disclosure; the
  greeting now always plays to the end.

- **Second SIP line**: the phone agent can now also register as an extension
  on an existing FreePBX/Asterisk (alongside the Telnyx trunk line), with its
  own settings card, readiness checks and per-call line tagging — internal
  extensions can dial the agent and queues can overflow to it.
- **Retell-parity agent layer**: system-injected AI disclosure in every
  greeting (cannot be edited away), greeting-once guard, silence recovery
  (max 2 prompts, then a polite goodbye), dynamic template variables,
  knowledge-gap logging, per-turn stage timings.
- **Mandatory-field enforcement**: `end_call` is refused while required
  fields are open; a phone number only counts once read back and confirmed.
- **Recruitment templates**: inbound enquiry + outbound screener packs with
  field schemas and a scoring rubric (the AI proposes, a human decides).
- **CRM webhook**: signed (HMAC-SHA256) post-call delivery with retries,
  backoff and a delivery log.
- **`xplogent doctor`**: plain-English health checks (config, keys, model
  reachability, database, dashboard build, ports, VoIP) with a fix per
  failure and a non-zero exit when something essential is broken.
- Setup wizard: Gemini provider, live Ollama verification with exact
  `ollama pull` commands, warnings for skipped API keys.
- Dashboard: first-run onboarding now also triggers when the local Ollama
  model is unreachable; Chat shows a "local model isn't answering" banner
  with the fix.

### Fixed
- `/status` returned 500 on a malformed Ollama host (or an unparsable proxy
  environment), so the dashboard showed "Backend unreachable" while the
  server was fine.
- Do-not-call and contact matching silently failed for 7–9 digit numbers.
- Memory recall's keyword fallback (embeddings unavailable) matched almost
  nothing; re-ingesting an edited file left the stale version searchable;
  the document FTS index was never backfilled.
- The context window wasn't bounded: the fold summary was neither counted
  nor capped.
- Mid-stream provider error payloads were swallowed as empty answers
  (OpenAI/Gemini/Ollama); truncated streams never reached the backup model.
- RAG ingest followed symlinks into credential files and let a direct file
  path bypass the extension allowlist; imported skill names could escape
  the skills folder on export.
- Docker execution backend bind-mounted any model-supplied folder
  read-write; mounts are now limited to home, /tmp and the data folder.
- pipx installs never received the built dashboard; `service install` wrote
  the systemd unit but never enabled it.
- Shipped role profiles named tools removed in the slim-down (roles ran
  almost tool-less); the default system prompt advertised removed
  PC-control abilities.
- Assorted CLI honesty fixes: restart/stop/service report real results,
  voip commands don't traceback on non-JSON errors, `skills new` can't
  write outside the skills folder.

### Removed
- Multi-agent teams/orchestrator, scheduler + triggers, MCP server, browser
  extension, Live Canvas, desktop voice, PC-control tools (GUI/browser/
  vision/python-exec), git self-updater, operator channel. The product is
  one chat agent + one phone agent, done well.
- The dead `memory` pip extra (its packages were never imported;
  embeddings run through the configured provider).

## [0.1.0] — pre-release development

Initial public development: chat agent with providers (Ollama/OpenAI/
Anthropic/Gemini/OpenRouter), persistent memory + self-learned skills,
safety/approval layer, web dashboard, Telnyx phone agent with transcripts,
training uploads and a test-call panel, Docker + systemd deployment.
