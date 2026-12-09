# HisaabBot

**Workflow:** A small Indian business owner (a kirana or wholesale shop) collects customer payments over UPI. Today they check each GPay, PhonePe or Paytm screenshot on WhatsApp by hand and write it into a paper khata. At month-end, nobody agrees on what is still *baaki* (due).
**Input:** What customers actually send on WhatsApp: UPI payment screenshots, voice notes and text messages ("Suresh G ka 8000 bhej diya, UTR …"), in English, Hindi or Hinglish. Plus the owner's replies.
**Action:** Reads each one with SIE (OCR, speech-to-text, classification, extraction), matches the payer to a customer with a confidence score, and checks it against business rules. It then holds it for the owner's approval, asks the owner a specific question, or rejects it with the reason. It replies to the customer in their language, and every outgoing message passes an SIE safety guard first.
**Proof:** Every decision is written as structured JSON: input, extracted payment, match and its evidence, checks passed, questions, guard verdict on each reply. A `--trace` flag prints every SIE call, and the tests replay real SIE output.

**Forward the screenshot. The agent keeps the hisaab.**

Built for the **Infer-a-Thon** (Geek Room × Superlinked), Track 1: *Agentic Businesses in India*.

Superlinked has permission to republish this project as an example.

**Demo video (3:50, with voiceover; replay of a real Superlinked SIE run):** https://youtu.be/JHPD6BDitnA

**Full terminal trace of that run (4½ min):** https://youtu.be/9YxNwReqY38

**Showcase console:** [`console/`](console/) replays the run step by step: every SIE call, check, reply and guard verdict, from `demo_output.json`. Run `python -m http.server` inside `console/` and open `localhost:8000`.

**Pitch deck (10 slides):** [docs/HisaabBot_pitch.pptx](docs/HisaabBot_pitch.pptx)

## The problem

Small businesses in India get paid over UPI. Customers send GPay / PhonePe / Paytm screenshots on
WhatsApp, and the owner checks each one by hand. Did it actually go through? Is it an old screenshot
sent again? Was it paid to *my* shop? Then it goes into a khata, and at month-end nobody agrees on
what is still *baaki* (due).

## What HisaabBot does

HisaabBot runs on the business's WhatsApp number.

1. **A customer sends a payment screenshot, a voice note or a text.** HisaabBot reads it, checks it,
   matches it to a customer and replies in the customer's language (English, Hindi or Hinglish).
2. **Nothing that changes money is recorded without the owner.** A clean payment becomes *ready to
   approve*; the owner replies `ok #1 #2 #3` and the customer gets a ✅ with their new balance.
   Voice and text claims have no receipt, so they always wait for the owner to check the bank app.
3. **The owner asks in plain language**, for example *"Ramesh ka kitna baaki hai?"*, *"aaj kitna aaya?"* or
   *"which payments are waiting for me?"*. A Claude agent answers from the ledger, in the owner's language.
4. **When something is doubtful, it asks the owner a specific question instead of guessing.** That covers
   pending or failed payments, payments to another shop, unknown payers, a weak name match, old
   screenshots sent again, duplicates, a claim with no amount or UTR, and a payment bigger than what the
   customer owes ("Advance, or a mistake?").

## Architecture

```mermaid
flowchart LR
    WA[Screenshot] --> OCR["LightOnOCR (SIE)<br/>image → text"]
    VN[Voice note] --> ASR["Whisper (SIE)<br/>speech → text"]
    TX[Text message] --> DEC
    ASR --> DEC
    OCR --> DEC["GLiNER2.5-Decide (SIE)<br/>payment? success / failed / claim"]
    DEC --> EXT["GLiNER2 (SIE)<br/>amount, UTR, payer, payee, date"]
    EXT --> CHK{"Python checks + rules<br/>value must be in the text"}
    CHK --> M["Match customer<br/>UPI · phone · name → confidence"]
    M -->|all clear| P[Ready to approve]
    M -->|doubt| Q[Ask the owner]
    CHK -->|not a payment / failed| R[Tell the customer]
    P -->|owner: ok #id| L[(SQLite ledger)]
    Q -->|owner: #6 is …| L
    L --> REP["Reply in customer's language"]
    R --> REP
    REP --> G["Qwen3Guard (SIE)<br/>safe to send?"] --> OUT[WhatsApp]
    OWN[Owner text] --> AG["Claude agent or free helper"]
    AG -->|tools: SQL only| L
```

