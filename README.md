# Sanad API

**A chatbot for any website that shows the sentence behind every answer, and says so when it does not know.**
Sanad (سند) is Arabic for "support": the document that stands behind a claim. A company uploads its documents, puts one
line of HTML on its website, and visitors get answers they can check.

This repository is the backend: Python, FastAPI, PostgreSQL with pgvector, ONNX Runtime.
Web app and chat widget (Next.js): **[RAG-Chatbot-SaaS-fe](https://github.com/vaseem148/RAG-Chatbot-SaaS-fe)**

> "Kuruvi Fibre", the internet provider in the demo, is made up. So are its documents, visitors and staff.

## Contents

[What it does](#what-it-does) · [The result in numbers](#the-result-in-numbers) · [Architecture](#architecture) ·
[Quick start](#quick-start) · [Finding the passage](#1-finding-the-passage) · [Does it know?](#2-does-it-know) ·
[Writing the answer](#3-writing-the-answer) · [When sources disagree](#4-when-sources-disagree) ·
[Public API](#public-api) · [Security](#security) · [Tests](#tests) · [Deploy](#deploy) · [Limits](#limits)

## What it does

- **Reads** PDF, Word, Excel, CSV, Markdown, HTML, text and whole websites, and remembers on which page each sentence stands.
- **Answers** with a citation down to the sentence. The chat opens the page and marks it.
- **Says "I don't know"** instead of guessing, and shows the nearest thing it found.
- **Collects** those questions, grouped by meaning. Somebody writes the answer once, and Sanad asks itself all of them again.
- **Finds contradictions** between documents, before a visitor does.
- **Takes exams**: questions with a known result, asked again after every change.
- **Hands over** to a person in the same chat, live.
- Speaks English, Tamil, Tamil in Latin letters, Hindi and Arabic, also when the documents are English.
- Works for many companies: workspaces, roles, plans with limits, API keys, signed webhooks.

## The result in numbers

**40 questions that were kept aside while the system was tuned, and asked once.** Setting "balanced", without Claude.

| | Questions | Right | "I don't know" | Wrong |
| --- | ---: | ---: | ---: | ---: |
| The answer is in the documents | 25 | **21** | 3 | 1 |
| The answer is not there | 15 | **13** | (is right) | 2 |

One of the 21 (in Tamil) quotes a line that does not help first, and the right one second. The two wrong ones: it answered
a question about Sri Lanka with the Indian price, and "how many employees" in Tamil with something else. The questions are in
[held_out.json](scripts/data/held_out.json).

**How strict should it be?** Each bot has a switch. These are the shares on the questions the rule was tuned with, so
read them as a comparison of the three settings, not as a promise.

| | Answers what it can: demo, English | SQuAD | Admits what it cannot: demo, English | SQuAD, paragraph removed | SQuAD, trick questions |
| --- | ---: | ---: | ---: | ---: | ---: |
| careful | 74% | 85% | 100% | 77% | 52% |
| **balanced** | 85% | 97% | 96% | 68% | 37% |
| helpful | 97% | 100% | 88% | 40% | 20% |

The last column is the weak spot. Trick questions are written to look as if the paragraph answered them, and Sanad falls
for most of them. `uv run python -m scripts.calibrate fit` prints the whole table, also for the other languages.

**Speed**, on a laptop without a graphics card: an answer takes 550 to 700 ms, nearly all of it the judge.
In a made-up bot with 20,000 passages the search by meaning takes 27 ms (p95 35 ms) and the search by words 158 ms
(p95 376 ms): `uv run python -m scripts.bench_search`.

## Architecture

```mermaid
flowchart LR
  V["Visitor<br/>widget on any website"] --> API
  T["Team<br/>desk"] --> API
  API["FastAPI"] --> S["Search<br/>meaning + words"]
  S --> J["Judge<br/>does it know?"]
  J -->|no| G["I don't know<br/>+ list of gaps"]
  J -->|yes| W["Claude writes,<br/>or sentences are quoted"]
  W --> C["Each statement<br/>is checked"]
  API <--> DB[("PostgreSQL<br/>vectors, jobs, events")]
  R["Reader processes<br/>PDF, Word, websites"] --> DB
```

PostgreSQL is the only service. It holds the vectors, the queue of jobs (`FOR UPDATE SKIP LOCKED`) and the live events
(`LISTEN/NOTIFY`).

```
sanad/reading    files and websites into pages and sentences
sanad/engine     search, the decision, quotes, Claude, languages
sanad/core       database, jobs, events, safe fetching, sign-in
sanad/routes     the HTTP interface
sanad/demo       the demo company, copied for each guest
scripts          calibration, the 40 questions, the speed of the search
```

## Quick start

Needs [uv](https://docs.astral.sh/uv/). No Docker and no database to install: a PostgreSQL starts in `.pgdata/`.

```bash
uv sync
uv run python -m sanad      # http://localhost:4021/api/docs
```

The first start downloads three small models (520 MB, fixed versions, checked by hash). Then start the
[web app](https://github.com/vaseem148/RAG-Chatbot-SaaS-fe) and press **Open the demo desk**.

Everything above works without a key: the bot then quotes the documents. To let Claude write the answers:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

All settings are in [.env.example](.env.example).

## 1. Finding the passage

Vectors find "money back" when the document says "refund", and blur `605001` and `605010`. Word search does the opposite.
So both run, and their lists are merged by rank.

The vector search is exact. One bot has thousands of passages, not millions, and comparing them all takes milliseconds, so
there is no index that could miss one. Word search is BM25, written in SQL over the stems that PostgreSQL stores. It
works in two rounds: a cheap score for every passage that has one of the words, then the exact one for the best 400.

A small cross-encoder, the judge, then reads the best six passages together with the question, and six more if none is clear.

## 2. Does it know?

The nearest passage always exists, also for a question the documents never touch. A limit on the similarity does not
help, because a passage on the same subject is near even when the answer is missing. Three signals decide instead:

1. the judge's score for the best passage;
2. a reader trained on unanswerable questions, for English only, with a small say;
3. a plain rule: if you ask for *Nest 300* and the passage knows Nest 100 and Nest 200, the answer is no.

A formula with three weights turns the first two into a chance, and the bot's setting says how high it must be: 0.7, 0.55 or
0.3. The code is short: [gate.py](sanad/engine/gate.py).

## 3. Writing the answer

**Without Claude** Sanad does not write. It picks the sentences or the table row that answer the question and quotes them.

**With Claude** the passages go in with citations switched on, one block per sentence. The API returns which sentences each
statement rests on; the model does not type those numbers. A statement without a source, or with a number its
source does not contain, is not shown.

Every answer keeps its trace: what was found, both ranks, the judge's scores, the chance, the time of each step. The
playground in the desk shows it.

## 4. When sources disagree

The website says the late fee is ₹50, the terms say ₹100. A bot that picks one is wrong half of the time. Sanad compares each
sentence with an amount, a speed or a time to the sentences of other sources that mean the same. When only the number
differs, it reports the pair. Until somebody chooses, the bot tells visitors both and where they stand.

## Public API

```bash
curl https://your-sanad.example/api/v1/ask \
  -H "Authorization: Bearer sanad_sk_..." -H "Content-Type: application/json" \
  -d '{"question": "How long does a refund take?"}'
```

`POST /api/v1/sources` adds a document, `GET /api/v1/sources` lists them. Webhooks report a waiting visitor, a new gap, a
file that failed and a finished exam. They are signed with HMAC-SHA256 and repeated when they fail.

## Security

- **Uploads** are read in a process of their own, with a time limit and, on Linux, a memory limit. A broken PDF cannot take the server down.
- **Addresses** that customers type in are resolved first; private networks and cloud metadata are refused, and the
  connection goes to the address that was checked. Redirects are checked again.
- **Text in documents is data.** Claude has no tools here, and a statement without a citation is dropped, which leaves
  "ignore your rules" in a PDF little to work with.
- **Closed sources** can support an answer, but visitors cannot open them or see their title.
- The widget only runs on websites that the owner allowed. It uses no cookies.
- Passwords are hashed with Argon2, API keys are stored as hashes, and changes in the desk check the origin.

## Tests

```bash
uv run pytest
uv run ruff check . && uv run mypy sanad
```

129 tests against a real PostgreSQL. Most use a small stand-in for the models, so they run without the download. A walk
through the whole product in a real browser is in the web repository (`pnpm drive`).

## Deploy

[render.yaml](render.yaml) and the [Dockerfile](Dockerfile) are ready to use with an external PostgreSQL 16 with pgvector,
for example Neon. Use the direct connection string, because live events do not pass through a pooler. The models need about
1 GB of memory, so a free plan with 512 MB is too small.

## Limits

- The demo documents and most of the tuning questions have the same author as the code. The 40 held-out questions are few.
- The code for Claude is tested against a stand-in for its API. No real call has been made yet, and no answer in the tables
  above was written by Claude.
- Tamil, Hindi and Arabic work, and are weaker than English: "balanced" answers 64% of the Tamil and 70% of the Arabic tuning questions.
- Scanned PDFs without a text layer are not read. There is no OCR.
- Contradictions are found between numbers, not between opinions.
- Rate limits are counted in the memory of one server.
- No payment provider is connected. Changing the plan charges nobody.
- The Docker image and the Render setup have not been run yet.

## License

MIT, see [LICENSE](LICENSE).
