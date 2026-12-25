# Xplogent Voice: phone calling agent

Answers and places phone calls with an AI that speaks from your scripts, training material and
knowledge base, logs every call, and hands off to a person when it can't help. You can watch
and steer live calls from the dashboard.

## How it works

```
phone line ──► Telnyx Voice API (webhook + wss media stream)    ─┐
           ├─► SIP trunk: Telnyx SIP, FreePBX, … (RTP)          ─┤
           └─► SIP extension: a FreePBX extension login (RTP)   ─┤
                                                                 ▼
   VAD -> speech-to-text -> CallBrain (fast LLM + playbook + knowledge + customer record + tools)
       -> text-to-speech -> audio back to the caller            (interrupt it any time: barge-in)
```

All phone lines feed the same call engine, so greeting, playbook, knowledge, tools, live
control and call records behave the same whichever line a call uses. Every call record
says which line it used (`trunk` or `extension`).

## Choose the phone line (Calls → Setup → Phone line)

| | Telnyx Voice API | SIP trunk (built-in client) |
|---|---|---|
| Needs | public **HTTPS** address (domain) | UDP ports reachable by the PBX/provider |
| Works with | Telnyx numbers | FreePBX/Asterisk extension, Telnyx SIP connection, most SIP providers |
| Outbound caller ID | your Telnyx number | the PBX/trunk's rules (or "Caller ID" if allowed) |
| Transfer | Telnyx transfer | SIP REFER (to a number or a PBX extension) |

You can also use **both**.

### Telnyx Voice API

1. HTTPS first: point a domain at the server and run `xplogent-docker https agent.example.com`.
2. Calls → Setup: company name, public HTTPS address, hand-off number, **Generate webhook secret**.
3. Telnyx portal: create a Voice API (Call Control) application with the webhook URL shown,
   assign your number, create an API key. Paste key, application ID and number in the
   Telnyx card and press **Test Telnyx**.
4. **Required:** paste the account's public key (Telnyx portal → Keys & Credentials → Public
   Key) as **Webhook public key**. Every webhook's Ed25519 signature is checked; without the key
   Telnyx webhooks are refused, so a leaked webhook URL can't fake calls or start paid actions.

### SIP trunk (built-in client)

Xplogent registers like a desk phone and answers/places calls itself: no domain needed.

1. Docker: `sudo xplogent-docker sip on` (publishes UDP 5060 and 10000-10100 and records the
   server's address; use `--ip <public IP>` when the provider reaches you over the internet
   through a router). Open the same UDP ports in the firewall.
2. Calls → Setup → Phone line → **SIP trunk**, then fill in the SIP trunk card: server,
   username/extension, password (stored encrypted as `SIP_PASSWORD`), optional caller ID.
   **Save & connect** registers and shows the result; the checklist shows it too.
3. **FreePBX**: Applications → Extensions → add a **PJSIP** extension (e.g. 2000) for the AI,
   keep NAT on (rtp_symmetric, force_rport, rewrite_contact) and allow ulaw/alaw.

#### Testing with only a FreePBX extension (no Telnyx)

For a first test you don't need Telnyx, a public address or a webhook:

1. Calls → Setup → **Phone line: PBX extension only (internal calls, testing)**. The
   checklist then asks only for the extension. Telnyx, the public address and the webhook
   disappear.
2. Fill in the **PBX extension** card (PBX address and port, the extension, its secret), tick
   *Extension line switched on*, **Save & connect**, then **Test registration**.
3. **Agent calls an extension**: Call now → type the extension (e.g. `201`) → **Call me** (a
   test call: not counted, no CRM). Short extension numbers are accepted on this line.
4. **You call the agent** from a desk phone: switch the phone agent on (**Switch on** in Go
   live), or keep it off and list your extension under **Test extensions**. While it's off,
   every other caller gets "unavailable" (SIP 480), and calls from the test extensions are
   answered and marked test. Point an
   inbound route or ring group at it. The AI's outbound calls use the PBX's outbound routes,
   and the hand-off number can be an extension (e.g. `101`).
4. **Telnyx SIP connection**: Voice → SIP Trunking → connection with credentials auth; server
   `sip.telnyx.com` with its username/password. Assign your number to the connection and set
   an outbound voice profile for dialing out.

Who can ring the AI: the SIP server (any of its addresses), the "Also accept calls from"
list, and calls addressed to this extension (Docker and multi-server carriers need that).
Tick "only accept calls from these addresses" for the strict rule.

### PBX extension (second SIP login)

The trunk above is one SIP account. If it is spoken for — the usual setup is a Telnyx
SIP connection for external calls — the agent can hold a **second, independent login**:
an extension on your FreePBX. Switch it on in the **PBX extension (FreePBX)** card
(Calls → Setup), with the PBX address, the extension number and its secret (stored
encrypted as `SIP_EXTENSION_PASSWORD`). It registers exactly like the trunk but on its
own ports — SIP UDP **5062**, RTP **10200–10300** — so both lines run at once; in
Docker, publish those ports too (`XPLOGENT_SIP_EXT_PORT` / `XPLOGENT_RTP_EXT_START` /
`XPLOGENT_RTP_EXT_END` override them).

With it, anyone in the office can **dial the agent's extension** from another extension
to test it, the agent can **call extensions back** (choose "PBX extension" as the line
in *Call now*), and a FreePBX **queue can overflow to it**: point the queue's fail-over
destination at the agent's extension. Calls on this line are tagged `extension`, and
the agent knows it is on an internal/PBX call. **FreePBX side**: Applications →
Extensions → add a **PJSIP** extension for the AI; keep NAT on (rtp_symmetric,
force_rport, rewrite_contact) and allow ulaw/alaw.

#### Queue overflow: who called, what they dialled, how long they waited

