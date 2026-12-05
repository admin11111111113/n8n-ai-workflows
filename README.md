# n8n AI workflows: lead qualification, email triage, job monitoring, tool-using agent

Four production-style [n8n](https://n8n.io) workflows that put an LLM inside real business processes. Each one was imported into a running n8n instance (self-hosted **n8n 2.50.7**, Node 24, Windows) and executed end to end against the live Groq API. The test script, the raw responses and screenshots of the successful executions are all in this repo.

| # | Workflow | Trigger | What the AI does | Deterministic part |
|---|---|---|---|---|
| 1 | [Lead intake & qualification](#1-lead-intake--qualification) | Webhook (form JSON) | Extracts contact fields, buying signals and drafts a reply | Score 1-10 from a weighted rubric, hot/cold routing, Data Table storage, Telegram alert |
| 2 | [Email triage & routing](#2-email-triage--routing) | Webhook (email JSON) | Classifies support / sales / invoice / spam, extracts entities and sentiment, drafts support replies | Switch routing, CRM record, invoice arithmetic checks |
| 3 | [RSS job monitor](#3-rss-job-monitor) | Schedule (6 h), manual, webhook | Scores each new job against a candidate profile in one batched call | De-duplication in workflow static data, ranking, Telegram digest |
| 4 | [AI agent with tools](#4-ai-agent-with-tools) | Webhook | Tools Agent (Groq) decides when to call an HTTP exchange-rate API and a calculator | Returns the list of tools actually used, so the answer can be audited |

**Test result: 81 / 81 checks passed** on the final run ([`tests/results/test_run.log`](tests/results/test_run.log)), and two earlier full runs also passed. Response times were 0.6-3 s per request.

---

## Design choices that apply to all four

- **Plain HTTP Request node to an OpenAI-compatible API.** Workflows 1-3 call `https://api.groq.com/openai/v1/chat/completions`. Switching to OpenAI, OpenRouter, Together or a local vLLM only means changing the URL and the credential. The model is `openai/gpt-oss-20b` (set in one place per workflow).
- **The prompt is built in a Code node**, so it can be read, diffed and versioned in one block. The HTTP node only sends `{{ JSON.stringify($json.request) }}`.
- **JSON mode plus validation.** Every request uses `response_format: json_object`. The next Code node still treats the output as untrusted: it parses it (with a fallback regex), coerces types, clamps numbers, whitelists enum values and falls back to the original input when a field is missing.
- **The LLM extracts and the code decides.** The lead score, the invoice checks and the job ranking are computed in JavaScript from what the model extracted. Results are reproducible and the rules are easy to tune, and arithmetic errors from the model cannot reach a decision. This was learned during testing: when the model was asked for the final 1-10 score directly, it gave a 7 to a lead whose own rubric added up to 10.
- **Retries:** every LLM node has `retryOnFail` (3 tries, 3-5 s apart). The Groq free tier allows 8k tokens per minute, and the retries absorb the 429 errors.
- **Telegram has a dry-run switch.** A `Config` node holds `notify_dry_run` (default `true`) and `telegram_chat_id`. While the switch is on, the message is built in full and returned in the response, but it goes to a NoOp node instead of the Telegram node. Set it to `false` and attach a bot credential to send for real.
- **No secrets in the JSON.** The exports contain only credential *names and ids* (`Groq API (Bearer header)`, `Groq account`, `Telegram bot (placeholder)`). n8n asks you to map them on import.

---

## 1. Lead intake & qualification

`workflows/01-lead-intake.json` · webhook `POST /webhook/lead-intake`

```mermaid
flowchart LR
  A[Webhook<br/>form JSON] --> B[Config]
  B --> C[Code: build prompt]
  C --> D[HTTP: Groq<br/>extract + signals]
  D --> E[Code: parse, validate,<br/>compute score]
  E --> F[Code: shape row]
  F --> G[(Data Table<br/>leads)]
  G --> H{score >= 7?}
  H -- hot --> I[Code: Telegram text] --> J{dry run?}
  J -- yes --> K[NoOp mock]
  J -- no --> L[Telegram]
  K & L --> M[Code: hot result]
  H -- cold --> N[Code: nurture log]
  M & N --> O[Respond to Webhook]
```

**Nodes:** Webhook, Set, Code (x6), HTTP Request, Data Table (insert), IF (x2), NoOp, Telegram, Respond to Webhook.

**Prompt design.** The system prompt asks for contact fields, `need`, `budget`, `timeline` and a 60-120 word `reply_draft` in the lead's language. It also asks for seven **yes/no signals**: `concrete_problem`, `budget_2k_plus`, `starts_within_month`, `business_identity`, `asks_for_meeting`, `decision_maker` and `low_intent`. It forbids inventing facts ("use null / false instead"). The score is calculated in code:

```
score = 1 + 3*concrete_problem + 2*budget_2k_plus + 2*starts_within_month
          + business_identity + asks_for_meeting + decision_maker      (capped at 10)
if low_intent: score = min(score, 3)
```

**Storage.** Every lead, hot or cold, is inserted into an n8n **Data Table** named `leads`. The table is looked up by name, so the workflow works on any instance that has a table with this name. Columns: `lead_id, received_at, name, email, company, need, budget, timeline, score (number), route, reply_draft, source`.

**Real output** (from [`samples/lead_hot.json`](samples/lead_hot.json), full response in [`tests/results/lead_hot.response.json`](tests/results/lead_hot.response.json)):

```json
{
  "score": 10,
  "signals": {"concrete_problem": true, "budget_2k_plus": true, "starts_within_month": true,
              "business_identity": true, "asks_for_meeting": true, "decision_maker": false, "low_intent": false},
  "route": "hot",
  "lead": {"name": "Laura Bennett", "company": "Bright Dental Clinics", "budget": "$8-10k", "timeline": "this month", "...": "..."},
  "stored": true,
  "telegram": {"dry_run": true, "text": "HOT LEAD 10/10 - Bright Dental Clinics\nLaura Bennett <laura.bennett@brightdental-clinics.com> | +1 512 555 0147\nNeed: automation that qualifies requests, books them into our scheduling system and sends reminders\nBudget: $8-10k | Timeline: this month\n..."}
}
```

The cold sample (a student asking "what is n8n, is it free") scored **1** with `low_intent: true`. It went to the nurture branch and still got a polite reply draft.

![Lead intake canvas](screenshots/01-lead-intake-canvas.png)
![Hot lead execution](screenshots/01-lead-intake-execution-hot.png)
![Hot lead output](screenshots/01-lead-intake-output-hot.png)
![Leads Data Table](screenshots/01-lead-intake-data-table.png)

---

## 2. Email triage & routing

`workflows/02-email-triage.json` · webhook `POST /webhook/email-triage` with `{from, subject, body}`. In production you replace the webhook with a Gmail, IMAP or Outlook trigger and map the same three fields.

```mermaid
flowchart LR
  A[Webhook<br/>email JSON] --> B[Code: build prompt]
  B --> C[HTTP: Groq<br/>classify + extract]
  C --> D[Code: parse + whitelist]
  D --> E{Switch<br/>category}
  E -- support --> F[Code: reply prompt] --> G[HTTP: Groq<br/>draft reply] --> H[Code: support result]
  E -- sales --> I[Code: CRM deal record]
  E -- invoice --> J[Code: validate maths<br/>+ normalise]
  E -- spam --> K[Code: discard]
  H & I & J & K --> L[Respond to Webhook]
```

**Nodes:** Webhook, Code (x7), HTTP Request (x2), Switch (4 named outputs), Respond to Webhook.

**Prompt design.** One call returns a fixed JSON schema: `category`, `confidence`, `sentiment`, `urgency`, `summary`, `entities` (people, organizations, emails, account IDs, amounts with ISO currency, ISO dates), and the typed sub-objects `sales` and `invoice`. Each sub-object is filled only for its own category. The prompt defines each category in one line. It also passes today's date, so that relative dates resolve to the future. (The first test run returned "end of January" as `2026-01-31`, a date in the past. The test now checks for this.) The support branch makes a second, separate call. That call has its own rules: 80-150 words, reuse the customer's IDs and dates, give a response-time promise based on urgency, ask at most one question, never promise a fix or a refund.

**What each branch does:**
- **support:** drafts a reply. High urgency goes to the `support-priority` queue.
- **sales:** builds a CRM-ready deal record (contact, company, seats, product interest, decision deadline, open questions, priority). Deals of 20 or more seats get high priority.
- **invoice:** re-checks the LLM extraction in code. It checks that the line items add up to the subtotal, that subtotal plus tax equals the total, that the due date is a valid ISO date and that an invoice number exists. Only then is the action `queue_for_payment`; anything else gets `manual_review`.
- **spam:** `discard`. Nothing is sent anywhere.

**Real results** (the four files in [`samples/`](samples), full responses in [`tests/results/`](tests/results)):

| Sample | category | sentiment / urgency | action | Key extraction |
|---|---|---|---|---|
| Order export broken | support (0.99) | negative / high | `draft_reply`, queue `support-priority` | account `NW-20931`, date `2026-12-01` |
| 40 seats + API pricing | sales (0.98) | positive / medium | `create_crm_deal` | seats **40**, deadline **2027-01-31**, 2 open questions, priority high |
| Invoice INV-2026-11873 | invoice (0.99) | neutral / medium | `queue_for_payment` | 2 line items (96 + 15), subtotal 111, tax 0, total **111.00 USD**, due **2026-12-15**, all 4 checks true |
| "500% guaranteed returns" | spam (0.99) | negative / high | `discard` | |

The support reply that the workflow drafted:

> Hi Priya, Thanks for reaching out. I see that the nightly order export for account NW-20931 stopped working on Monday, after the last successful run on Sunday 1 December. We'll investigate the export logs and any recent changes on our side that might have impacted the integration. [...] you can expect an update within the next 4 business hours. Could you confirm if the Google Sheets destination URL has changed recently, or if any new permissions were applied? [...] Support team

![Email triage canvas](screenshots/02-email-triage-canvas.png)
![Support execution](screenshots/02-email-triage-execution-support.png)
![Invoice output](screenshots/02-email-triage-output-invoice.png)

---

## 3. RSS job monitor

`workflows/03-job-monitor.json` · runs every 6 hours. It can also be started manually in the editor or with `POST /webhook/job-monitor/run`.

```mermaid
flowchart LR
  S1[Schedule 6h] & S2[Manual] & S3[Webhook] --> A[Config<br/>feed, profile, top N]
  A --> B[RSS Feed Read]
  B --> C[Code: dedupe<br/>static data]
  C --> D{new items?}
  D -- yes --> E[Code: batch prompt] --> F[HTTP: Groq<br/>score all jobs] --> G[Code: rank + digest]
  G --> H{dry run?}
  H -- yes --> I[NoOp mock]
  H -- no --> J[Telegram]
  I & J --> K[Code: run summary]
  D -- no --> L[Code: nothing new]
```

**Nodes:** Schedule Trigger, Manual Trigger, Webhook (response = last node), Set, RSS Feed Read, Code (x5), IF (x2), HTTP Request, NoOp, Telegram.

**De-duplication.** The workflow stores the GUID/link of every job it has seen in `$getWorkflowStaticData('global')`, and entries expire after 30 days. Only unseen items go to the LLM, at most `max_items_per_run` (25) of them. n8n saves static data only for production runs (active workflow, trigger or webhook), not for manual test runs in the editor. POST `{"reset_cache": true}` to the webhook to clear the cache.

**Prompt design.** All new jobs go in **one** request as `[{i, title, snippet}]`, and the model returns `{"scores":[{i, score, reason}]}`. This uses about 3.1k tokens for 25 jobs, instead of 25 separate calls. The candidate profile is a field in `Config`, so the same workflow can screen jobs for any profile. Results are joined back by index, sorted in code, and the top 5 are formatted as a Telegram digest.

**Real result.** The feed was the We Work Remotely programming RSS (25 items) on 2026-12-05. Run 1: 25 new items, 25 scored, top 5 sent to the digest. Run 2, a few seconds later: **0 new items**, so no LLM call and nothing sent. That second run proves the de-duplication. That day's feed contained few automation jobs, so the scores are low, which is the honest answer:

```
Job digest: 5 best of 25 new jobs

1. [4/10] Vertican: Senior Applied AI Engineer, Document Intelligence
   Applied AI doc, some fit
   https://weworkremotely.com/remote-jobs/vertican-senior-applied-ai-engineer-document-intelligence?...
2. [3/10] OpenTrain AI: Full-Stack Engineer
   Full-stack AI eval, some fit
...
```

![Job monitor canvas](screenshots/03-job-monitor-canvas.png)
![Run 1 execution](screenshots/03-job-monitor-execution-run1.png)
![Run 2: dedupe, nothing new](screenshots/03-job-monitor-execution-run2-dedupe.png)
![Digest output](screenshots/03-job-monitor-output-digest.png)

---

## 4. AI agent with tools

`workflows/04-ai-agent.json` · webhook `POST /webhook/ai-agent` with `{"question": "..."}`

```mermaid
flowchart LR
  A[Webhook] --> B[AI Agent<br/>Tools Agent]
  M[Groq Chat Model<br/>gpt-oss-20b] -. model .-> B
  T1[Calculator tool] -. tool .-> B
  T2[HTTP Request tool<br/>get_exchange_rate] -. tool .-> B
  B --> C[Code: format answer<br/>+ tools used] --> D[Respond to Webhook]
```

**Nodes:** Webhook, AI Agent (v3), Groq Chat Model, Calculator, HTTP Request Tool (with `$fromAI()` parameters for `from` and `to`), Code, Respond to Webhook.

**Prompt design.** The system message requires a tool call for every exchange rate ("never guess rates from memory") and for every arithmetic step, 2-decimal money formatting, and the rate date as the source. The `get_exchange_rate` tool calls the free ECB-based [Frankfurter API](https://frankfurter.dev). The response includes `tools_used` and `steps` (tool, input, observation) so a caller can check how the answer was produced.

**Real result** for the question in [`samples/agent_question.json`](samples/agent_question.json) ("1,250 EUR + 19% VAT, total in EUR and USD at today's rate"):

```json
{
  "answer": "EUR: 1,487.50 EUR\nUSD: 1,606.65 USD\nRate: 1.0801 (EUR→USD) as of 2026-12-04",
  "tools_used": ["get_exchange_rate", "calculator"],
  "steps": [
    {"tool": "get_exchange_rate", "input": {"from": "EUR", "to": "USD"},
     "observation": "[{\"amount\":1,\"base\":\"EUR\",\"date\":\"2026-12-04\",\"rates\":{\"USD\":1.0801}}]"},
    {"tool": "calculator", "input": {"input": "1487.5*1.0801"}, "observation": "[{\"response\":\"1606.64875\"}]"}
  ]
}
```

Both figures are correct: 1250 × 1.19 = 1487.50, and 1487.50 × 1.0801 = 1606.65. One honest note: the model worked out the VAT step (1250 × 1.19) itself and used the calculator only for the currency conversion, even though the system message asks for the calculator on every step.

![Agent execution](screenshots/04-ai-agent-execution-run.png)
![Agent output](screenshots/04-ai-agent-output.png)

---

## How to import and run

1. **Run n8n** (any recent 2.x; tested on 2.50.7): `npx n8n`, Docker, or n8n Cloud.
2. **Create credentials** (Overview → Credentials → Create):
   - `Header Auth` named **Groq API (Bearer header)**: name `Authorization`, value `Bearer <your Groq key>`. Used by workflows 1-3. To use OpenAI instead, put in your OpenAI key and change the URL and model in the HTTP nodes and Code nodes.
   - `Groq` named **Groq account**, with your key. Used by the agent.
   - `Telegram` named **Telegram bot (placeholder)**, with a BotFather token. It is only needed if you turn off dry-run.
3. **Create a Data Table** named `leads` with the columns listed in workflow 1 (`score` is a number, every other column is a string).
4. **Import the workflows:** in the editor use *... → Import from File* with `workflows/*.json`, or use the CLI:
   ```bash
   n8n import:workflow --separate --input=./workflows
   ```
   Open each workflow, pick your credentials in the Groq/Telegram nodes and **Publish** it.
5. In the `Config` node of workflows 1 and 3, set `telegram_chat_id` and set `notify_dry_run` to `false` when you want real messages.

## Tests

`tests/run_tests.py` sends every sample payload to the production webhooks and checks the response shape and the business decisions: hot vs cold, the category of each email, extracted seats/invoice totals/ISO dates, a future decision deadline, the invoice arithmetic, de-duplication on the second RSS run, which tools the agent used, and the VAT figure. It uses only the Python standard library.

```bash
python -X utf8 tests/run_tests.py --base http://localhost:5678      # all groups
python -X utf8 tests/run_tests.py --only triage                       # one group
```

The script pauses 30 s between groups because of the Groq free tier limit of 8k tokens per minute. Each response is saved to `tests/results/*.json`.

## Limits and notes

- **The Telegram send itself was not exercised.** The tests ran in dry-run mode, so they prove that the message is built and routed correctly up to the Telegram node, not delivery by a real bot.
- **Model:** the tests used `openai/gpt-oss-20b` on the Groq free tier. Outputs vary a little between runs, so the tests check structure and decisions, not exact wording. The full set passed on 3 separate runs.
- **Input validation is minimal:** an empty lead (no message and no email) or an empty email makes the workflow throw, and the webhook returns HTTP 500. A production setup would add an error workflow or a 4xx response branch.
- **Execution history:** the screenshots show a few failed runs from development (an invalid key format and a Groq rate limit, before retries were added). They are left in as they happened.

---

Built by **Deidei Corp**, an AI automation and software development studio. Telegram: [@workminer](https://t.me/workminer)
