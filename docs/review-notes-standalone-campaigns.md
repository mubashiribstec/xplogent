# Review notes: standalone campaigns (no CRM)

Brief: `Xplogent_standalone_campaign_prompt.md` (7 Dec 2026). Branch
`claude/custom-ai-agent-framework-wxq891`, built on `4c42dcf`. Not merged to `main`; that is
for the reviewer and the owner.

## Owner decisions taken during planning
- **2 dials a day:** this cap applies to **upload campaigns only**. CRM campaigns are unchanged
  (their default gaps of 2 h, 22 h and 24 h rarely allow a third dial on the same day anyway).
- **Knowledge base on outreach calls:** it stays **available** for general company questions.
  Any job question is still transferred, never answered (OUTREACH rules in `brain.py`).

## Follow-up (scripts, testing): owner decisions
The owner's request: the Kingsbury nurses script, Test a campaign, and the knowledge base on calls.

**Decisions:**
- **Someone else answers:** the agent asks their name and offers them the same opportunity. It
  never mentions the candidate's details. This replaces "apologise and end" for outreach calls
  only; CRM campaigns keep IDENTITY_RULES.
- **Call length:** follow the script with short replies (1–2 sentences each) and no total cap.
  The per-campaign "Most sentences per call" is off by default. This replaces the earlier fixed
  4–6.
- **Knowledge base:** company questions only. Job questions still go to a colleague.

**Built:**
- campaign fields `agent_name`, `opening` and `max_sentences`;
- `render_script` placeholders;
- `outreach_opening`, where the AI and recording disclosure can't be dropped;
- the shared `campaign_brief`;
- **Test a campaign:** the browser test (outbound, the campaign brief) and
  `POST /voip/campaigns/{id}/test-call` (`dial(test=True)`). Neither has a campaign item, a CRM
  lookup or a dial lock, and neither counts.

**Fixed along the way:** a browser test rejected short transfer numbers (`201`), so a campaign
test never showed the transfer. `build_session` now treats the browser transport like SIP for
the transfer number, since it is only simulated there.

## What was found in the code before building
1. **The dialler stalled with the CRM off.** `_dial_item` ran `crm.lookup` first and returned
   "stop" when it wasn't OK, which is always the case with the CRM off. Upload items now go
   through `_dial_upload_item`, which never calls the CRM.
2. **With the CRM on, an upload campaign would have talked to the CRM:**
   - the lookup and dial lock in `service.dial`;
   - the summary in `finalize_call`;
   - `log_unanswered_call`;
   - `recover_interrupted_calls`;
   - the unlock in `advance`.

   All of these were gated only on `crm_enabled`. They now also check `brief.no_crm`, which the
   upload stamps on every item and the dialler on every dial. Manual resend refuses these calls
   too.
3. **De-duplication.** `campaign_items` is `UNIQUE(campaign_id, applicant_id)`, and uploaded rows
   have no applicant (NULLs never collide), so de-duplication is done in code: against the file
   and the campaign's existing numbers.
4. **Recruiter callbacks were stored nowhere locally.** Only AI callbacks reached
   `scheduled_callbacks`. The table now has `who` and `name`. `due_callbacks` (the auto-dial
   source) reads `who='ai'` only, and a test proves a due recruiter callback is not dialled.
5. **Not used (left alone):** a campaign's `template` column is stored, but `build_session` uses
   the global `voip.template`. This is the CRM campaign path, which the brief says not to change.
   Worth a separate decision.

## Choices worth checking
- **Short numbers in uploads.** The brief says "short PBX extensions pass through", so any 2–6
  character `[0-9*#]` value is accepted as an extension. The CRM's own `toE164` accepts only the
  listed test extensions. A stray "12" in a sheet is therefore an "extension" here. Tighten this
  to `voip.test_numbers` if the owner prefers.
- **Excel's dropped zero.** A 10-digit number starting 1, 2, 3 or 7 with no `+` (Excel's
  `7700900123`) is read as UK and gets its leading 0 back. This goes slightly beyond the CRM
  rule, and is documented in `upload.to_e164`.
- **Transfer number required.** An upload campaign must have `transfer_to`, because every
  outreach call transfers on interest. A short `transfer_to` (`201` / `600`) is refused on the
  Telnyx line, which can't route it; an E.164 number works there.
- **Outreach calls:**
  - no call template and no `voip.fields`, since required fields would block `end_call` in a
    4–6 sentence call;
  - the trained playbook is still added;
  - `max_call_seconds` defaults to 240 for upload campaigns.
- **Sentence budget.** The brain counts its own sentences (the opening line counts as 1). From
  4 on, the prompt says "close now"; at 6, "end the call now". This steers the model; it doesn't
  cut it off. Voice Agent and realtime modes get the rules but not the running count (their
  prompt is set once).
- **Recruiter callbacks from any call**, including CRM and inbound calls, are now also listed
  locally. This is additive: the CRM still gets its summary as before, and nothing dials these.
  "Mark called" sets the status to `done`.
- **New dependency:** `openpyxl` 3.1.5, plus `et-xmlfile` 2.0.0. It is in the `voip` extra and
  pinned by hand in `requirements/server.lock`; nothing else in the lock moved.
- **xlsx safety:**
  - the 5 MB cap is checked before parsing;
  - the zip must contain a worksheet and be at most 50 MB unpacked;
  - `read_only` / `data_only` (formulas are never evaluated, cells are kept as text);
  - row cap 10,000;
  - every problem is a 400 with a reason.

## Not verifiable here (needs the live system)
- A real dial to a test extension, and a REFER to `201` and to queue `600` on the owner's
  FreePBX. Tested here against the SIP test PBX: the REFER goes to `sip:201@…` and `sip:600@…`.
- Whether a real model keeps to 4–6 sentences. Tested with a scripted model: the rules and the
  budget are in the prompt, and a scripted conversation transfers on interest within 5 sentences.

## Tests
`tests/test_standalone_campaigns.py` (43 cases):
- the number rule;
- CSV and xlsx parsing;
- bad files (wrong type, corrupt, empty, too large, no header, binary);
- upload API counts;
- enable rules for upload and CRM campaigns;
- dialling with the CRM on (zero CRM requests) and off;
- the 2-a-day cap;
- outbox empty for ended, unanswered and interrupted upload calls (a CRM call still queues);
- outreach prompt and budget;
- the scripted short call with transfer;
- SIP REFER to 201 and 600;
- the E.164 path unchanged;
- recruiter callbacks listed and never auto-dialled.

The existing CRM campaign tests (`tests/test_dialler.py`) pass unchanged.