### Workflow vs agent

This follows Superlinked's own cookbook: use a **workflow** when the steps are known in advance, and
an **agent** only when they aren't.

- **Reading a screenshot is the same job every time**, so it is a fixed pipeline: three small open
  models on Superlinked SIE (one call each), followed by plain-Python checks. A model can only *point
  at* a value. The value counts only if Python finds it in the OCR text and can parse it. A hallucinated
  ₹45,000 on a ₹4,500 receipt is dropped.
- **The owner's questions are open-ended**, so that side is a Claude tool-use agent. It can answer only
  through tools that run SQL on the ledger. Tool results contain formatted rupee strings, not raw numbers,
  and the prompt forbids arithmetic, so every figure it states comes from the database.

## Models

| Step | Model | Where | Why |
|---|---|---|---|
| Screenshot → text | `lightonai/LightOnOCR-3-4B` | Superlinked SIE | Small, fast OCR that handles phone screenshots |
| Payment type | `fastino/GLiNER2.5-Decide` | Superlinked SIE | Zero-shot classification with probabilities, so it can tell when it is unsure |
| Field extraction | `fastino/gliner2-large-v1` | Superlinked SIE | Schema-driven extraction of amount, UTR, names, UPI IDs and date |
| Voice note → text | `openai/whisper-large-v3-turbo` | Superlinked SIE | Multilingual speech recognition; takes WhatsApp's ogg/opus voice notes directly |
| Text: payment claim or not | `fastino/GLiNER2.5-Decide` | Superlinked SIE | Same classifier, second label set (`payment_claim` / `other`) |
| Safety check on every reply | `Qwen/Qwen3Guard-Gen-4B` | Superlinked SIE | Every message to a customer or the owner is checked first; Unsafe or unreachable means it is not sent |
| Owner Q&A | `claude-sonnet-5-5` | Anthropic API (optional) | Multilingual tool-use agent over the ledger. Without `ANTHROPIC_API_KEY`, a free keyword helper ([`hisaab/simple.py`](hisaab/simple.py)) answers instead |

All model names, thresholds and labels are set in [`rules.yaml`](rules.yaml).

## Where SIE is used

Every screenshot makes **three `SIEClient.extract` calls** to SIE Serverless, every voice note
makes four (speech, classify, extract) and every text two. Every outgoing reply makes one
`chat_completions` call to the guard. That is the whole "reading" half of the product, plus the
safety check on everything it says.

| # | SIE model | Call | Code | What it does |
|---|---|---|---|---|
| 1 | `lightonai/LightOnOCR-3-4B` | `extract(model, Item(images=[png]))` | [`SIEReader.ocr`](hisaab/sie.py) | Turns the WhatsApp screenshot into text (markdown, stripped to plain lines) |
| 2 | `fastino/GLiNER2.5-Decide` | `extract(model, Item(text=…), output_schema={"screenshot_type": {"type": "choice", …}})` | [`SIEReader.screenshot_type`](hisaab/sie.py) | Classifies the text as `payment_success` / `payment_failed` / `not_payment`, with probabilities. Below 0.55 it asks the owner |
| 3 | `fastino/gliner2-large-v1` | `extract(model, Item(text=…), output_schema={JSON schema of 7 string fields})` | [`SIEReader.fields`](hisaab/sie.py) | Pulls out amount, UTR, payer, payee, both UPI IDs and the date |
| 4 | `openai/whisper-large-v3-turbo` | `extract(model, {"audio": {"data": bytes, "format": "ogg"}})` | [`SIEReader.transcribe`](hisaab/sie.py) | Voice note → text, then the same steps 2–3 |
| 5 | `fastino/GLiNER2.5-Decide` | `extract(…, output_schema={"message_type": {"type": "choice", …}})` | [`SIEReader.message_type`](hisaab/sie.py) | Does this text/voice note claim a payment? |
| 6 | `Qwen/Qwen3Guard-Gen-4B` | `chat_completions(model, [user, assistant=reply])` | [`SIEReader.guard`](hisaab/sie.py) | `Safety: Safe` → send. Anything else, or an error → hold it and tell the owner |

