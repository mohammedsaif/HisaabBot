# HisaabBot

**Forward the screenshot. The agent keeps the hisaab.**

Built for the **Infer-a-Thon** (Geek Room × Superlinked), Track 1: *Agentic Businesses in India*.

## The problem

Small businesses in India get paid over UPI. Customers send GPay / PhonePe / Paytm screenshots on
WhatsApp, and the owner checks each one by hand. Did it actually go through? Is it an old screenshot
sent again? Was it paid to *my* shop? Then it goes into a khata, and at month-end nobody agrees on
what is still *baaki* (due).

## What HisaabBot does

HisaabBot runs on the business's WhatsApp number.

1. **A customer sends a payment screenshot.** HisaabBot reads it, checks it and records it against
   that customer, then replies ✅.
2. **The owner asks in plain language**, for example *"Ramesh ka kitna baaki hai?"*, *"aaj kitna aaya?"* or
   *"which payments are waiting for me?"*. A Claude agent answers from the ledger, in the owner's language.
3. **When something is doubtful, it asks the owner instead of guessing.** That covers pending or failed
   payments, payments to another shop, unknown payers, old screenshots sent again, and duplicates.

## Architecture

```mermaid
flowchart LR
    WA[WhatsApp screenshot] --> OCR["LightOnOCR (SIE)<br/>image → text"]
    OCR --> DEC["GLiNER2.5-Decide (SIE)<br/>success / failed / not a payment"]
    OCR --> EXT["GLiNER2 (SIE)<br/>amount, UTR, payer, payee, date"]
    DEC --> CHK{"Python checks<br/>value must be in the OCR text"}
    EXT --> CHK
    CHK -->|BOOKABLE| L[(SQLite ledger)]
    CHK -->|QUESTION| Q[Ask the owner]
    CHK -->|REJECTED| R[Tell the customer]
    Q --> L
    OWN[Owner text on WhatsApp] --> AG["Claude agent"]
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
| Owner Q&A | `claude-sonnet-5-5` | Anthropic API | Multilingual tool-use agent over the ledger |

All model names, thresholds and labels are set in [`rules.yaml`](rules.yaml).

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
| Payer is a known customer (UPI exact → name ≥ 0.8 → sender phone) | ❓ "Who is Farhan Sheikh?" |

## Quick start

```bash
uv sync
uv run hisaab demo --offline        # no API keys needed
uv run --group dev pytest -q        # all tests run offline
```

`--offline` replaces SIE with a stand-in reader. It reads the text that is embedded in each synthetic
screenshot and uses regex for the fields, so the whole flow runs without any keys.

To use the real models, copy `.env.example` to `.env` and fill in the keys:

```bash
cp .env.example .env                # SIE_API_KEY, ANTHROPIC_API_KEY
uv run hisaab demo                  # same 9 screenshots, read by SIE this time
uv run hisaab --db demo.db ask "Ramesh ka kitna baaki hai?"
uv run hisaab --db demo.db ask "which payments are waiting for me?"
uv run hisaab --db demo.db ask "#6 is Farhan Sheikh, new customer"
```

Other commands: `hisaab seed`, `hisaab make-data`, `hisaab ingest FILES… [--offline] [--json]`,
`hisaab outstanding`. Each run reports its model-call count on stderr.

## Demo output

`uv run hisaab demo --offline`:

```
01_gpay_ramesh           ✅ Recorded ₹4,500.00 from Ramesh Kumar on … (UTR 418203957716) against Ramesh Kumar. Balance due: ₹8,200.00.
02_phonepe_anitha        ✅ Recorded ₹12,000.00 from Anitha Rao on … (UTR 527719034482) against Anitha Rao. Balance due: ₹0.00.
03_paytm_kiran           ✅ Recorded ₹2,250.00 from Kiran Hegde on … (UTR 633104928175) against Kiran Hegde. Balance due: ₹4,800.00.
04_gpay_ramesh_again     🔁 Already have this payment (UTR 418203957716, ref #1). Not counted twice.
05_phonepe_pending       ⛔ Not recorded — the screenshot says the payment is pending or failed, not successful. (…)
06_gpay_other_shop       ❓ Not recorded yet — … This looks like a payment to Manjunath Hardware, not Sri Lakshmi Traders. (ref #5)
07_gpay_new_customer     ❓ Not recorded yet — … Who is Farhan Sheikh? I don't have them as a customer. (ref #6)
08_paytm_old             ❓ Not recorded yet — … This payment is from …, 70 days ago — was it already recorded? (ref #7)
09_chat_not_payment      ⛔ Not recorded — this is not a payment screenshot.

Customer                Billed          Paid       Balance   Oldest due
------------------------------------------------------------------------
Ramesh Kumar        ₹12,700.00     ₹4,500.00     ₹8,200.00   2026-11-10
Suresh Gowda         ₹8,000.00         ₹0.00     ₹8,000.00   2026-11-25
Kiran Hegde          ₹7,050.00     ₹2,250.00     ₹4,800.00   2026-11-12
Anitha Rao          ₹12,000.00    ₹12,000.00         ₹0.00   2026-11-20
------------------------------------------------------------------------
Total due                                       ₹21,000.00

Waiting for you:
  #5  ₹3,100.00 from Ramesh Kumar: This looks like a payment to Manjunath Hardware, not Sri Lakshmi Traders.
  #6  ₹1,800.00 from Farhan Sheikh: Who is Farhan Sheikh? I don't have them as a customer.
  #7  ₹6,000.00 from Anitha Rao: This payment is from …, 70 days ago — was it already recorded?
```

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
6. Send a screenshot to the test number from a customer phone, and a question from the owner's phone.

Without `WHATSAPP_TOKEN`, replies are logged ("would send") instead of sent. Without SIE keys, the bot
falls back to the offline reader and logs a warning. In that mode it can only read the synthetic samples.

## Project layout

```
rules.yaml            every threshold, label and model name
hisaab/config.py      load_rules(), paths, .env
hisaab/sie.py         SIE client: OCR, classify, extract (+ ReadError, empty-result handling)
hisaab/parse.py       pure-Python parsing and checks (no model calls)
hisaab/pipeline.py    screenshot → Receipt; OfflineReader for demo/tests
hisaab/ledger.py      SQLite ledger (money as integer paise)
hisaab/agent.py       Claude tool loop + ledger tools
hisaab/whatsapp.py    FastAPI webhook for the WhatsApp Cloud API
hisaab/sample_data.py synthetic screenshots (PNG + .txt sidecar)
hisaab/cli.py         hisaab make-data | seed | ingest | outstanding | ask | demo
data/                 customers.csv, dues.csv (synthetic)
tests/                offline test suite
```

## Roadmap

- Draft polite reminders for overdue customers, for the owner to approve and send
- Match bank statements or SMS alerts against screenshots to catch edited ones
- Owner voice notes, transcribed by parakeet on SIE
- Replies in regional languages for customers too
- Tally export

---

*All names, phone numbers, UPI IDs, UTRs and amounts in this repo are synthetic.*
