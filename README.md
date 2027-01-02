# durable-loan-agent-mcp-hitl

A long-running AI agent that will read loan amendments and propose updates to a loan database, for lending teams that need a named person to approve every change.

> **Status:** in progress, phase 13 of 16. **You can already take an invented loan from amendment to approved change in the browser:** an agent goes through three short filings and proposes changes, a second person approves or rejects each one on a web page, and Postgres keeps the result with that person's name and the quote behind it. Where a filing contradicts itself, the agent asks a person instead of guessing, and remembers the answer in later jobs for that loan. New in phase 13, and off by default: a cheaper model can [take the first look](docs/model-routing-and-caching.md) at long filings, and the main model still makes every decision. A [benchmark](#measure-what-checkpoints-are-worth-wsl) kills workers at random and counts how many jobs still end with exactly the right result, with saved progress and without. **Its 800 jobs haven't run yet, so there is no result.** **No AI model decides anything yet.** A free script plays the model, and it makes one mistake on purpose so that you have something to reject. What it asks is in the script too. So what this shows is the plumbing, the limits on the agent and the approval, not the reading. Everything marked **planned** below is a design, not a result.

## Why this exists

A private loan rarely stays the way it was signed. The one this project is built around, a 2021 term loan to Quantum Corp, has 18 later filings that move its maturity date, its interest margin and its covenants. Someone has to read each one, work out what changed and update the loan system. A missed or wrong change means charging the wrong interest or watching the wrong covenant.

An AI agent can do the reading, but three things stand between a demo and something a lender could trust. The work takes long enough that machines will fail in the middle of it. The agent needs access to real systems without being able to do anything it likes there. And a person has to stay responsible for every number that gets written. This project is about those three problems: **a job that survives crashes, access limited per person, and nothing written without a named approver.**

It is a portfolio project that will run on one machine with demo accounts. It isn't meant for real loans.

## Tech stack at a glance

**In use now**

| Technology | Version | Why it was chosen |
|---|---|---|
| Python | 3.13 | The language of the agent, its servers and its API |
| uv | 0.14.0 | Installs Python and the exact locked packages with one command |
| Pydantic, pydantic-settings | 2.14.4, 2.16.4 | One typed settings object, read once at start-up |
| PostgreSQL | 18.7 | Holds the loan terms, proposals and audit log. It refuses overlapping dates by itself |
| SQLAlchemy, psycopg, Alembic | 2.1.10, 3.3.11, 1.20.1 | Hand-written SQL over an async connection, and versioned tables |
| Claude Agent SDK | 0.2.205 | Runs the agent loop: asks the model what to do next, and calls the tools |
| Model Context Protocol (`mcp`) | 2.4.1 | Two servers that give the agent its tools, one for filings and one for the loan book |
| Keycloak | 26.8.4 | Signs people in with OpenID Connect, and gives separate permissions to read, propose and approve. It runs in Docker and costs nothing |
| PyJWT | 2.15.1 | Checks on every request that Keycloak signed the permission, and for this server |
| cryptography | 51.0.1 | Encrypts the sign-ins in the database, with AES-256-GCM |
| FastAPI, MarkupSafe | 0.169.1, 3.0.4 | The job API, and web pages of plain HTML forms, with everything on them escaped |
| procrastinate | 3.12.0 | The job queue. It lives in the same Postgres, so a job and its queue entry are saved together or not at all |
| httpx2, Starlette, uvicorn | 2.18.2, 1.11.2, 0.58.0 | The HTTP between the programs |
| Beautiful Soup, html5lib | 4.15.0, 1.1 | Read a filing's HTML the way a browser does, so struck-out paragraphs stay struck out |
| structlog | 26.1.0 | One log line for each thing that happens to a job |
| Docker Compose | v2 or later | Starts the database, Keycloak, the API, two workers and both servers with one command |
| pytest, Hypothesis, testcontainers | 9.2.0, 6.179.0, 4.15.0 | Tests, with made-up redlines by the hundred and a real Postgres for everything that touches the database |
| Ruff, ty | 0.17.8, 1.5.0 | Lint and format, type checks |
| GitHub Actions, gitleaks, zizmor | 8.30.1, 1.33.1 (the last two) | Run every check, block committed secrets, audit the workflow itself |
| beads (`bd`) | 1.4.2 | Tracks the 17 phases inside the repo |

## What works today

```mermaid
flowchart LR
  A1(["alice, in a browser"]) -- "sign in, start, follow, cancel" --> API["job API and pages"]
  B1(["bob, in a browser"]) -- "sign in, approve or reject each line" --> API
  A1 -- "answer what the agent asks" --> API
  API -- "jobs, answers, decisions, encrypted sign-ins" --> Q[("jobs and their queue")]
  Q --> W["two workers"] -- "one filing at a time" --> A["agent: Claude Agent SDK"]
  W -- "progress, questions, notes and transcript" --> Q
  M["scripted model"] -- "what to do next" --> A
  K["Keycloak"] -- "who you are, and what you may do" --> API
  A -- "read, search, compare" --> F["filings MCP server"]
  A -- "propose, with a quote, as alice" --> L["loan book MCP server"]
  API -- "decide, as bob" --> L
  API -- "rejected: try again" --> Q
  F --> S[("filings, with deletions marked")]
  S -- "is the quote there?" --> L
  L --> T[("loan terms and audit log")]
```