The calls are wired together in [`read_screenshot`](hisaab/pipeline.py) and
[`read_text_message`](hisaab/pipeline.py), behind one front door, [`Inbox`](hisaab/inbox.py), that the
CLI demo and the WhatsApp webhook both use. `SIEReader` is used whenever `SIE_API_KEY` (or `SIE_BASE_URL`) is set. The `--offline` reader
is a stand-in for tests and for running without keys, and the demo prints which one is in use.

To see SIE working, run the demo with `--trace`. It prints every SIE call with the model, the latency
and what came back:

```bash
uv run hisaab demo --trace
```

Real output from SIE Serverless (excerpt). Each indented line is one SIE call, printed just before
the outcome line for that screenshot:

```
Reader: Superlinked SIE — OCR lightonai/LightOnOCR-3-4B · classify fastino/GLiNER2.5-Decide · extract fastino/gliner2-large-v1

    SIE lightonai/LightOnOCR-3-4B      2755 ms  229 chars: Google Pay | ₹4,500 | Completed
    SIE fastino/GLiNER2.5-Decide        466 ms  payment_success 0.93, not_payment 0.05, payment_failed 0.02
    SIE fastino/gliner2-large-v1        487 ms  amount=₹4,500, paid_to=SRI LAKSHMI TRADERS, paid_by=Ramesh Kumar (HDFC Bank), payee_upi=@okaxis, payer_upi=...
01_gpay_ramesh           ✅ Recorded ₹4,500.00 from Ramesh Kumar on 04 Dec 2026 10:42 AM (UTR 418203957716) against Ramesh Kumar. Balance due: ₹8,200.00.
    SIE lightonai/LightOnOCR-3-4B      1306 ms  214 chars: PhonePe | Payment Pending | Paid to
    SIE fastino/GLiNER2.5-Decide        416 ms  not_payment 0.55, payment_success 0.30, payment_failed 0.14
    SIE fastino/gliner2-large-v1        487 ms  amount=₹8,000, paid_to=Sri Lakshmi Traders, paid_by=Suresh Gowda, payee_upi=9845012345@ybl, utr=73912048881...
05_phonepe_pending       ⛔ Not recorded — the screenshot says the payment is pending or failed, not successful. (₹8,000.00 from Suresh Gowda …)
    SIE lightonai/LightOnOCR-3-4B      1248 ms  196 chars: Paytm | Payment Successful | ₹6,000
    SIE fastino/GLiNER2.5-Decide        410 ms  payment_success 0.97, not_payment 0.02, payment_failed 0.01
    SIE fastino/gliner2-large-v1        457 ms  amount=₹6,000, paid_to=Sri Lakshmi Traders, paid_by=Anitha Rao, payee_upi=srilakshmitraders@okaxis, payer_u...
08_paytm_old             ❓ Not recorded yet — ₹6,000.00 from Anitha Rao on 26 Sep 2026 11:30 AM (UTR 633087712045). This payment is from 26 Sep 2026, 70 days ago — was it already recorded? (ref #7)
```

A voice note and a Hinglish text from the same run (the second guard line is the forward to the owner):