When a FreePBX queue overflows to the agent, the agent can know it. It reads, **only from the
PBX itself** (headers from anyone else are ignored, so they can't be faked):

- the caller's number from `P-Asserted-Identity` (then `Remote-Party-ID`, then `From`);
- the number they originally dialled from the oldest `Diversion` entry (or `History-Info`);
- "came through a queue" when the diverting number is in **Queue numbers that overflow here**
  (PBX extension card, `voip.sip_extension.queue_numbers`) or FreePBX sends
  `X-Xplogent-Via: queue`, plus the wait from `X-Xplogent-Queue-Wait` (seconds).

The call is then marked **via queue**, the agent thanks the caller once for waiting, and the call
record and CRM payload carry `via_queue`, `original_called_number`, `diversion_reason` and
`queue_wait_s`. `voip.queue_greeting` can replace the greeting for these callers (the AI and
recording disclosure is still added).

FreePBX side, on the AI's PJSIP extension (Advanced tab): **Send RPID/PAI** → *Send
P-Asserted-Identity header* and **Trust RPID/PAI** → *Yes* (needed for the caller's number), and
keep **Send Diversion** on (the default). Then add this to `/etc/asterisk/extensions_custom.conf`
(2000 = the AI's extension; change the `VoiceMail` line to your voicemail box or ring group),
reload, create a **Custom Destination** with target `xplogent-overflow,s,1`, and pick it as the
queue's **Fail Over Destination**:

```
[xplogent-overflow]
exten => s,1,Set(__XPL_WAIT=${CDR(duration)})
 same => n,Set(REDIRECTING(from-num)=${FROM_DID})   ; the number the caller dialled
 same => n,Set(REDIRECTING(from-pres)=allowed)
 same => n,Set(REDIRECTING(reason)=no_answer)
 same => n,Set(REDIRECTING(count)=1)
 same => n,Dial(PJSIP/2000,60,b(xplogent-headers^s^1))
 same => n,VoiceMail(100@default,u)        ; AI busy or down: never strand the caller
 same => n,Hangup()

[xplogent-headers]
exten => s,1,Set(PJSIP_HEADER(add,X-Xplogent-Via)=queue)
 same => n,Set(PJSIP_HEADER(add,X-Xplogent-Queue-Wait)=${XPL_WAIT})
 same => n,Return()
```

This exact dialplan was tested on Asterisk 23 (caller ID, dialled number, queue flag and wait
time arrive; with the AI unregistered the caller lands on the fallback line). The wait is the
call's age when it reaches the AI, so it includes any IVR time before the queue.

#### When the AI line is full or down

Each SIP line takes `max_calls` calls at once (4 by default); the next caller gets "busy". The
Calls page warns when a line is nearly full and counts callers who got busy, but the caller
must still go somewhere. In FreePBX, give the AI's extension a fallback **behind** it:

- Extension → Advanced → **Optional Destinations**: set *Busy* and *Not Reachable* to
  voicemail or a ring group (Not Reachable also covers "the AI server is down / unregistered").
- If you use the custom destination above, its line after `Dial` is that fallback.
- Keep the queue's own timeout/fail-over chain ending at a person or voicemail.

Limits: UDP only (no TCP/TLS/SRTP), G.711 μ-law/A-law, two SIP accounts (trunk +
extension). DTMF uses RFC 4733 telephone-events and works both ways when the far end
offers it: callers can use the keypad (`voip.dtmf` configures what keys do), and the
agent can send digits (e.g. through a menu) on lines that negotiated it.

## Speech

There are three **conversation modes** (Calls → Speech):

- **Standard** (`voip.mode: cascaded`, the default): caller audio → speech-to-text → the call
  model → text-to-speech, sentence by sentence, with barge-in (the greeting is never cut off). You
  choose listening and voice separately. **Test listening** speaks a sentence with your voice and
  hears it back (both times in ms); **Play a sample** plays the voice in your browser.
- **Deepgram Voice Agent** (`voip.mode: voice_agent`): one Deepgram connection listens, thinks
  and speaks (below).
- **OpenAI Realtime** (`voip.mode: realtime`): OpenAI's speech-to-speech model (below).

| Listening (speech-to-text) | Notes |
|---|---|
| Built-in Whisper (default, free) | Runs inside Xplogent. `voip.stt.model: auto` = `large-v3-turbo` on an NVIDIA GPU (≈1.6 GB download on first use, cached), `small.en` on CPU. Transcribes after the caller stops. |
| OpenAI Whisper | `whisper-1` over the API (OpenAI key). |
| **Deepgram, streaming** | Transcribes *while* the caller speaks, so the text is ready almost as soon as they stop (`DEEPGRAM_API_KEY`, model e.g. `nova-3`). If the stream fails mid-sentence, the recorded utterance is transcribed by Deepgram's batch API, then the built-in Whisper: no words are lost. |
| **Cartesia Ink, streaming** | Cartesia's live speech-to-text (`CARTESIA_API_KEY`, model `ink-2`; `ink-whisper` also works). Same safety net as Deepgram: if the stream fails, the utterance goes to Cartesia's batch API, then the built-in Whisper. |

| Voice (text-to-speech) | Notes |
|---|---|
| Local Kokoro (free) | `xplogent-docker speech on` (`--gpu` on NVIDIA). |
| OpenAI | `tts-1` voices (OpenAI key). |
| ElevenLabs | `ELEVENLABS_API_KEY`, model from config (default `eleven_flash_v2_5`), voice picked from your ElevenLabs voices. |
| Cartesia | `CARTESIA_API_KEY`, model from config (default `sonic-3.6`; the retired `sonic-2` / `sonic-turbo` are sent as `sonic-3.6`), voice picked from your Cartesia voices. **Gemma** (the default Cartesia voice in Calls → Speech) is a natural UK female voice for UK calls. |
| **Deepgram Aura-2** | `DEEPGRAM_API_KEY`, voice e.g. `aura-2-pandora-en` (UK female, the default) or `aura-2-draco-en` (UK male); the picker lists the UK and Australian voices first, then about 35 US voices. |

Keys are stored encrypted (Speech card or Settings). If the main voice fails before speaking,
it is retried once, then `voip.tts_fallback` (any of the above) takes over for that sentence; the
call's debug view shows which provider served each turn and why a fallback happened.

**Deepgram Voice Agent (optional).** Choose **Deepgram Voice Agent** in Calls → Speech
(`voip.mode: voice_agent`, `DEEPGRAM_API_KEY`). One connection to Deepgram does the whole turn:
Deepgram listens (`voip.voice_agent.listen_model`, default `nova-3`), a **Deepgram-hosted model**
answers (`voip.voice_agent.think`: OpenAI, Anthropic or Google models; the list in the dashboard is
Deepgram's live list, no separate key needed) and the chosen voice speaks
(`voip.voice_agent.voice_provider`):

| Voice provider | Setting | Key | Notes |
| --- | --- | --- | --- |
| `deepgram` (Aura-2, default) | `voice`, e.g. `aura-2-pandora-en` | Deepgram only | `speed` 0.7–1.5 |
| `flux` (Deepgram Flux) | `flux_voice`, e.g. `flux-hannah-en` (36 English voices) | Deepgram only | `speed` 0.5–1.5, `expressivity` −2…2 (beta); no Preview, use **Test Voice Agent** |
| `aura` (Deepgram Aura, original) | `aura_voice`, e.g. `aura-helios-en` (UK male) | Deepgram only | |
| `cartesia` | `cartesia_voice` (Gemma, UK, by default) | `CARTESIA_API_KEY` | `speed` 0.6–1.5 |
| `elevenlabs` | `elevenlabs_voice` (a voice id from your account), `elevenlabs_model` `eleven_turbo_v2_5` or `eleven_v3` | `ELEVENLABS_API_KEY` | |
| `openai` | `openai_voice` (`alloy`, `coral`, `nova`, …), `openai_model` `tts-1` or `tts-1-hd` | `OPENAI_API_KEY` | |

With Cartesia, ElevenLabs or OpenAI, that key is sent to Deepgram in the session settings so
Deepgram can call the provider for you, and an Aura-2 voice (`voice`) is added as a fallback: if
the provider refuses, the call still has a voice. Deepgram's list of voice providers:
<https://developers.deepgram.com/docs/voice-agent-tts-models>. The agent gets the same prompt, knowledge search and tools as in the
standard mode (callbacks, outcomes, transfer, required fields before `end_call`), Pause AI stops
it hearing the caller, and recording, transcripts, the debug view and the CRM work as usual. The
greeting, with the AI and recording notice, is spoken by the agent's own voice and can't be
interrupted. Not in this mode: the price guard on the model's sentences, local answering-machine
detection, the voicemail message and "listen first" (Telnyx carrier detection still works). **Test
Voice Agent** connects with your choices, asks one question and shows the connection time, the
time to the first audio and the reply; **Run checks** in the browser test call does the same. If
Deepgram can't be reached when a call starts, the call runs in the standard mode. The time limit,
idle prompts and hang-up, quick close and per-call cost cap apply as in the standard mode; the
cost estimate adds `voip.costs.voice_agent_per_minute` (default $0.075, set it to your Deepgram
plan). Campaigns may use this mode: as there is no answering-machine detection here, a call that
reaches a voicemail box is ended by the idle and time limits, is not marked as voicemail, and
no voicemail message is left.

**Realtime speech-to-speech (optional).** Set **Conversation mode → Realtime** (`voip.mode:
realtime`, OpenAI key; `voip.realtime` holds the model, voice and transcription model). The OpenAI
model then hears the caller directly (G.711 μ-law, no resampling) and answers with its own voice,
which removes the speech-to-text and text-to-speech steps from every turn. What stays the same:
the greeting with the AI and recording notice is still spoken word for word by the normal voice
and can't be interrupted; tools run through the same rules (a required field still blocks
`end_call`; do-not-call, callbacks and transfers work as usual); knowledge is looked up with a
`search_knowledge` tool; the model only speaks when Xplogent asks it to, so **Pause AI** works;
recording, transcripts, live control, the debug view and the CRM work unchanged. If OpenAI can't
be reached when the call starts, the call runs in the standard mode (the debug timeline says so).
Trade-offs: lower delay and more natural turn-taking, but cloud-only, a higher per-minute price
than the standard mode with local speech, and less exact control over wording; OpenAI receives
the call audio.

**Cost:** set `voip.cost_per_minute` to carrier + model + the speech providers' per-minute rates
from their price pages (local Whisper and Kokoro add nothing). **Privacy:** cloud speech-to-text
receives the caller's audio; cloud voices receive the agent's words. The local choices keep both
on your server; say which you use in your privacy notice.

### A small server without a GPU (e.g. 4 CPU cores)

Speech runs fine on a small CPU; the model is what gets slow. Keep speech local and put the
model elsewhere:

- **Listening**: built-in Whisper with `auto` (picks `small.en` on CPU).
- **Voice**: local Kokoro (`xplogent-docker speech on`, the CPU image).
- **Model for calls** (Calls → Conversation): a hosted model, e.g. one of the free OpenRouter
  models (*Gemma 4 31B (free)*, *Nemotron 3 Ultra (free)*; both support the agent's tools, and
  you need an OpenRouter key), or a model on your stronger Ollama server (Settings → Ollama servers
  → Add server; with its bearer token, it shows up in the list as `model@server`).
- **Backup model**: keep a backup on another provider (Settings → Backup model: a hosted model,
  or one on a named Ollama server). Free OpenRouter models are rate-limited and sometimes refuse with
  "temporarily rate-limited upstream" (HTTP 429); the backup then answers that turn, so the
  caller isn't left waiting.

The Go-live checklist shows a "Call model speed" warning when the call model is an Ollama model
on this same machine and no GPU is found.

## Call recording

Every call is recorded as a stereo WAV (caller on the left, agent on the right) on all lines:
Telnyx, the SIP trunk, the PBX extension and browser test calls. Open a call in **Calls** to
play, download or delete its recording, or press **Use for training** to add it to Call
training. Files are kept in `data/voip/recordings/` for `voip.recording.retention_days`
(90 by default, 0 keeps them).

While recording is on, callers are told so: the greeting is adjusted automatically (see
Safety defaults). To keep transcripts only, set **Call recording → off** in the Conversation
card (`voip.recording.enabled: false`).

## Training (Call training page)

- **Call recordings** (wav, mp3, m4a, ogg…, up to 200 MB each) are transcribed on the server.
  Stereo recordings are split per channel into Agent/Customer turns (pick which channel is
  the agent; re-transcribe with the other channel if it's wrong).
- **Scripts, FAQs, price lists** (txt, md, pdf).
- **Q&A sheet** (csv with `question` and `answer` columns): each row is one answer.
- **Limits** (`voip.training`): 200 MB a file, 1 GB an upload, 20 GB kept in total, and 2 GB
  of disk must stay free. An upload over a limit is refused before it is read, at most two
  uploads are processed at once, and half-written files are always removed. Raise the limits
  there if you need to; if you put a reverse proxy other than the bundled Caddy in front,
  give it a matching body-size limit.

Everything goes into the knowledge base the agent searches during a call (deleting an item
removes it). **Build from calls** asks the call model to write a playbook draft (call flow,
FAQ, objections, tone) from the transcripts and Q&A; edit it and **Save**: every call reads it.

How each call uses it, in every mode:

- **Playbook:** in the prompt of every call. With a call template (`voip.template`), the
  template's script leads and the trained playbook is added under it.
- **Knowledge base (uploads, Q&A, documents):**
  - **Standard mode:** looked up for every caller turn (`voip.knowledge_top_k`).
  - **Realtime mode:** looked up for every caller turn, waiting at most 1 second; the model
    can also search.
  - **Deepgram Voice Agent:** Deepgram reads the prompt once, when the call connects. So the
    knowledge for what the call is about (the vacancy from the CRM brief, the company) is
    loaded then, within 1.5 seconds. The model is also told to call `search_knowledge` before
    answering any question of fact.

### Seeing and editing what the agent knows (Knowledge page)

- **Documents:**
  - The list shows every document in the knowledge base: its title, where it came from (typed,
    uploaded, a server file, Call training), its size and the date.
  - Click one to read its full text, edit it and **Save and re-index**. The next call uses the
    new text.
  - **Delete** removes it. **New document** adds typed text. **Upload files** adds .txt, .md or
    .pdf files, or a .csv of `question,answer` rows (one answer each).
  - Text containing an API key, token or password is refused, as on every other path in.
  - A Call training item links to its document ("view / edit"). Editing it changes what the
    agent knows, and the original upload stays in Call training.
- **Common questions:** questions people ask on many calls, with the answer to give
  (`voip.common_qa`, at most 50).
  - Every call has them in its prompt as "APPROVED ANSWERS", in all three modes.
  - The agent answers in that sense, briefly, in its own words.
  - Each campaign can add its own list on its card or on the Test tab. A campaign's answers come
    first and override a common answer to the same question.
- **Callers asked, the agent couldn't answer:** shown at the top of the page when there are any,
  most asked first. **Add answer** saves it as a Common question. **Dismiss** takes it off the
  list for good.
- **Add a call to training:** in the CDR Report, open a call and press **Add to training**. Its
  transcript becomes training material: it is searched during calls, and read when the playbook
  is built from calls. Names, phone numbers, emails and postcodes are removed first, and a call
  is added once only.

The API's own Swagger page is at `/api-docs`. It used to be at `/docs`, where it hid the
knowledge-base list.

## Incoming calls: what the agent knows, and interruptions

**Who is calling.** While the phone rings, Xplogent asks the CRM about the number (at most
1.5 s; a slow or broken CRM never delays the call) and checks Contacts and its own earlier calls.
The agent then gets:

- **From the CRM**, when the number belongs to an applicant:
  - name, area, job title and flags;
  - the **latest note** (one note, up to 500 characters; after an AI call, usually that call's
    summary) and the last outcome;
  - the stage history;
  - **upcoming interviews** (date, time, job);
  - **applications** (including "not interested");
  - the **recruiters' recent calls**;
  - the CV excerpt, if the CRM shares it.
- **From Xplogent's own records**: the last 3 calls with this number in the last 90 days (date,
  outcome, summary). A caller the CRM doesn't know is still remembered, including the name they
  gave. Test calls never see real callers' history.

**Known caller.** The greeting stays the same for everyone (a phone can be shared). The agent
asks "Am I speaking with Sarah?" instead of asking for a name it already has, and confirms
details such as the callback number ("the number you're calling from, ending 123?") instead of
asking again. Until the caller confirms, it says nothing from their records.

**New caller.** "Unknown caller": the agent asks for what it needs (with the `kingsbury_inbound`
template: job seeker or client, then name, number read back, and so on). The summary goes to the
CRM, which logs the call without creating an applicant, and Xplogent remembers the call for next
time.

**Interruptions** (standard mode):

- The AI and recording disclosure in the greeting is never cut off.
- When the caller talks over the agent for 1.2 s without a pause (`voip.barge_in.stop_after_s`;
  0 = off), the agent goes quiet at once.
- When they finish, what they said decides:
  - a real interruption ("stop", "wait", a question, 4 words or more) cancels the reply and is
    answered;
  - "hmm", "yeah, okay" lets the reply carry on from where it stopped;
  - "yes" over a question the agent is still asking is taken as the answer.
- After an interruption the agent knows what the caller heard, so it doesn't repeat itself.

In Voice Agent and realtime modes, Deepgram or OpenAI stop the reply as soon as the caller
speaks.

## Standalone campaigns (an uploaded list, no CRM)

A campaign can call your own list instead of a CRM vacancy. In **Campaigns → New campaign →
Upload a list (Excel / CSV)**, set:
- a name;
- the line;
- why you may call these people (consent basis);
- the number to put interested people through to: an extension (`201`), a FreePBX queue
  (`600`) or a `+number`;
- a short outreach script.

Then upload the file on the campaign's card and switch the campaign on.

**The file** (.xlsx or .csv, up to 5 MB and 10,000 rows):
- **Columns:** one row at the top names them. **Name** and **Phone** are required; **Number** or
  **Mobile** and other usual names (Contact Number, Telephone, Cell…) work for Phone, and separate
  First name and Surname columns are joined. A title above the column names is fine. A cell with two
  numbers uses the first; "KHAN, SARAH" becomes "Sarah Khan". Other columns are kept as notes for each person.
- **UK numbers:** `07700 900123`, `+44 7700 900123`, `0044…`, and `7700900123` from a cell that
  lost its 0 all become `+447700900123`.
- **Other numbers:** international `+…` numbers pass through, and so do short PBX extensions
  (2–6 digits).
- **Refused:** emergency numbers and anything else.
- **The result:** shows how many were added, how many duplicates were skipped (in the file, or
  already in the campaign), and the rows with a bad number (row number and reason).
- **Call again:** tick **Call numbers already on this list again** before uploading. A number
  already on the list then starts fresh (queued, no tries used) instead of being skipped. A
  number on the do-not-call list, or one being called right now, is never re-queued. This is
  handy for testing with your own extension.
- **Uploads and the list:**
  - Every upload is kept on the card (file, when, added / called again / skipped / bad rows,
    and how many are still on the list).
  - **Delete** an upload to remove the people it added.
  - **Show people** lists everyone, with a search; remove one person, or **Clear list**.
  - Anyone being called right now always stays. Call records are kept: delete those in the CDR
    Report.
- **Questions and answers:** each campaign can have its own (see *Common questions* under
  Training). They come first in that campaign's calls.
- **Opening line:** editable on the card and on the **Test a campaign** tab, together with the
  script and the campaign's answers. The next test uses them straight away.
  - A CRM campaign can have its own opening line too. Left blank, it keeps the identity line
    from Calls → Setup.
  - `[Full Name]` works like `[Candidate Name]`.
  - The AI disclosure is always put in.

**The script.** Each campaign has an agent name, an opening line and a script. Write the script
as you would for a person:
- what to say once they answer;
- the question to ask;
- the replies to what people usually say, written as **If they say "…": "…"**.

"Use the example (Kingsbury nurses)" loads one. These placeholders are filled on every call:

| You write | The caller hears |
| --- | --- |
| `[Candidate Name]` | their full name from the list |
| `[Name]` | their first name |
| `[Your Name]` | the agent's name as the AI assistant ("Emma, Kingsbury Personnel's AI assistant") |
| `Good morning/afternoon` | good morning, afternoon or evening, by the clock in the calling-hours time zone |

**The opening line** (default "Good morning/afternoon, may I speak with [Candidate Name]
please?") always carries the AI and recording disclosure. If your line doesn't say it, it's put
in after the greeting: "Good afternoon, this is Emma, Kingsbury Personnel's AI assistant, on a
recorded line. May I speak with Sarah Khan please?". The campaign card shows the line exactly as
it will be heard.

**The call:**
- **It's them:** the agent follows the script step by step with one question at a time. Each
  reply is one or two short sentences, it never repeats itself, and it answers objections with
  the script's own lines.
- **Someone else answers:** it never mentions the candidate's CV or details. It asks the
  person's name (it shows in the CDR) and offers the same opportunity to them.
- **Interested:** put through to the campaign's transfer number.
- **Wants a call back:** a time is agreed and booked **for a recruiter**.
- **Still not interested:** a polite end.
- **Questions:** questions about the company are answered from the knowledge base. Job questions
  (pay, hours, location, employer, start date) go to a colleague, by transfer. Nothing is
  invented or promised.
- **Call length:** there is no limit on total length unless you set **Most sentences per call**.

**Test a campaign** (Campaigns → Test a campaign, or **Test** on a campaign's card):
- **In the browser:** the agent rings the name you choose with the real opening line, script,
  knowledge base and transfer number. You answer by typing or talking. Try "this is the wrong
  person", "I'm not looking for a job" or "I'm happy where I am".
- **Call my phone:** rings one of your saved test numbers on the campaign's line.
- **What a test never does:** it takes no dial lock, isn't counted, never changes anyone on the
  list, and isn't limited to two calls a day. Tests are marked as test calls, so the CDR shows
  them only with "Include test calls".

**Retries:** no answer, busy and voicemail are tried again with the campaign's retry policy, but
never more than **twice in one calendar day** per person (calling-hours time zone). A third try
waits until the next day. Internal extensions and your saved test numbers have no daily limit.

**When the line is at fault** (refused, no reply from the phone server), the person's tries are not
used up. They are tried again later and the campaign carries on with the next person. A number the
line refuses 3 times while other calls work is skipped, with the reason shown.

**Callbacks the AI promised:** if the campaign isn't calling at the agreed time and the callback is
over 6 hours late, it goes on the callback list for a person, with an alert.

**Copy, delete, results** (buttons on every campaign's card, CRM campaigns too):
- **Copy** makes a new campaign, switched off, with the same script, opening line, answers and
  settings. The list and a cold-calling sign-off are not copied.
- **Delete** works once the campaign is off and nobody is being called. Its calls stay in the CDR
  Report, and promised callbacks move to the callback list for a person.
- **Download results** gives its calls as a CSV. **See its calls in the CDR Report** opens the
  report for that campaign only.

**Recruiter callbacks** appear in Calls → Overview → **Callbacks** as "recruiter (dial yourself)",
with the name, number, agreed time and a note. The AI never dials them. Ring the person from your
own phone, then press **Mark called**.

**Nothing goes to the CRM**, whether the CRM link is on or off:
- no lookup and no dial lock;
- no call summary, no unanswered-dial log and no interrupted-call note;
- calls from an uploaded list can't be resent to the CRM.

The local do-not-call list, TPS screening, calling hours, cost caps and the AI disclosure all
still apply. Everything (calls, transcripts, outcomes, callbacks) stays in Xplogent: Campaigns,
the CDR Report, and Calls.

## CDR Report (call history)

**CDR Report** in the Phone agent menu lists every call the AI made or answered, inbound and
outbound. It comes from Xplogent's own database, so it works with or without the CRM.

**Deleting calls:**
- Tick calls and press **Delete selected**, press **Delete all test calls**, or open a call and
  press **Delete this call**.
- This deletes the call record, its transcript, its diagnostics and its recording file.
- A call that is still going on is never deleted.
- A call whose summary has not reached the CRM yet is kept, and the message says so.
- Deleting calls doesn't reset the calling limits or spending caps: the number, time and cost are
  remembered for 8 days for that purpose only.
- There is no undo, and a summary already sent to the CRM stays in the CRM.
- Every delete is written to the audit log.

- **Search:**
  - a number in any format ("07700 900123" finds "+447700900123");
  - a name, job, outcome, summary or call ID;
  - optionally, the words said on the call ("Also search what was said").
- **Filters:**
  - period: today, 7 or 30 days, all time, or custom dates;
  - direction;
  - answered or not ("not answered" covers no answer, busy, unobtainable and voicemail);
  - outcome;
  - line: SIP trunk, PBX extension, Telnyx or browser test;
  - test calls (hidden unless you include them).
- **Totals** for the filtered calls: calls, inbound and outbound, answer rate, talk time and its
  average, estimated cost.
- **Each row:** when, number, name, job and campaign, line, duration, outcome, CRM delivery,
  how the call ended, and cost. Open a row for the summary, recording, transcript and the
  debug view.
- **Export CSV** downloads the filtered rows, up to 50,000. Cells that a spreadsheet would read
  as a formula are written as text.

"Ended by" is recorded from this version on, for example:
- caller hung up;
- the agent ended the call;
- transferred to a person;
- caller silent;
- time limit reached;
- not answered: SIP 486.

Older calls leave it blank. Your filter choices are remembered in this browser.

## Transfers: how the employee knows who is calling

On a PBX extension or SIP trunk the AI rings the employee first, on a second call. Whoever picks up
hears one line and is then connected; there is nothing to press:

> Call from Sarah Khan, interested in the Nurse job at Leeds.

The name comes from the campaign or CRM (or what the caller said), the job from the vacancy or the
campaign's name. Somebody who only asked for a person is announced as "Call from …, who asked for a
person." The caller is told "Thanks for holding" now and then meanwhile.

- **Nobody picks up** (`voip.transfer.ring_s`, 30 s), busy or declined: the AI goes back to the
  caller and offers a call back. A failed transfer always ends up on the recruiter callback list,
  even if the caller hangs up while waiting.
- **Switch it off:** Setup → "Tell the employee who is calling before connecting"
  (`voip.transfer.announce`). The caller is then connected straight away.
- **Telnyx numbers:** the caller is connected straight away, with no announcement.

**Which number to use** (Setup → Human hand-off number, or the campaign's **Put interested people
through to**):

| Target | What happens |
|---|---|
| An extension or a ring group | The line is said the moment somebody picks up. |
| A FreePBX queue, strategy *ringall* (the default) | The queue answers with hold music. When an employee picks up, FreePBX sends their name and the line is said then. |
| A FreePBX queue with another strategy (*rrmemory*, *leastrecent*…) | FreePBX sends the name while the phone still rings, so the caller joins the queue at that point and the line can be missed. Set **Queue No Answer** to *Yes* (Queue → General Settings): the line is then said to whoever picks up, with any strategy. |

If the phone system never says who picked up, the line is repeated and the caller takes the AI's
place in the queue after `ring_s`, so nobody is lost. The call's **Debug** view shows each step
(`transfer_ring`, `transfer_in_queue`, `transfer_answered`, `transfer_announced`, or
`transfer_queued`, `transfer_not_taken`).

**A label on the phone screen as well (optional).** Set the queue's or ring group's **CID Name
Prefix** in FreePBX to `AI INTERESTED `, and use that queue only for AI transfers. Use a different
number for the general hand-off, because people who ring in and ask for a person aren't necessarily
interested.

What was said is in **Calls** and in the **CDR Report** as soon as the call has been handed over:
search the caller's number for the reason, the summary, the transcript and the recording.

## Calling and testing

- **Live calls**: transcript as it happens; **Pause AI** (a person takes over by typing what
  the agent says), **Say** (the agent says your sentence now), **Instruct** (a private note the
  agent follows from its next reply), **Transfer**, **Hang up**.
- **Call now**: the AI calls a number, or a customer from Contacts (📞). The do-not-call list
  is enforced; outside the calling hours you are asked first.
- **Calling hours** (Setup → Calling hours, `voip.calling_hours`):
  - a window for each weekday. The default is Mon–Fri 09:00–20:00, Sat 10:00–16:00 and
    Sunday closed, in Europe/London (the contact's own time zone wins when it's known);
  - UK bank holidays are closed (England and Wales, Scotland or Northern Ireland).
    The dates come from gov.uk, refreshed weekly, with a built-in list as the fallback, so a
    dial never waits on the internet;
  - the card shows whether calls are allowed now and the next allowed time. Test calls ignore
    the hours, which is why they may only ring your own test numbers (see **Call me**).
    "Call anyway" outside the hours is an operator override and is written to the audit log.
- **Outbound calls open safely** (Setup → Conversation; `voip.outbound`, `voip.voicemail`):
  - **Listen first:** after the callee answers, the agent waits for their "Hello?" (at most
    2.5 s) instead of talking over them.
  - **Identity check:** when the callee's first name is known (a campaign brief or a contact),
    the opening line is only "Hi, this is {company}'s AI assistant, on a recorded line. Am I
    speaking with Sarah?". The job and the application are mentioned only after a clear yes.
    If someone else answers, the agent apologises, gives no details and ends the call
    (outcome `wrong_person`).
  - **Answering machines:** in the first seconds the agent checks for speech that runs on
    without a pause (> 4 s), voicemail phrases ("leave a message", "you've reached…") and the
    beep (an 800–1,200 Hz tone). On a machine the outcome is `voicemail`, which the CRM counts
    as an attempt. On Telnyx calls the carrier's detection is used as well
    (`voicemail.telnyx_amd: premium`).
  - **Voicemail message** (`voicemail.message`, `voicemail.callback_number`; Setup →
    Conversation): after the beep, or once the recorded greeting has been quiet for 2 s (30 s
    at most), the agent leaves the message and hangs up; the call's summary says "voicemail
    message left". `{first_name}`, `{company}`, `{role}`, `{location}` and `{callback_number}`
    are filled from the call. If one has no value, or the message is blank, it hangs up without a
    word, so nothing is left until you set the call-back number.
- **Exact-time callbacks** (Calls → Callbacks; `voip.callbacks`, `voip.recruiter_hours`): the
  agent knows today's date and time and books "tomorrow at half five" as an exact time.
  - The time is checked: it must be in the future, within 30 days, and inside the calling hours
    (or, for a callback a recruiter must make, the recruiter hours: Mon–Fri 09:00–17:30 by
    default).
  - A refused time comes back with the nearest allowed slots for the agent to offer. The agent
    reads the booked time back; if it ends the call without doing so, the system says it.
  - The AI places its own callbacks at the agreed time on the same line (Calls → Callbacks
    shows them, with Cancel). A newer agreement with the same person replaces the older one,
    and a callback missed by more than 6 hours (e.g. the server was off) raises an alert
    instead of calling late.
  - Recruiter callbacks go to the CRM as `recruiter_callback` with `callback_at`; the AI never
    makes those.
- **Fast replies on Gemini Flash:** calls ask the model for no "thinking"
  (`thinkingBudget: 0`). With Gemini's default, one reply with a tool call took 17–30 s instead
  of about 1.5 s.
- **Limits that save credit** (Setup → Conversation):
  - **Length:** the screening template stops at 8 minutes (`max_call_seconds` otherwise; a
    campaign can set its own). A minute before the limit the agent is told to wrap up and offer
    a recruiter callback.
  - **Off-topic:** each time the agent steers back to the purpose it says so (`redirect`);
    the third time in a row it closes politely (`exit: off_topic`, CRM outcome
    `screen_incomplete`).
  - **No purpose left:** after "not interested", "no job", "do not call" or the wrong person,
    the call ends within 45 s (`quick_close_s`).
  - **Cost:** each call's estimate = minutes × `cost_per_minute` + voice characters × `costs.tts_per_1k_chars`
    + model tokens × `costs.llm_input_per_m` / `llm_output_per_m`.
    - At `per_call_cost_cap` the call ends politely.
    - At `daily_cost_cap` no new outbound calls start until midnight; an alert goes out at
      80 % and at 100 %.
    - Test calls count too: they cost the same as any other call.
- **No invented figures** (`voip.guard`): before each sentence is spoken, any pay ("£15 an hour",
  "£25k a year"), working hours ("37.5 hours a week", "12-hour shifts") or date ("the 1st of
  March") in it must appear in what the agent knows on this call:
  - the vacancy's ROLE FACTS from the CRM;
  - the knowledge it looked up;
  - the caller's own words;
  - a tool's result;
  - the next two weeks of the calendar.

  If it doesn't, the caller hears "I don't have that exact figure in front of me, but the
  recruiter will confirm it". The original sentence is shown under **Not said** in the call's
  debug view, and the call summary counts it. If a blocked figure is right, add it to the
  vacancy in the CRM or to Knowledge.
- **Campaigns** (the Campaigns page): automatic calling of one vacancy's candidates, from
  the CRM's `campaigns/queue` (nearest first; the CRM leaves out the blocked, the not
  interested, CVs already sent and so on).
  - **Create:** search the CRM's open vacancies, see how many candidates fall within the
    radius and why the others are left out, then create the campaign. It starts **off**.
  - **When it dials:** only when every one of these holds:
    - the phone agent is on, and **Stop all** isn't pressed (also
      `xplogent voip campaigns stop-all`);
    - it's inside the calling hours;
    - the campaign's and today's spending caps aren't reached;
    - there are fewer than "calls at once" calls in progress, and fewer than "new calls a minute"
      started in the last minute.
  - **Checks right before each call:**
    - the CRM again (do not call, not interested, not looking for work);
    - the do-not-call list;
    - TPS (below);
    - the CRM's dial lock, so no recruiter rings the same person at the same moment. Locked
      means it's tried again in 2 hours.

    If the CRM or TPS can't answer, nothing is dialled. If the campaign's own line refuses
    the call (wrong SIP password, line switched off) or hasn't registered yet after a
    restart, the candidate is put back untouched (no attempt used) and a `campaign_line`
    alert says what to fix.
  - **Results:**
    - no answer, busy, voicemail or the callee hanging up → tried again later, 3 tries over
      about 3 days by default (gaps of 2, 22 and 24 hours, moved into calling hours). The last
      try is sent to the CRM with `final_attempt`;
    - an agreed callback is dialled at its time;
    - anything else is final.

    Unanswered tries are logged as calls too, so the CRM sees every attempt.
  - **Never more than 3 campaign calls to one person in 7 days, across all campaigns.**
- **TPS screening** (Campaigns → TPS screening):
  - **Cold campaigns:** always screened, and they can't be switched on until an admin has
    confirmed the legal basis (recorded in the audit log).
  - **Other campaigns:** screened when "screen every campaign" is on.
  - Results are kept for 28 days. A number registered with TPS or CTPS is skipped. If the
    screening service can't answer, the number is not dialled and you get an alert.
  - **Wiring a service:** it receives `POST {"numbers": ["+447…"]}` with the key
    (`XPLOGENT_TPS_API_KEY`) as a bearer token, and answers
    `{"results": {"+447…": {"tps": false, "ctps": false}}}`. A provider with another format
    needs a small proxy in front of it.
- **Media and signalling are bound to the call** (`voip.sip.rtp_source`,
  `voip.sip_extension.rtp_source`):
  - **Audio:** call audio and keypad tones are only accepted from the address in the call's
    SDP or from its SIP peer (any port, so NAT keeps working). The port is learnt once; after
    that, packets from anywhere else are dropped and counted in the call's debug view. A
    re-INVITE with new SDP moves the audio. `sdp` is stricter (exact address and port);
    `any` restores the old first-packet-wins behaviour, for unusual NAT set-ups.
  - **Signalling:** BYE, CANCEL, ACK, re-INVITE, NOTIFY and other in-dialog requests must come
    from the call's peer (or a trusted trunk address) and carry the dialog's tags. Anything
    else gets `481` and the call carries on.
- **Alerts** (Setup → Alerts): paste a Slack or Teams incoming-webhook address (it's stored
  as the secret `XPLOGENT_ALERT_WEBHOOK_URL`). You're told when:
  - 5 calls in a row fail (a busy line or no answer doesn't count);
  - the CRM hasn't answered for 5 minutes;
  - calls were cut off because the server stopped.

  At most one alert of each kind every 15 minutes (`voip.alerts.min_gap_minutes`). After a
  restart, calls that were cut off are marked `interrupted`, and their transcript so far goes to
  the CRM.
- **Test call in the browser**: talk to the agent exactly as a caller would, typing or with
  the microphone, hearing its real voice and seeing the tools it uses. **Start test call** asks
  for the microphone straight away. Browsers only allow the microphone on HTTPS or `localhost`:
  over `http://<server-ip>` it is off (typing still works). Either set up HTTPS
  (`sudo xplogent-docker https your.domain`), or open the dashboard through an SSH tunnel
  (`ssh -L 8765:localhost:8765 you@server`, then `http://localhost:8765`). If the voice fails
  (for example OpenAI voice with no OpenAI key), the panel says so once and the call carries on
  as text; "the agent is thinking" shows while a reply is on its way.
- **Run checks** (in the test-call card): tests every link of a call one by one, with the time
  and, when something fails, the reason and the fix:
  - the call model, sent the way a call sends it (with a tool); for OpenRouter it also shows
    your free requests used today;
  - the backup model;
  - the voice;
  - hearing: the voice's audio transcribed back, with the share of words recognised;
  - your microphone (HTTPS and permission);
  - the live connection (WebSockets through any reverse proxy).
- **Test this model** (Calls → Model for calls) and **Test key** (Settings → API keys) run the
  same model test. Typical answers:
  - "busy at Google AI Studio (shared free pool), not a problem with your key";
  - "the API key was refused";
  - "all 50 free-model requests for today are used". OpenRouter allows 20 requests a minute
    and 50 a day on free models; buying $10 of credits raises that to 1,000 a day.
- **Call me**: rings your phone. Test calls are marked "test", not counted in the stats, and
  never change a contact or the do-not-call list. Because they skip the calling hours, they
  are fenced in:
  - they only ring your **test numbers** (listed under Call me, `voip.test_numbers`; adding or
    removing one is audited), the PBX test extensions (`sip_extension.test_callers`), or a
    short internal extension on a SIP line (2–6 digits);
  - at most `voip.test_calls_per_day` a day (default 30);
  - the do-not-call list and the daily cost cap still apply;
  - the AI never dials 999, 112, 911 or 000, on any line.

## Debugging a call

Open any call in **Calls** (live or finished) and press **Debug this call**:

- **Turns**: per turn, speech-to-text ms, model ms (to the first sentence), voice ms (to the
  first audio) and the total from "caller stopped talking" to "caller hears the agent", which
  provider served each stage, any fallback (e.g. `tts:fallback`, `stt:stream->batch`,
  `llm:backup`) and the exact error when a stage failed.
- **Timeline**: answered, greeting, each line said, interruptions, keys, transfer attempts and
  results, why the call ended.
- **SIP messages** (SIP calls): the INVITE/100/180/200/ACK/BYE ladder with key headers on hover.
  Login headers (`Authorization`, `Proxy-Authorization`) are never stored.
- **Audio (RTP)**: codec, far end, packets in/out, loss, late packets, jitter, silence filled
  in, keypad events. **Telnyx events** for Telnyx calls.

**Download debug bundle** saves one JSON file for a bug report: the call, transcript, all of
the above and a config snapshot with secrets removed (no audio). Each download is in the audit
log. From a terminal: `xplogent voip debug <call-id>` (or `--json`). Diagnostics are kept as
long as recordings (`voip.recording.retention_days`).

## Backup model

If the call model's server is down or rate-limited, the backup model answers instead
(Settings → Backup model), so calls aren't dropped. It can be any model: best one on a
different provider (for example a Gemini or free OpenRouter model when calls run on your Ollama
server, or a model on your Ollama server when calls run on OpenRouter). Nothing runs on the
Xplogent server itself.

## Cost control

Per-minute cost is roughly carrier + the LLM you choose. Pick a small, fast model in
`voip.model`. Local speech removes the speech charges. `voip.cost_per_minute` is your own
estimate, shown per call.

## Safety nets: what doesn't depend on the model

A slow or forgetful model must not lose these, so Xplogent listens for them itself:

- **"Take me off your list", "don't call me again":** recorded as do-not-call straight away. In the
  standard mode the agent gives a fixed apology and ends the call; it never argues.
  "Don't call me before five" is not an opt-out.
- **"I'll put you through now":** if the agent says it, the transfer happens, even if the model
  forgot to ask for it.
- **"Put me through" or "a real person, please":** done at once in the standard mode, if someone can take
  the call and no required detail is missing. "Can I speak to someone about a job?" still goes to the agent.
- **"Put me through" or "ring me next week", and the call ends first:** the person goes on the
  recruiters' callback list with their own words, instead of being redialled as unanswered.
- **"Not interested" or "wrong number", and they hang up:** recorded as that, so they aren't redialled.
- **A slow reply:** after `voip.thinking.say_after_s` seconds (4; 0 = off) the agent says "One moment,
  please." instead of leaving silence.

## Safety defaults

- The agent states it is an AI and that the call is recorded (or, with recording off,
  transcribed). The system keeps this true whatever the greeting says: while recording is on,
  "transcribed" becomes "recorded" and a greeting that mentions neither gets "This call is
  recorded." in front.
- It answers only from the knowledge base, playbook and customer record; otherwise it offers a
  callback or a human.
- "Stop calling me" → the number is added to the do-not-call list; dialing such a number is refused.
- Calls are capped by `voip.max_call_seconds` and end after prolonged silence.

Check recording, AI-disclosure, consent and calling-hours rules for your country before going
live, especially before outbound calling. This is engineering documentation, not legal advice.

## The agent layer (disclosure, silence, fields, templates, CRM)

- **AI disclosure (`voip.disclose_ai`, default on).** The disclosure sentence is
  injected by the system in front of the greeting whenever the greeting text
  doesn't already contain it — editing the greeting can never silently remove
  it. The greeting itself is spoken once by the engine and is not part of the
  model's prompt; the model is instructed not to greet again.
- **Silence (`voip.silence`).** A quiet caller gets at most `max_prompts` short
  prompts ("Are you still there?" …), then a polite goodbye and hangup.
- **Mandatory fields (`voip.fields`).** Declare fields the call must capture —
  e.g. a callback number with `validator: phone, require_confirmed: true`.
  Values are validated and normalised (phone → E.164), the model gets a
  per-turn checklist, and **`end_call` is refused** while a required field is
  missing or a number hasn't been read back and confirmed. The only closes
  without them are explicit exit paths (`refused`, `hung_up`, `wrong_party`)
  or a do-not-call / not-interested outcome, recorded on the call.
- **Dynamic variables.** Greeting, persona and playbook may use
  `{{caller_name}}`, `{{role}}`, `{company}`, contact fields, etc.
- **Templates (`voip.template`).** `kingsbury_inbound` and
  `kingsbury_outbound_screener` ship a greeting, playbook and field schema for
  UK recruitment, plus a scoring rubric (right-to-work gate; must-haves 40 /
  commute 20 / shifts 20 / experience 20; a pay mismatch flags, never scores).
  A template only applies to calls in its own direction (the inbound one to
  inbound calls, the screener to outbound calls); other calls use your own
  greeting and playbook. Pick one in Calls → Call agent.
- **CRM (`voip.crm`).** On call end, a signed (HMAC-SHA256) `call.completed`
  webhook is POSTed with outcome, summary, field completeness and the
  transcript. The summary is stored in the database first (an outbox), then sent (3 quick
  tries). If the CRM is down, it is retried after 1, 5 and 15 minutes, then hourly, also
  across restarts; after 10 tries it is marked **gave up**, an alert goes out, and **Resend**
  starts again. Summaries older than 7 days are only sent by hand. The CRM dedupes on
  `call_id`, so a retry never adds a second note. Delivery log at
  `voip/crm_deliveries.jsonl`. Nothing is sent until the API token is set
  (Calls → Call agent, stored encrypted as `XPLOGENT_CRM_API_TOKEN`); **Send
  test** posts a sample. Each call row shows its delivery (`CRM sent` / `retrying` /
  `failed` / `skipped`); a failed or skipped one has a **Resend** button that sends the
  exact same summary again (the receiver dedupes on `call_id`). Before answering (while it rings) and before dialling, the
  agent also asks the CRM who the number is (signed `contact-lookup`, 1.5 s max, fails
  open to local contacts; the CRM's `do_not_call` blocks dialling). See
  `docs/crm-laravel.md`.
  A manual call to a candidate the CRM knows takes the CRM's dial lock, as campaign calls do:
  if a recruiter holds it, the call is refused with their name; if the CRM can't answer, the
  call goes ahead with a warning (a person chose to call; campaigns stop instead). The lock
  is freed when the call ends or doesn't connect, and only by the same lease's token.
  **From the CRM:** the CRM's Agent call page can ask the AI to call a candidate about a
  vacancy (`POST /voip/crm/dial`, signed with the same CRM token, each request accepted once).
  The call follows the same rules as Call now. See `docs/crm-laravel.md`.
  **CRM address:** plain `http://` is fine when the CRM is on this machine or your local
  network (a private address such as `http://192.168.1.20`, a machine name such as
  `http://crm-server`, or a `.local`/`.lan` name). Across the internet it must be `https://`,
  so the API token and candidate data never cross the internet unencrypted. If your CRM has
  an internal name that looks public (`crm.mycompany.co.uk` resolving to a LAN address), set
  `voip.crm.allow_http: true`. Redirects are never followed, so a redirect answer shows as an
  error: put the final address in the settings instead.
- **Knowledge gaps.** Questions the knowledge base couldn't answer are logged
  to `voip/knowledge_gaps.jsonl` (size-capped) and ranked in Calls → Call
  agent — that list is what to teach the agent next.