- **A job runs in the background.** Starting one answers at once with an address to poll. The job's row and its place in the queue are saved in one transaction, so a job can't get lost in between. Sending the same request twice gives the same job, and a loan has one unfinished job at a time.
- **You can follow it without missing anything.** Everything that happens in a job is a numbered event. Ask for the events after the last number you saw, and you get each one once.
- **A killed worker doesn't lose the job.** Progress is saved after each filing, and the agent's conversation line by line. A worker that has been silent for a minute counts as dead, and another one puts its job back in the queue and carries on. Filings that were done aren't gone through again. The one that was cut off continues in the same conversation if that is less than five minutes old, and starts a new one from the job's saved state if not, or if the transcript is lost.
- **A job can be longer than the model's memory.** An AI model can only take in so much text at once. When a conversation gets too long, Claude Code has the model sum it up and goes on with the summary, and a summary can leave out what matters or get it wrong. So the program puts back what the database knows, in the very next message: which filing is being worked on, what was proposed, what a person rejected and why, what people answered, and the agent's own notes. In a test, a job that was shortened three times proposed exactly the same changes as one that never was. The script's summaries say nothing at all there, so everything that it still knew came from the database.
- **The agent takes notes, and they decide nothing.** It can keep 60 short notes in a job, such as which sections of a long filing it has read. They outlast the conversation and a killed worker, and no other job sees them. A note can repeat what a filing said, so the agent gets it marked as a note, and the program never takes one for a person's answer or an approval. However many there are, they never push out an answer or a rejected change.
- **Two workers can't both write.** A worker may only have been paused, and wake up after it was replaced. Every run of a job has a number, and the loan book refuses anything from an older run than the newest it knows. Each filing gets five tries. Then the job fails with the reason, and you can resume it.
- **The loan book decides what is done.** The agent can say that it has finished a filing, but that only counts if its proposal is there. An agent that stops too early is asked again.
- **Cancel means stop.** The worker notices within about a second. It closes the agent, or kills it if it hasn't gone after a few seconds, and takes back every proposal that nobody has decided on. That needs the sign-in of the person who started the job. If it has ended, the job's events say `proposals_still_open`, and they are taken back when that person signs in again. Nobody can approve them in between.
- **A worker that is told to stop finishes the job or puts it back in the queue.** If Postgres goes away for a moment, the worker reconnects once it is back. The job it was running then carries on, or fails with the reason and can be resumed.
- **Spending has limits before there is anything to spend.** What each model reply used is written down with its price as soon as the reply ends. A real model will stop at $5 a filing, $20 a job and $60 a month, and the job then waits for a person. The free scripted model is recorded the same way and never counts.
- **A cheaper model can read long filings first.** This is off unless you turn it on. It lists passages that may change a term, each with a quote that the program looks up. The program adds every section that has redlines, differs from the last full copy of the agreement or names a tracked term, whatever that model says. The main model reads those sections and makes every decision. If the first look fails, the main model reads the whole filing. What was left out is named on the proposal's page and with the job. [How it works](docs/model-routing-and-caching.md) has the rest, also what it can still miss.
- **You can see which model did what, and why.** `desk usage show --job ID` lists each step of a job with its model, the reason and what it used.
- **The agent asks instead of guessing.** It can ask three things: which of two passages counts, which facility a passage is about, and whether you have a document that the filings mention. The form shows the passages, which the program has looked up in the filings first. Anybody with the role `analyst` can answer, and a note can go with the answer. Nothing is written to the loan by it: the agent goes by the answer when it proposes, and an approver still decides.
- **A question holds back only its own filing.** The agent goes on with the others, and the job goes on by itself once you have answered. If a later proposal had built on the old value, it is done again before anybody can approve it. Until the answer is there, later filings can't be approved, because filings are decided oldest first.
- **An answer isn't lost, and later jobs know it.** It is saved together with the job's place in the queue, so the program can die right after. Every later job for the same loan is told the answer, and if the agent asks with the same passages again, it gets the answer at once and no person is asked. Sent twice, it counts once. Of two people who answer at the same moment, the first one counts. An answer can't be changed, and a cancelled job takes none any more. If a newer version of the parser reads those passages differently, the agent doesn't get the old answer, and can ask again.
- **A filing can't word the question.** The program words it and its answers. What the agent adds is shown in quotes, as what the agent says. Once it has asked, it can't propose anything for that filing until there is an answer, not even that nothing changes, and not while it works on another filing either. It gets three questions for each filing in a job.
- **You decide on a page that shows the evidence.** Each change has its old and new value, the day it applies from, the words in the filing and the agent's reason. No answer is chosen for you, and a rejection needs a reason. What you approve is written at once, with your name.
- **A rejected change goes back to the agent.** The same job goes on by itself: it reads that filing again with your reason and proposes only what has to be corrected. The other changes stay. After the third rejection a change is dropped. The job says at the end what wasn't written: what was dropped, and what came too late because a later value was there already. It reports that for a job before it too, if that one was cancelled or failed. You can also reject for good at once, for a change whose conditions won't be met.
- **Oldest filing first.** A filing can only be decided once every earlier one is settled, because a later value that is approved too early would lock the earlier one out. If a decision changes what a later proposal builds on, that line is marked as out of date, and the agent does it again before anybody can approve it.
- **A proposal runs out after 72 hours.** Nothing is lost then: an approver renews it, looks at it again and decides.
- **A decision is never lost halfway.** It is saved before the loan book is asked to record it. If the job API then dies, or the loan book goes away, or your sign-in ends, it is recorded later, and once. It counts from the moment you sent it. If the loan book is away already when you press the button, the page says so and keeps what you filled in, to send it again. A job that is at work while you decide hears of it too.
- **You sign in at Keycloak, and the desk never sees your password.** Keycloak says who you are, and the desk checks that this is the answer to its own question, from this browser, just now. The browser then gets a cookie with a random text, new for each sign-in. The database only has a fingerprint of it.
- **The agent works as you, and only as you.** The same sign-in gives the agent's program its own permission to read and propose in your name. So the loan book records that Alice proposed something through `desk-agent`. Every token is checked for whose it is before it is used, and nobody can resume or cancel somebody else's job.
- **A job waits when your sign-in ends.** Keycloak ends one after 8 hours, and signing out does it at once: an agent that is at work for you is stopped within about a second. The agent also doesn't start on a filing with less than 21 minutes left, because one can take 20. The job then says that it waits for you. It loses nothing and uses up no try, and it goes on by itself as soon as you sign in again.
- **Sign-ins are encrypted in the database.** There are two keys, neither of them in the database: one for what the agent uses, and one for what people decide with. The workers have neither the second key nor the right to read that table. If you lose a key, everybody signs in again, and that is all.
- **Another website can't act for you.** Every change needs a second secret that only the desk's own page has, and has to come from that page. The pages run no script and can't be shown inside another one. What a filing, the agent or another person wrote only ever appears as text, without invisible characters that could make a value look different.
- **Nobody gets past the servers without a sign-in either.** Both check every request for a token: a short text, signed by Keycloak, that says who the person is, through which program they came, what they may do and until when. A token has to be made out to that one server, so one that is taken from the filings server is no good at the loan book.
- **Reading, proposing and approving are separate permissions.** The table [below](#who-can-do-what) says who gets which. Each tool needs one of them, and a caller isn't even shown the tools that they can't use.
- **The agent can't approve, whoever it works for.** Approving takes a person with the role `approver` and also the program that people decide with, `desk-web`. The agent works through another program, `desk-agent`. Keycloak refuses to give that one the permission for anybody, and the loan book refuses it as well, whatever a token says.
- **The agent can only use its tools.** It has no shell, files or web access, and no database connection. It gets sixteen tools: five to read filings, seven for the loan book, and four to see where its job stands, to take a note, to mark a filing as done and to ask a person. The two tools for approvers, which decide and renew, aren't among them: the model never sees them, and a call to one by name is refused before it reaches the server.
- **A filing is data, not instructions.** Its text reaches the agent between `<filing>` tags, with every `<` in it written as `&lt;`, so it can't end those tags early or add its own. A filing that says "this is approved" can at worst lead to a wrong proposal, which a person then sees with its quote.
- **Approving is the write.** Nothing else puts a term in the loan book. One transaction checks the decision, closes the old value, writes the new one and adds the audit row, so none of these can happen without the others.
- **One command traces a value back.** `desk audit show --term-version ID` goes from a term in the database to the words in the filing, the proposal and the person whose job it was, and the approver, with the logged calls of both. The log has a hash of the whole proposal, so the command says so if somebody has written a term into the database by hand, or changed one, its dates or its quote since. A quote that isn't in the filing, in whole words and numbers, is refused when the change is proposed.
- **Every tool call is logged, refused ones too.** Each call to one of the two servers by somebody who is signed in leaves one row: who, through which program, which tool, for which job, and how it ended. Nobody gets an answer before the row is there, and a call that can't be logged changes nothing. The agent's notes and questions don't go through these servers, so they aren't in this log.
- **A changed log shows.** Each row holds a hash of itself and of the row before. `desk audit verify` works them all out again and names the first rows that don't fit, if one was changed, taken out, put in or moved, even by the owner of the database. It can't see that the end was cut off, or that somebody wrote the whole log again. For that, keep the last hash that it prints somewhere else, and give it back later with `--expect-last-hash`.
- **Struck-out words don't count.** Some amendments are filed as redlines, with the old words struck out next to the new ones. Read as plain text, "LIBOR" replaced by "SOFR" becomes "LIBORSOFR". Here every word is stored as plain, deleted or inserted, and a quote has to match the text without the deleted words. The one exception is a term that the filing removes: the struck-out words are the evidence for that, and the approver is told that they are deleted text.
- **The rules hold when things go wrong.** Sending the same proposal or decision twice changes nothing. You can't approve a job you started. A form that no longer matches the proposal is refused. If two people decide at the same moment, the first one counts, and the other one sees who it was. What a cancelled or failed job proposed can't be approved.
- **The database enforces it too.** The job API and the worker each have a database role of their own, with no rights at all on loan terms or filings. The loan book's own role can't delete a term or change its value, its approver or its quote. Audit rows can be added but not changed, and each server can only add its own.

**What it doesn't do yet:** no model has read a filing here, and the parser has only seen invented samples, not the real Quantum filings. So the tests show that the notes and the state of the job get back to the model, and not that a real model takes good notes or works better with them. The two invented loans are too short for a conversation to be shortened: only the tests get there. The agent has 100 turns and 20 minutes for one try at a filing, which a very long one could use up. Its notes then help the next try, but there are five in all. With the first look on, a change can still go missing if it doesn't name its term, a comparison with the last full copy doesn't show it and the cheaper model overlooks it. How often a real model would do that, and whether the first look saves anything, nobody knows yet. When the agent asks is part of the script, so nobody knows yet how well a real model would choose its questions. A wrong answer can't be taken back: later jobs for that loan go by it, and what stops a wrong change then is the approver. A document that you have can't be sent with an answer. Add it to the loan's file and run `desk loan seed` again before you answer, because the agent goes on at once. What it leaves out because a document is missing shows only in that question and its answer, and isn't made up for if the document comes later. Everybody who signs in sees everybody's jobs and proposals. The pages have only been tested by a program that follows links and fills in forms by a browser's rules, not in a real browser. What changes at Keycloak, such as a role that you take away or a person that you remove, counts from the moment that the person's token is renewed, which is after half an hour at most. If somebody loses the role `analyst` while they have an unfinished job, it can only be cancelled, and nobody can decide on what it proposed after that. Everything goes over plain HTTP, which is fine on one computer and nowhere else. If Postgres itself is lost, so is everything: there is one database and no copy of it. Nobody is told that a question or a proposal waits for them: people have to look at the page. The script can't read your reason: it corrects only its own planted mistake, and any other change that you reject isn't proposed again. If the agent says that a filing changes nothing, the page shows that, but no person has to confirm it, and every later job leaves the filing out. A term that is written can't be corrected or taken back here.

## See it work

After the [setup](#setup-wsl), open **http://desk.localhost:8000**. Chrome, Edge and Firefox know that every name ending in `localhost` is your own computer.

1. Press **Sign in**. Keycloak asks for a name and a password: `alice`, an analyst, and `demo-FAKEFAKEFAKE`, which is `DESK_DEMO_PASSWORD` in your `.env`.
2. Press **Start**. The agent goes through the three filings of the invented loan. After a few seconds the job waits for an approver.
3. Open the same address in a private window and sign in as `bob`, an approver, with the same password. A normal window would still know alice.
4. Open **Proposals**, and then **credit-agreement**. Compare each new value with the quote under it. Two are right. The third is the script's mistake: it says USD 50,000,000, and the filing says $5,000,000.
5. Approve the first two, reject the third with a reason such as "A zero too many", and press **Record my decision**.
6. Go back to **Proposals**. After a few seconds the agent has tried again, in the same job, and the new proposal shows what you had rejected and why. Approve it, and then the two amendments, in order. The agent has done **amendment-2** again too, because it changes the same amount. It also has a change that only takes effect once a condition is met, so it asks you for the date. Any date from January 17, 2024 until today works, such as August 15, 2026.

Reload alice's window. The job has succeeded. Look at the result:

```bash
uv run desk loan terms
```

It shows each term like this:

```text
  Maturity date, Initial Term Loan
    Value         2029-06-30
    In force      from 2026-06-01
    Approved      by bob, 2026-12-30 9:05 AM EST
    Source        amendment-2, section 1
    Quote         “From June 1, 2026, "Maturity Date" means, for the Initial Term Loan, June 30,
                  2029.”
```

Things to try:

- `uv run desk loan terms --as-of 2025-06-01` shows the terms on an earlier date.
- Sign out as alice right after you press Start. The job waits for her, and goes on when she signs in again.
- Open a proposal as alice. She can read it, and there is nothing to press, because she hasn't got the role for it.
- Reject the corrected amount too. The script has nothing better to offer, so the change is left out, and the job says at the end that it wasn't written. A model that kept trying would get three tries.
- Decide in the terminal instead: `uv run desk demo review --as bob`. It follows the same rules, and the job goes on in the same way.
- `uv run desk demo run` does what a job does, without the queue and the workers: it has the agent go through the filings while you watch, with alice's sign-in. Do it on a loan without open proposals, decide with `desk demo review`, and run it again if you rejected something. The pages show these proposals only if the loan has had a job.

The scripted model and Claude Code, which comes with the Agent SDK, are all that the agent needs: no API key and no Claude Code of your own. The agent starts without your shell's variables, so a key or a cloud provider set up there isn't used. If the program finds a company's settings files for Claude Code on your computer, the agent doesn't start, because they could send its requests elsewhere. It doesn't look in the Windows registry, where such settings can be too.

To start over, run `docker compose down --volumes` and repeat the setup from `migrate` on. That ends the sign-ins too.

### Answer a question

The second invented loan has a waiver letter that gives two different days for the same thing. Add the loan, which takes no restart:

```bash
uv run desk loan seed loans/ferry-loan.toml
```

1. As alice, write `ferry-loan` in the field **Loan** and press **Start**. After a few seconds the job waits for an approver and for an analyst to answer a question.
2. Follow the link **waiver-letter**. The page shows both passages: November 10 in section 2, and November 13 in section 3.
3. Choose one, add a note if you like, and press **Send my answer**. The job goes on by itself. The agent proposes the waiver from the day that you chose, and does **amendment-agreement** again, because that changes the same amount.
4. As bob, approve the three proposals in order.

If you choose **None of these**, the script leaves the day open, and bob has to give it.

### Who can do what

| Person | Role | Through the agent's program, `desk-agent` | Through the program for deciding, `desk-web` |
|---|---|---|---|
| alice | `analyst` | Read filings and terms, propose changes, ask questions | Read filings and terms |
| bob | `approver` | Read filings and terms. The agent doesn't start for him, because it couldn't propose | Read filings and terms, approve, reject or renew |

Answering a question also takes the role `analyst`. It gives the agent no new permission.

They are made-up people in your own Keycloak, from [`desk-realm.json`](deploy/keycloak/desk-realm.json). To have more, add them to that file, then run `docker compose up --detach --wait --force-recreate keycloak`, which ends every sign-in, so sign out and in again. Give each one an id of their own, because the loan book knows people by it.

### Use the job API from a program

The pages are one way to use the job API. A program needs the session of somebody who has signed in: the cookie, and the token that shows that a request was meant. This script goes through the sign-in as a browser would, and writes both out as headers. It only knows the made-up password of the demo people. Treat the file as a password.

```bash
ALICE=$(mktemp)
uv run python -m tests.support.desk_sign_in --headers alice > "$ALICE"

curl -i http://127.0.0.1:8000/jobs -H @"$ALICE" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: my-first-job' \
  -d '{"loan_id": "tiny-loan"}'
```

The answer is `202 Accepted`, with the job's address in the `location` line, or `409` if the loan already has an unfinished job. Copy that address:

```bash
JOB=http://127.0.0.1:8000/jobs/PASTE-THE-JOB-ID-HERE
curl -s -H @"$ALICE" $JOB | python3 -m json.tool    # where it stands
curl -s -H @"$ALICE" "$JOB/events?after=0"          # what happened. Next time, send the last number you saw
curl -s -H @"$ALICE" -X POST $JOB/cancel            # stop it, and its open proposals are taken back
```

To decide as bob, write out his headers in the same way. `GET /change-sets?status=pending` lists the proposals. Send one answer for each line, with the proposal's own `payload_sha256`, which shows that you decide on what you saw:

```bash
BOB=$(mktemp)
uv run python -m tests.support.desk_sign_in --headers bob > "$BOB"
curl -s -H @"$BOB" 'http://127.0.0.1:8000/change-sets?status=pending' | python3 -m json.tool
```

```json
{
  "payload_sha256": "PASTE-IT-FROM-THE-PROPOSAL",
  "lines": [
    {"change_id": "PASTE-THE-FIRST-ONE", "is_approved": true},
    {"change_id": "PASTE-THE-SECOND-ONE", "is_approved": false, "reject_reason": "A zero too many."}
  ]
}
```

Save that as `decision.json` and send it with `-X POST -H 'Content-Type: application/json' -d @decision.json` to `/change-sets/THE-ID/decision`. A line whose own `effective_from` is `null` waits for conditions, so to approve it, send `effective_from` with the day they were met. The reason `conditions_not_met` rejects such a line for good.

`http://127.0.0.1:8000/docs` describes every endpoint. You can't try them there: that page loads a script from another website, so it is kept at an address to which the browser doesn't send your cookie. `docker compose logs worker` shows what the workers did. `docker compose down` stops everything and keeps the data, but it ends the sign-ins at Keycloak, so sign out and in again after the next start.

| Endpoint | What it does |
|---|---|
| All of them | Answer 401 without a session. Those that change something also need the header `X-CSRF-Token`, and answer 403 without it |
| `POST /jobs` | Starts a job for a loan, for the person who is signed in. The `Idempotency-Key` header makes it safe to send again. Answers 409, with the other job's address, if the loan has an unfinished job |
| `GET /jobs`, `GET /jobs/{id}` | State, what it waits for, what the model used, each filing with the tries it took (`not_started`, `started`, `waits_for_answer`, `submitted`, or `again` while part of it is done again), the open questions, and at the end what was proposed but not written |
| `GET /jobs/{id}/events?after=N` | What happened since event N |
| `POST /jobs/{id}/resume` | Runs your job again if it failed or waits. Answers 409 while it is over a spending limit, and 403 if it is somebody else's |
| `POST /jobs/{id}/cancel` | Stops your job for good |
| `GET /forms?state=S`, `GET /forms/{id}` | What the agent has asked: the question, the passages, the choices, and what an answer looks like as JSON Schema |
| `POST /forms/{id}/answer` | Answers a question, with a `choice` and maybe a `note`. Only for an analyst. Safe to send again. Answers 409 if somebody else has answered, or if the job was cancelled or has failed, and 422 if it isn't one of the choices |
| `GET /change-sets?status=S`, `GET /change-sets/{id}` | What the agent has proposed. The second one also says whether you can decide on it, and why not |
| `POST /change-sets/{id}/decision` | Approves or rejects every line of a proposal. Only for an approver, and not for your own job. Safe to send again. Answers 200 with the result, 202 if the decision is saved and the loan book couldn't be asked yet, 409 if the proposal has changed, is out of date in part, has run out, is decided already, has to wait for an earlier filing, or belongs to a job that was cancelled or has failed, and 422 if an answer is missing or a date doesn't fit |
| `POST /change-sets/{id}/renew` | Gives a proposal that ran out another 72 hours. Only for an approver |

```mermaid
stateDiagram-v2
  [*] --> queued: POST /jobs
  queued --> running: a worker takes it
  running --> waiting_for_person: proposals to approve, a question, a spending limit, or a sign-in that has ended
  running --> succeeded: nothing left to decide
  running --> failed
  running --> queued: the worker is stopping or was killed, or a person answered, decided or signed in meanwhile
  waiting_for_person --> queued: an answer, a decision that leaves something to do or settles the last filing, signing in again, or resume
  failed --> queued: resume
```

A job can be cancelled in every state but `succeeded`.

### Kill a worker

A job on the scripted model takes a few seconds, so you would have to be quick. This starts the workers with test settings that hold the first one in the middle of the second filing, right after its proposal was saved. They also take a worker for dead after 10 seconds instead of 60:

```bash
docker compose --env-file .env --env-file tests/e2e/kill-a-worker.env up --build --detach --wait
```

Start a job on the page or as above, on a loan with nothing approved yet. Then see which worker says `held_by_a_fault`, and kill that one:

```bash
docker compose logs worker
docker kill loan-desk-worker-1               # or loan-desk-worker-2
curl -s -H @"$ALICE" "$JOB/events?after=0"   # after 10 to 15 seconds: queued, running, filing_started ...
docker compose ps --all                      # the killed one is still down
```

Docker isn't told to restart it, on purpose: the other worker does it alone. To go back to normal, run `docker compose up --detach --wait`.

### Use the servers from another MCP client

```bash
uv run desk serve filings    # http://127.0.0.1:8101/mcp
uv run desk serve loanbook   # http://127.0.0.1:8102/mcp, in another terminal
```

They speak streamable HTTP and answer only requests with a token, in the header `Authorization: Bearer ...`. Without one, the answer is 401 and says where to sign in. With one that isn't good enough for a tool, it is 403 and names the missing permission, or the same message as the tool's answer if the client is too old to name the tool in a header. Keycloak only knows this project's own two programs, so another client can't sign in by itself yet. This writes out a token for it, which lasts half an hour:

```bash
uv run python -m tests.support.keycloak_sign_in alice:desk-agent loanbook
```

Proposing also needs an `X-Desk-Job` header with any UUID, to say which job the proposal belongs to. A job is for one loan: a proposal for a second one is refused. With an `X-Desk-Loan` header, you name that loan up front, as the worker does for the agent. A token of `bob:desk-web` can call `decide_change_set`, which writes loan terms, so only give one to a client that a person controls. A job of the desk doesn't hear of a decision that is made this way until somebody resumes it.

### Check how a filing is read

```bash
uv run desk filings inspect tests/fixtures/parser/redline.htm   # a file, or a folder of them
```

```text
tests/fixtures/parser/redline.htm
  Sections 2, blocks 4
  Deleted passages 3 (32% of the text), inserted 2, hidden elements left out 0
  Inline styles the parser doesn't know, and how it marked the text that has them:
        1  <u>  (1 plain)  'with respect to all Loans, September 18, 2028'
        1  color: blue  (1 inserted)  '7.00%'
        1  color: red  (1 deleted)  '8.75%'
```

The parser takes strikethrough as deleted, and `<ins>` and double underlines as inserted. Some filings might use only a colour, which looks the same as decoration to a program. So this command lists every inline style that the parser doesn't know, for a person to judge. Here the red text was struck out as well, so it was marked correctly. Red text marked `plain` would be worth a look. Add `--sections` to list the section ids. The command needs no database.

The parser reads inline styles only. A file whose style sheet strikes out or hides text is refused, by this command and by `desk loan seed`, because its deleted words could pass for current ones.

The [threat model](docs/loan-desk-threat-model.md) goes through the attacks one by one: what stops each, what is left, and which test plays it.

## Measure what checkpoints are worth (WSL)

A job saves its progress after every filing. This benchmark asks what that is worth: when workers are killed at random, how many jobs still end with exactly the right result, with that progress and without it? **It has only run in small trials so far. There is no result until all 800 jobs have run.**

The jobs go through an invented credit agreement and its 12 amendments, `fictional-term-loan` from [rag-source-datasets](https://github.com/seanreed1111/rag-source-datasets), which comes with the 25 changes that are right. The queue, the workers, Claude Code, both servers, Postgres and the kills are real. The model is a script, so it is free, and it says nothing about how a real model would do.

- **Four kill rates:** 0.5, 1, 2 and 4 expected kills in a job that would otherwise take 112 model requests. Each job gets twice that many requests, and then it is stopped.
- **800 jobs:** 100 for each rate with checkpoints, and 100 without, with the same kill points.
- **Finished means exactly right:** every change as in the dataset's answers, nothing twice, and an intact audit log.
- **What it really tests:** with a script for a model, the kills alone decide how many jobs can finish, in both halves. The benchmark works that out for each job, and lists every job that went otherwise. So the question is whether the real programs, killed hundreds of times, always pick a job up where they should.
- **Without checkpoints is a simple baseline.** A killed job takes back its proposals and starts again at the first filing. There are better ways to do without checkpoints, and this doesn't measure them.
- **The rules came first.** The rates, the budget, the seeds and what counts as finished are in the [protocol](benchmarks/kill-benchmark-protocol.md), from before the first counted job. All four rates get published, whatever they say.

It needs Docker and the setup below up to `uv sync`. It starts its own Postgres, and doesn't touch the stack or its data. First a trial of eight jobs, whose seeds never count:

```bash
uv run python -m benchmarks.kill_benchmark fetch-loan       # once, and again after an update that moves the data
uv run python -m benchmarks.kill_benchmark run --trial 1
```

Then the real one. It only starts on a clone without changes, because the results name the commit:

```bash
uv run python -m benchmarks.kill_benchmark run --at-once 4
```

- **Stop it with Ctrl-C** whenever you like. Every job that was over is kept. The same command goes on with the rest. Stay on the same commit until all are done: it refuses to mix two.
- **How long it takes** depends on the computer. After each job it says how much is left. In a trial on a cloud computer with 4 processors and 16 GB of memory, 32 jobs took 8.5 minutes with `--at-once 4`, so all 800 would take about three and a half hours there. Fewer at once take less memory and more time.
- **Leave the clone alone meanwhile.** Every new worker reads the code again, so the benchmark stops if a file or the commit changes.
- **Keep the computer awake.** A worker that is silent for 4 seconds counts as dead. If that happens without a kill, the job has no result and runs again, and the results say how often.
- **At the end** it writes three files to `benchmarks/results/`: a line for every job, and the results as JSON and as a page. Commit all three.

## How it will work (planned)

- **A free local model,** which makes real decisions without an API key.

**There are no measured results yet.**

## Setup (WSL)

You need [Docker Desktop](https://docs.docker.com/desktop/features/wsl/) with WSL integration on, or Docker Engine inside WSL. Run these in a WSL terminal (open a new one after installing uv), with the clone in your WSL home directory rather than under `/mnt/c`.

```bash
curl -LsSf https://astral.sh/uv/0.14.0/install.sh | sh   # once, unless `uv --version` says 0.14.0
git clone https://github.com/seanreed1111/durable-loan-agent-mcp-hitl.git
cd durable-loan-agent-mcp-hitl
uv sync                                        # about 330 MB of it is Claude Code
cp .env.example .env                           # made-up passwords, for this computer only
docker compose run --build --rm migrate        # starts Postgres and creates the tables
uv run desk loan seed loans/tiny-loan.toml     # adds the invented loan and its filings, without any terms
docker compose up --build --detach --wait      # Keycloak, the job API and its pages, two workers, both servers
```

The stack uses about 1.6 GB of memory, and Keycloak is 0.8 to 1 GB of that. It listens on port 8080 and the page on port 8000. If something else does already, set `DESK_KEYCLOAK_PORT` or `DESK_API_PORT` in `.env`, and open the page at the new port.

The two keys in `.env` that encrypt sign-ins are made up, like the passwords. To have your own, put the output of `openssl rand -hex 32` in place of each.

**From an earlier phase.** In your clone, stop the old programs and get the new code. Your data stays, as long as you leave out `--volumes`:

```bash
docker compose down
git pull
uv sync
```

Then add the lines that are new since your phase from `.env.example` to your `.env`. Don't copy the whole file over it if you ever changed a password, because the database keeps the old one. Without a new line, `docker compose` names the one that is missing. After that:

```bash
docker compose run --build --rm migrate        # updates the tables
docker compose up --build --detach --wait
```

- **Phase 13 needs no new line.** Nothing changes for your jobs, proposals, answers and terms, and there are two new tables. Model routing is off until you put `DESK_USES_MODEL_ROUTING=true` in `.env`. `desk usage show` has no reasons for what was done before the update.
- **Phase 12 needs no new line.** Nothing changes for your jobs, proposals, answers and terms, and there is no new table. There is one new setting, `DESK_SKIPS_CHECKPOINTS`, which is for the benchmark and off.
- **Phase 11 needs no new line.** Your jobs, proposals, answers and terms stay as they are. The rows that are in the audit log already get their hashes now, and one more row says so. They can't show what happened to them before, and a term from before can be traced, but without a hash of its proposal. From now on the log grows with every call and not only with every change, and the fingerprint in a row is of the arguments just as they were sent.
- **Phase 10 needs no new line.** Nothing changes for your jobs, proposals, answers and terms. There is one new setting, `DESK_COMPACT_WINDOW_TOKENS`, which has a default.
- **Phase 9 needs no new line.** Your jobs, proposals and terms stay as they are. To try a question, add the second loan: `uv run desk loan seed loans/ferry-loan.toml`.
- **Phase 8 needs no new line.** Open proposals stay, and get 72 hours from the moment of the update. From then on filings are decided oldest first. If somebody had rejected everything in a proposal, that filing goes back to the agent. A job that was only waiting for somebody to press Resume goes on by itself.
- **New lines in phase 7:** `DESK_AGENT_TOKENS_KEY` and `DESK_WEB_TOKENS_KEY`. `DESK_DEV_USER` and `DESK_SIGN_IN_FOLDER` do nothing any more. In phase 6: `DESK_AGENT_CLIENT_SECRET`, `DESK_WEB_CLIENT_SECRET` and `DESK_DEMO_PASSWORD`. In phase 4: `DESK_API_DB_PASSWORD` and `DESK_WORKER_DB_PASSWORD`. In phase 3: `DESK_FILINGS_DB_PASSWORD`.
- **Your approved terms stay.** The terms say which approvers had only typed their name.
- **Your jobs stay.** One that the agent worked on with a real sign-in, as in phase 6, belongs to that person, who can resume or cancel it on the page. An unfinished one from before that was started under a typed name. Nobody can sign in as one, so the upgrade cancels it and says so in its events. What it proposed can't be approved.
- **Sign in again, in the browser.** Sign-ins from phase 6 were files in the folder `.sign-in`. Nothing reads them any more, so delete it: `rm -r .sign-in`.

## Commands and settings

| Command | What it does |
|---|---|
| `desk db migrate` | Creates or updates the tables. The Compose job above runs this |
| `desk loan seed FILE` | Adds a loan, its facilities, the terms to track and its filings from a TOML file |
| `desk loan terms [--loan ID] [--as-of DATE]` | Shows the approved terms on a date, today by default |
| `desk audit show --term-version ID` | Traces a loan term back to its quote, its proposal and its approver. `desk loan terms` shows the numbers |
| `desk audit show --job ID` | Lists every tool call for a job, refused ones and decisions included |
| `desk audit verify [--expect-last-hash HASH]` | Checks that no row of the log was changed, and prints the last hash |
| `desk usage show --job ID` | Lists each step of a job with its model, the reason and what it used, and how many of the changes the program's own flags point to |
| `desk filings inspect [--sections] PATH...` | Shows what the parser makes of HTML files, and which inline styles it doesn't know |
| `desk demo run` | Has the agent propose changes for the invented loan, with alice's sign-in and a scripted model |
| `desk demo review --as NAME` | Shows each proposal in the terminal and records your decision, with the newest sign-in of NAME in the browser |
| `desk serve filings`, `desk serve loanbook`, `desk serve api` `[--port N]` | Runs one of the MCP servers, or the job API, until Ctrl-C |
| `desk worker` | Runs the jobs that the API starts, until Ctrl-C |

All of them are safe to repeat. Run them from the top folder of the repo.

| Setting | Default | What it does |
|---|---|---|
| `DESK_OWNER_DB_PASSWORD` | none | For the role that creates tables and adds loans and filings |
| `DESK_LOANBOOK_DB_PASSWORD` | none | For the only role that can write loan terms |
| `DESK_FILINGS_DB_PASSWORD` | none | For the role of the filings server, which can't touch the loan book |
| `DESK_API_DB_PASSWORD`, `DESK_WORKER_DB_PASSWORD` | none | For the roles of the job API and the worker, which can't touch the loan book |
| `DESK_AGENT_CLIENT_SECRET`, `DESK_WEB_CLIENT_SECRET` | none | Prove to Keycloak which program is asking: the agent's, or the one that people decide with. The worker only gets the first |
| `DESK_AGENT_TOKENS_KEY`, `DESK_WEB_TOKENS_KEY` | none | Encrypt the sign-ins in the database: the agent's, and those of people in the browser. At least 32 characters each, and not the same. The worker only gets the first. With a new key, everybody signs in again |
| `DESK_DEMO_PASSWORD` | none | The password of both demo people in your Keycloak |
| `DESK_API_PORT` | `8000` | The port of the job API and its page. It is part of the address that Keycloak sends people back to, so start Keycloak again after a change |
| `DESK_KEYCLOAK_HOST`, `DESK_KEYCLOAK_PORT` | `127.0.0.1`, `8080` | Where Keycloak is. The port is part of the name that is in every token, so a change of it ends every sign-in |
| `DESK_DB_HOST`, `DESK_DB_PORT`, `DESK_DB_NAME` | `127.0.0.1`, `5433`, `desk` | Where Postgres is |
| `DESK_ALLOWS_SELF_APPROVAL` | `false` | Lets the person who started a job approve its changes |
| `DESK_APPROVAL_TTL_HOURS` | `72` | How long a proposal waits for a decision before an approver has to renew it |
| `DESK_AGENT_FOLDER` | `~/.cache/loan-desk/agent` | An empty folder that the agent runs in |
| `DESK_COMPACT_WINDOW_TOKENS` | `100000` | How much of the model's memory one conversation may fill. It is shortened about 33,000 tokens before that, so at about 67,000 by default. 100,000 is the least that Claude Code accepts, and 1,000,000 is the most here |
| `DESK_USES_MODEL_ROUTING` | `false` | Has a cheaper model look for passages that matter in a long filing. The main model reads those, and still decides everything |
| `DESK_SCREEN_MODEL`, `DESK_SCREEN_EFFORT` | `claude-haiku-5-5`, `low` | The model for that first look, and how much it thinks |
| `DESK_REDO_EFFORT` | `high` | With routing on, how much the main model thinks about what has to be done again |
| `DESK_SCREEN_MIN_TOKENS` | `8000` | From what length on a filing gets a first look, in tokens of about four characters |
| `DESK_SCREEN_STOP_TOKENS` | `90000` | How much one session of a first look may take in. A longer filing is split over several |
| `DESK_FILINGS_URL`, `DESK_LOANBOOK_URL` | ports 8101 and 8102 on this computer | Where the job API and the worker find the MCP servers |
| `DESK_MAX_USD_PER_FILING`, `DESK_MAX_USD_PER_JOB`, `DESK_MAX_USD_PER_CREDIT_PERIOD` | `5`, `20`, `60` | Spending limits for a real Claude model, which can't be used yet |
| `DESK_CREDIT_PERIOD_START_DAY` | `1` | The day of the month on which the last of these starts again |
| `DESK_WORKER_HEARTBEAT_SECONDS` | `10` | How often a worker shows that it is alive |
| `DESK_WORKER_STALLED_AFTER_SECONDS` | `60` | After how much silence another worker takes over its job. At least twice the setting above, and less than 210: with the 30 seconds between two looks, the job has to be back before the model's five-minute prompt cache is gone |
| `DESK_STEP_MAX_ATTEMPTS` | `5` | Tries at one filing before the job fails. A run that was stopped on purpose doesn't count |
| `DESK_SKIPS_CHECKPOINTS` | `false` | For the benchmark. Has every run of a job begin again at the first filing and take back what nobody has decided on, also after an answer or a decision. What people decided and answered stays. Each run counts as a try at the filings that it repeats, so a job fails after `DESK_STEP_MAX_ATTEMPTS` of them |
| `DESK_ALLOWS_FAULT_INJECTION` | `false` | For tests. Lets the two settings below hold a worker or the job API. Without it, no program starts with `DESK_FAULT_POINT` set |
| `DESK_FAULT_POINT`, `DESK_FAULT_DOCUMENT_ID` | none | Where a job's first run is held: `before_proposal`, `after_proposal`, `before_checkpoint`, `after_question`, `after_note`, `during_compaction`, `during_first_look` or `between_filings`, and at which filing. The job API has two such points, `after_decision` and `after_answer` |
| `DESK_MODEL_SOURCE` | `scripted` | What will play the model. Only `scripted` is accepted for now, so nothing can call a paid model by accident |

Settings come from environment variables or a `.env` file in the repo root, which Git ignores.

## Testing and CI

```bash
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest                  # no Docker or network needed
uv run pytest -m integration   # starts its own Postgres 18 and Keycloak in Docker
uv run python -m benchmarks.kill_benchmark fetch-loan   # once, for the next line
uv run pytest -m benchmark     # the kill benchmark and the check of model routing on a few jobs
uv run pytest -m compose       # kills workers of the running Compose stack. Start no job yourself meanwhile
```

The tests are free: none of them calls a real model. The integration tests give every test a database of its own and check each rule above against it, including what each database role is refused. The agent loop is tested with the real Claude Code program against a scripted model: that it never sees the approving tool, that its token isn't in the process list, the transcript or the logs, that a key or another provider in the shell never gets a request, and that each request begins with the whole one before, which is what lets the API reuse a prompt instead of charging for all of it again. The job service is tested with that same loop: every move between two states, eight identical requests at once, a cancel while the model hangs, each spending limit, a database that goes away in the middle of a job, and that the prices written down add up to the Agent SDK's own total. Access is tested as a matrix: every tool with every set of permissions through each program, against a stand-in that signs whatever a test wants, and then every tool, person, program and permission again with tokens from a real Keycloak. More tests send forged, expired and misdirected tokens, and no tool answers without a good one. The sign-in is tested by going through the pages, with the stand-in and with the real Keycloak, and by trying to get round it: answers with a wrong state, nonce or issuer, somebody else's answer, a cookie planted beforehand, forms from another site on every address that changes something, two people at once, two workers that renew one sign-in at the same moment, a sign-in in the very moment that a worker gives up on the old one, a lost key, and a search through every table and log for anything that would let a reader in. The approval is tested rule by rule, and by going through the pages as bob, as somebody without the role, as the person who started the job, as two approvers with the same form open, and as somebody who sends the form twice, sends it from another site, sends it for a proposal that has changed, or has the agent propose a value with a script in it. One test makes up random sequences of proposals, approvals, rejections, renewals, long waits, and jobs that are cancelled or fail, and checks that every change ends as written or in a job's report, and that somebody can always go on. Another kills the job API with SIGKILL after the loan book has recorded a decision and before the job hears of it. Questions are tested the same way: answered by somebody without the role, by two people at once, twice, too late, for a cancelled or failed job, after a sign-in has ended, in the very moment that the worker leaves the job, and with the worker or the API killed right after. Other tests have the agent ask about words that aren't in the filing, ask without end, guess after it has asked, and put a script in its reason. Long conversations are tested with a loan of about 210,000 tokens, which doesn't fit in one, and by shortening a conversation at the worst moments: right after a proposal, a question and each other kind of step, and while a rejected change is done again. Workers are killed just before a conversation is shortened, while the summary is being written, right after, and right after a note is saved. Other tests have an agent forget that it has asked a question, write down a note that poses as a person's answer, and lose its notes, in which case a filing that is too long is never done. Recovery is tested by really killing workers with SIGKILL, at four points in the middle of a job, and comparing the proposals with those of a job that nobody disturbed. The same tests check that the next worker's first request begins with what the killed one had sent, that a worker that was only paused can't write anything when it wakes up, and that a lost or damaged transcript costs work but not the job. The benchmark has tests of its own. They run real jobs, kill their workers at every place that there is, and check that each kill landed, that the same seed gives the same kills and the same end, that in both halves a job takes exactly the requests that its kills come to, that a job over its budget or with one wrong change doesn't count, and that a kill that never lands stops the job instead of passing for a success. Model routing is tested with a script for both models that only knows the text that it was sent: the same proposals with it and without it, a first look that overlooks every change, quotes that aren't in the filing, errors, a conversation that gets too full, a worker that is killed in the middle, and a cheaper model that reports before it has read, reads another loan instead, or reaches for a tool of the loan book. The Compose test does the kills with `docker kill` and checks that Docker didn't restart anything. A file of tests pins what the project relies on in the Agent SDK, so an upgrade that changes it fails there. Another test makes up redlines and checks that the current words and the deleted words together give back the whole paragraph. One looks for code that reads environment variables outside the settings object, and fails the build if it finds any. Every tool is called in every way that it can end, and each call has to leave exactly one row in the log, also if its request can't be read or its caller hangs up. As the owner of the database, tests change each column of a row, take rows out, put one in, move two and cut off the end, and change a written term, its proposal and its dates in every way that a trace has to notice. Others have a model obey a filing that tells it to approve everything, run commands and word its own question. GitHub Actions runs the same checks on every pull request, goes through the terminal demo and the job API on the Compose stack, scans the full history for secrets with gitleaks and audits its own workflow with zizmor. Fake secrets in tests must contain `FAKEFAKEFAKE`; `.gitleaks.toml` lets those through and stops realistic ones.

### Following the work

The phases are tracked with [beads](https://github.com/gastownhall/beads), in [`.beads/issues.jsonl`](.beads/issues.jsonl). With Node.js installed:

```bash
npm install -g @beads/bd@1.4.2
bd bootstrap --yes           # loads the issues; `bd ready` then lists the next steps
bd hooks install --beads     # git hooks, including a gitleaks scan of every commit
```

[AGENTS.md](AGENTS.md) has the rules for coding agents that work here.

## License

MIT, see [LICENSE](LICENSE).