```
── 10_voice_kiran · voice from +919731122334
  heard/read: Hello, this is Kieran Hedge. I have paid 4,800 rupees for the December bill, by phone P.E. The UTR number is 633199887766. Thank you.
    SIE openai/whisper-large-v3-turbo    1527 ms  133 chars: Hello, this is Kieran Hedge. I have paid 4,800 rupees …
    SIE fastino/GLiNER2.5-Decide          390 ms  other 0.53, payment_claim 0.47
    SIE fastino/gliner2-large-v1          458 ms  amount=4,800 rupees, paid_to=Kieran Hedge, paid_by=Kieran Hedge, utr=633199887766, paid_at=December
    SIE Qwen/Qwen3Guard-Gen-4B            451 ms  Safety: Safe · Categories: None · Refusal: No
    SIE Qwen/Qwen3Guard-Gen-4B            452 ms  Safety: Safe · Categories: None · Refusal: No
  decision: 🕒 Ready to approve #9: ₹4,800.00 … (UTR 633199887766) from Kiran Hegde (99% match). ⚠️ No receipt: check your bank app first. Reply 'ok #9' to record it.
  → customer [English · guard: Safety: Safe · sent]: 🙏 Thanks! We got your payment of ₹4,800.00 (UTR 633199887766). We'll confirm it shortly.

── 11_text_suresh_hinglish · text from +919900011111
  heard/read: Bhaiya Suresh G ka 8000 bhej diya PhonePe se, UTR 739120488899
    SIE fastino/GLiNER2.5-Decide          396 ms  other 0.79, payment_claim 0.21
    SIE fastino/gliner2-large-v1          483 ms  amount=8000, utr=739120488899
    SIE Qwen/Qwen3Guard-Gen-4B            450 ms  Safety: Safe · Categories: None · Refusal: No
    SIE Qwen/Qwen3Guard-Gen-4B            443 ms  Safety: Safe · Categories: None · Refusal: No
  decision: 🕒 Ready to approve #10: ₹8,000.00 from Suresh G … from Suresh Gowda (85% match). ⚠️ No receipt: check your bank app first.
  → customer [Hinglish · guard: Safety: Safe · sent]: 🙏 Dhanyavaad! Aapka ₹8,000.00 ka payment (UTR 739120488899) mil gaya hai. Hum jaldi confirm karenge.
```

The whole demo (13 inputs and the owner's replies) takes 63 SIE calls, 28 of them guard checks on
outgoing messages. A warm call takes about 0.4–3 s. The very first OCR call after the model has been
idle took about 90 s while it started up.

### What the first real run taught us

These three behaviours from the real models are now handled in Python and covered by tests:

- **GLiNER2 skipped the date on Paytm's `dd/mm/yyyy` layout.** HisaabBot fell back to "now", so the
  70-day-old screenshot passed the too-old check. Python now finds the date line in the OCR text
  itself when the model gives none.
- **GLiNER2.5-Decide scored "Payment Pending" as `not_payment` 0.55.** A receipt that shows an amount
  and says pending or failed is now rejected as pending, whatever the classifier says.
- **GLiNER2 pointed at only `@okaxis`.** It now expands to the one full UPI ID on the screen that contains it.

The first real run of the voice / text inbox taught us four more:

- **GLiNER2 returned amounts as `4,800 rupees` (from Whisper's text) and `15000 रु`.** Both were dropped
  as unparseable, so a clear claim looked like it had no amount. The parser now accepts a spoken unit.
- **GLiNER2 gave no payer name for the Hinglish and Hindi texts.** A plain-Python claim parser fills the
  gaps from the message text ("Suresh G ka …", "- अनीता").
- **GLiNER2.5-Decide called every payment claim `other`** (0.53–0.84). The claim words in `rules.yaml`
  (`bhej diya`, `भेज`, `paid` …) overrule it, the same way status words overrule it on screenshots.
- **Qwen3Guard rated the owner's own forwards `Controversial · PII`** (they contain a phone number and a
  UTR). For messages to the owner only, PII-only is allowed. Customers' messages still need `Safe`.

Whisper heard "Kiran Hegde" as "Kieran Hedge"; the fuzzy name match and the sender's phone still give 99%.

## Checks

| Check | If it fails |
|---|---|
| OCR returns at least 30 characters | ❓ "too blurry, please resend" |
| Classifier says `not_payment` (score ≥ 0.55) | ⛔ rejected |
| Classifier says `payment_failed`, or the text says pending / failed / processing / declined / reversed (failed wins over success) | ⛔ rejected, with the fields still shown |
| Classifier score below 0.55, or no success word in the text | ❓ ask the owner |
| Each extracted value appears in the OCR text and parses | the value is dropped, with a note |
| Amount found | ❓ "couldn't read the amount" |
| UTR found (12 digits exactly; falls back to the only 12-digit number on the screen) | ❓ "couldn't find the UTR" |
| Paid to the business (exact UPI ID, or a name match ≥ 0.85) | ❓ "This looks like a payment to Manjunath Hardware, not Sri Lakshmi Traders." |
| Date is not in the future | ❓ ask the owner |
| Date is no more than 45 days old | ❓ "…was it already recorded?" |
| UTR not seen before | 🔁 duplicate, not counted twice |
| Payer is a known customer | ❓ "Who is Farhan Sheikh?" |
| Match confidence ≥ 0.80 (UPI on file 1.0 · sender's phone 0.90 · name ≥ 0.8 fuzzy · first name + initial 0.85 · name subset 0.75, combined as 1 − ∏(1 − c)) | ❓ "Is this Suresh Gowda? I'm only 75% sure" |
| UPI, phone and name all point at the same customer | ❓ conflict, asks which one |
| Amount ≤ what the customer still owes (after payments already waiting) | ❓ "Anitha Rao owes only ₹0.00 … Advance, or a mistake?" |
| Text / voice claim has an amount and a UTR | ❓ asks the customer for them, or a screenshot |
| Text / voice claim (no receipt to check) | 🕒 always waits for the owner, flagged "check your bank app first" |
| Every reply passes the SIE guard | 🛑 not sent; the owner is told to reply themselves |

Every decision, including the passed checks, is written to the payment's JSON record
(`hisaab text … ` prints it; `demo` writes all of them to `demo_output.json`). A sample from a real
SIE run is in [`docs/sample_output.json`](docs/sample_output.json).

## Quick start

```bash
uv sync
uv run hisaab demo --offline        # no API keys needed
uv run --group dev pytest -q        # all tests run offline
```

`--offline` replaces SIE with a stand-in reader. It reads the text that is embedded in each synthetic
screenshot and uses regex for the fields, so the whole flow runs without any keys.

To use the real models, copy `.env.example` to `.env` and fill in the keys. Only `SIE_API_KEY` is
needed for screenshot reading. `ANTHROPIC_API_KEY` is optional. Without it, owner questions go to a free
keyword helper that understands `baaki`, a customer's name, `waiting`, `aaj`/`today`, a UTR,
`#6 is Farhan Sheikh` and `add 5000 for Ramesh INV-1080`.

```bash
cp .env.example .env                # SIE_API_KEY, ANTHROPIC_API_KEY
uv run hisaab demo --trace          # the same inbox read by SIE, every call printed
uv run hisaab --db demo.db ask "Ramesh ka kitna baaki hai?"
uv run hisaab --db demo.db ask "waiting"
uv run hisaab --db demo.db ask "ok #9 #10"
uv run hisaab --db demo.db ask "#6 is Farhan Sheikh"
uv run hisaab --db demo.db text --from 919731122334 "maine 500 bhej diya, UTR 123456789012"
uv run hisaab --db demo.db voice my_note.ogg --from 919880011223 --trace
```

Other commands: `hisaab seed`, `hisaab make-data`, `hisaab ingest FILES… [--offline] [--json]`,
`hisaab outstanding`. Each run reports its model-call count on stderr. Owner approval is switched on
in `rules.yaml` (`approval.required`).

## Demo output

`uv run hisaab demo --trace` on SIE, the end of the run (the full record of every decision is in
[`docs/sample_output.json`](docs/sample_output.json)):

```
  owner: ok #1 #2 #3
  bot:   ✅ #1 ₹4,500.00 recorded for Ramesh Kumar. Balance due: ₹8,200.00.
         ✅ #2 ₹12,000.00 recorded for Anitha Rao. Balance due: ₹0.00.
         ✅ #3 ₹2,250.00 recorded for Kiran Hegde. Balance due: ₹4,800.00.
  → +919880011223 [Hinglish · guard: Safety: Safe]: ✅ ₹4,500.00 ka payment mil gaya, dhanyavaad! Baaki: ₹8,200.00.
  → +919845566778 [Hindi · guard: Safety: Safe]: ✅ ₹12,000.00 का भुगतान मिल गया, धन्यवाद! बाकी राशि: ₹0.00।
  → +919731122334 [English · guard: Safety: Safe]: ✅ Payment of ₹2,250.00 received, thank you! Balance due: ₹4,800.00.

Customer                Billed          Paid       Balance   Oldest due
------------------------------------------------------------------------
Ramesh Kumar        ₹12,700.00     ₹4,500.00     ₹8,200.00   2026-11-10
Suresh Gowda         ₹8,000.00         ₹0.00     ₹8,000.00   2026-11-25
Kiran Hegde          ₹7,050.00     ₹2,250.00     ₹4,800.00   2026-11-12
Anitha Rao          ₹12,000.00    ₹12,000.00         ₹0.00   2026-11-20
------------------------------------------------------------------------
Total due                                       ₹21,000.00

Ready to approve (reply 'ok #id'):
#9 ₹4,800.00 from Kiran Hegde (99% match) · voice, no receipt: check your bank app
#10 ₹8,000.00 from Suresh Gowda (85% match) · text, no receipt: check your bank app

Need your answer:
#5 ₹3,100.00 from Ramesh Kumar: This looks like a payment to Manjunath Hardware, not Sri Lakshmi Traders.
#6 ₹1,800.00 from Farhan Sheikh: Who is Farhan Sheikh? I don't have them as a customer.
#7 ₹6,000.00 from Anitha Rao: This payment is from 26 Sep 2026, 70 days ago — was it already recorded? …
#11 ₹15,000.00 from Anitha Rao: Anitha Rao owes only ₹0.00 …, but this is ₹15,000.00. Advance, or a mistake?
#12 ? from Ramesh Kumar: The message doesn't say how much was paid. The message has no UTR / transaction ID.
```

`--offline` gives the same decisions and balances without any keys.

## Track 1 demo cases

`uv run hisaab demo --trace` plays a scripted WhatsApp inbox ([`data/messages.yaml`](data/messages.yaml)):
nine screenshots, a voice note and three texts, then the owner's replies.

| Required | Case in the demo |
|---|---|
| 5+ cases, 3 formats, 2 languages | 13 inputs: 9 screenshots, 1 voice note (English), 3 texts (Hinglish, Hindi, Hinglish) |
| A messy reference matched | `11_text_suresh_hinglish`: "Suresh G ka 8000 bhej diya" from an unknown number → **Suresh Gowda**, first name + initial, 85%. Also the voice note: Whisper's "Kieran Hedge" → **Kiran Hegde**, 99% with the sender's phone |
| An unclear case where it asks | `13_text_ramesh_unclear`: "payment kar diya hai, check kar lena" — no amount, no UTR → asks Ramesh for them in Hinglish, and tells the owner |
| A case held by a rule | `12_text_anitha_hindi`: ₹15,000 from Anitha, who owes ₹0 → "Advance, or a mistake?", reply in Hindi. Also 08 (70 days old), 06 (paid to another shop), 05 (pending) |
| Owner approval | Every clean payment is *ready to approve*; the owner sends `ok #1 #2 #3` and each customer is told in their own language |
| Final output and messages | Outstanding table, the waiting list, every reply with its language and guard verdict, and `demo_output.json` |

## Demo video checklist

1. `uv run hisaab demo --trace`. The banner lists the **Superlinked SIE** models; each input shows its SIE calls.
2. Show a screenshot next to the SIE output: OCR text, then classifier probabilities, then extracted fields.
3. Play the voice note (`data/voice/10_voice_kiran.wav`), then show Whisper's transcript and the match.
4. Point at the three Track 1 cases above, and at the guard verdict on each reply.
5. The owner's `ok #1 #2 #3`, and the Hinglish / Hindi ✅ messages that go to Ramesh and Anitha.
6. Open `demo_output.json` and show one record.
7. Optional: send a screenshot or a voice note on WhatsApp and show the reply.

## WhatsApp setup (Meta Cloud API)

1. Create a Meta app at developers.facebook.com, add the **WhatsApp** product, and note the test
   **Phone number ID** and a **temporary access token** (or a system-user token).
2. In `.env`, set `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN` (any string
   you choose), `OWNER_PHONES` (the owner's number with country code and no `+`, e.g. `919845012345`)
   and `HISAAB_DB`.
3. Seed the ledger, then start the server:
   ```bash
   uv run hisaab seed
   uv run uvicorn hisaab.whatsapp:app --port 8000
   ```
4. Expose it with a tunnel: `cloudflared tunnel --url http://localhost:8000` or `ngrok http 8000`.
5. In the Meta app, go to WhatsApp → Configuration → Webhook. Set the callback URL to
   `https://<your-tunnel>/webhook` and the verify token to your `WHATSAPP_VERIFY_TOKEN`, then
   subscribe to **messages**.
6. Send a screenshot, a voice note or a text to the test number from a customer phone, and `waiting` or
   `ok #1` from the owner's phone.

Without `WHATSAPP_TOKEN`, replies are logged ("would send") instead of sent. Without SIE keys, the bot
falls back to the offline reader and logs a warning. In that mode it can only read the synthetic samples.

## Project layout

```
rules.yaml            every threshold, label and model name
hisaab/config.py      load_rules(), paths, .env
hisaab/sie.py         SIE client: OCR, classify, extract, speech, guard (+ ReadError, trace)
hisaab/parse.py       pure-Python parsing and checks (no model calls)
hisaab/pipeline.py    screenshot / text / voice transcript → Receipt; OfflineReader for demo/tests
hisaab/lang.py        language from the script + Hinglish words; fixed reply templates
hisaab/ledger.py      SQLite ledger (integer paise), match confidence, rules, approval, JSON records
hisaab/inbox.py       one front door: read → decide → reply in the customer's language → guard
hisaab/agent.py       Claude tool loop + ledger tools
hisaab/simple.py      free keyword helper for the owner (no API key needed)
hisaab/whatsapp.py    FastAPI webhook for the WhatsApp Cloud API (images, voice notes, text)
hisaab/sample_data.py synthetic screenshots (PNG + .txt sidecar)
hisaab/cli.py         hisaab make-data | seed | ingest | text | voice | outstanding | ask | demo
data/                 customers.csv, dues.csv, messages.yaml, voice/ (synthetic)
docs/                 sample_output.json from a real SIE run
tests/                offline test suite
```

## What already exists

| Product | What it does | What HisaabBot handles that it doesn't |
|---|---|---|
| **Khatabook / OkCredit** (India) | Digital khata apps. The owner types each entry, and the apps send payment reminders | Nobody retypes anything: the customer's own payment screenshot becomes the entry. Every screenshot is checked before anything is booked: pending or failed status, paid to another shop, an old re-forward, a duplicate UTR, an unknown payer |
| **Vyapar / Tally** | GST billing and accounting software | They expect clean data entry. HisaabBot starts from what customers actually send on WhatsApp |
| **Razorpay / Cashfree reconciliation** | Matches payments against a merchant's payment-gateway settlements | Those need payments to come through the gateway. Most small shops take personal UPI (a QR code or a phone number), and the only record the shop sees is the customer's screenshot |
| **PhonePe / Paytm for Business** | Shows the money received on the merchant's own UPI | Shows that money arrived, but doesn't tie it to a customer, a bill or a running balance |

The closest is **Khatabook**. HisaabBot's difference is that the customer's own screenshot becomes the entry, and each one is checked before it's booked.

## Roadmap

- Draft polite reminders for overdue customers, for the owner to approve and send
- Match bank statements or SMS alerts against screenshots to catch edited ones
- Owner voice notes ("ok, approve all three")
- Kannada, Tamil and Telugu replies, written and checked by native speakers (machine translation
  changed "received" to "ready" in our Kannada test, so we send fixed templates only)
- Tally export

---

*All names, phone numbers, UPI IDs, UTRs and amounts in this repo are synthetic.*
