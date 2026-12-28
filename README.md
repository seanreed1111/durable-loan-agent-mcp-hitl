# durable-loan-agent-mcp-hitl

A long-running AI agent that will read loan amendments and propose updates to a loan database, for lending teams that need a named person to approve every change.

> **Status:** in progress, phase 1 of 16. **You can already take one invented loan from amendment to approved change:** changes are proposed for three short filings, you approve or reject each one in the terminal, and Postgres keeps the result with your name and the quote behind it. **There is no AI in it yet.** The agent follows a fixed script, so what this shows is the approval and the record, not the reading. Everything marked **planned** below is a design, not a result.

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
| Docker Compose | v2 or later | Starts the database and creates its tables with one command |
| pytest, testcontainers | 9.2.0, 4.15.0 | Tests, with a real Postgres for everything that touches the database |
| Ruff, ty | 0.17.8, 1.5.0 | Lint and format, type checks |
| GitHub Actions, gitleaks, zizmor | 8.30.1, 1.33.1 (the last two) | Run every check, block committed secrets, audit the workflow itself |
| beads (`bd`) | 1.4.2 | Tracks the 17 phases inside the repo |

**Planned**

| Technology | Version | What it is for |
|---|---|---|
| Claude Agent SDK | 0.2.205 | Runs the agent loop |
| Model Context Protocol (`mcp`) | 2.4.1 | Two servers that give the agent its tools: one for filings, one for the loan book |
| Keycloak | 26.8.4 | Sign-in, and separate permissions to read, propose and approve |
| FastAPI, procrastinate | 0.169.1, 3.12.0 | The job API and its queue |

## What works today

```mermaid
flowchart LR
  F["three invented filings"] --> A["scripted agent"]
  A -- "propose, with a quote" --> L["loan book"]
  P(["you, in the terminal"]) -- "approve or reject each line" --> L
  L --> T[("loan terms and audit log")]
```

- **Approving is the write.** Nothing else puts a term in the loan book. One transaction checks the decision, closes the old value, writes the new one and adds the audit row, so none of these can happen without the others.
- **Every value can be traced.** `desk loan terms` shows who approved it, when, and the words in the filing it came from. A quote that isn't in the filing is refused when the change is proposed.
- **The rules hold when things go wrong.** Sending the same proposal or decision twice changes nothing. You can't approve a job you started. A form that no longer matches the proposal is refused. A change built on a value that was rejected is marked as out of date and not written, and the other lines go on.
- **The database enforces it too.** The roles that the planned job service will use have no rights on loan terms. The loan book's own role can't delete a term or change its value, its approver or its quote. Audit rows can be added but not changed.

**What it doesn't do yet:** names are typed, and nothing checks them until sign-in arrives in phase 7. A rejected change isn't sent back to the agent to be corrected. The terminal shows the oldest filing first, but the loan book doesn't insist on that order yet. Both come in phase 8.

## See it work

After the [setup](#setup-wsl):

```bash
uv run desk demo run                # the scripted agent proposes changes
uv run desk demo review --as Dana   # approve (a) or reject (r) each one
uv run desk loan terms              # the result
```

The review shows each change like this. The third filing has a change that only takes effect once a condition is met, so it asks you for the date. Any date after January 16, 2024 works, such as `2026-08-15`.

```text
  Maturity date, Initial Term Loan
    Old value     2028-01-16
    New value     2029-06-30
    Effective     2026-06-01
    Sec. 1        “From June 1, 2026, "Maturity Date" means, for the Initial Term Loan, June 30,
                  2029.”
    Agent says    The amendment extends the maturity date again.
  Approve or reject? [a/r, q to stop] a
```

And the record afterwards, like this:

```text
  Maturity date, Initial Term Loan
    Value         2029-06-30
    In force      from 2026-06-01
    Approved      by Dana, 2026-12-27 11:05 PM EST
    Source        amendment-2, section 1
    Quote         “From June 1, 2026, "Maturity Date" means, for the Initial Term Loan, June 30,
                  2029.”
```

Things to try: `desk loan terms --as-of 2025-06-01` shows the terms on an earlier date, and `desk demo review --as Alice` is refused, because Alice started the job. To start over, run `docker compose down --volumes` and repeat the last two setup steps.

## How it will work (planned)

```mermaid
flowchart LR
  B(["analyst and approver, in a browser"]) --> API["job API and pages"]
  API --> Q[("job queue")]
  Q --> W["worker: one agent, filing by filing"]
  W -- "read" --> F["filings MCP server"]
  W -- "read, propose" --> L["loan book MCP server"]
  API -- "approve" --> L
  L --> T[("loan terms and audit log")]
```

- **Survives crashes.** Progress is saved to the database after each filing, so a new worker can carry on where a killed one stopped. Waiting overnight for a person is a normal part of a job.
- **Limited access.** The agent works with the rights of the person who started the job. It can read and propose. It can't get permission to approve.
- **A person decides.** The approval moves from the terminal to a web page, behind a real sign-in.

The same agent will run on a free scripted model by default, so anyone can try it without an API key. Later phases add a kill test that measures how many jobs still finish correctly when workers die at random. **There are no measured results yet.**

## Setup (WSL)

You need [Docker Desktop](https://docs.docker.com/desktop/features/wsl/) with WSL integration on, or Docker Engine inside WSL. Run these in a WSL terminal (open a new one after installing uv), with the clone in your WSL home directory rather than under `/mnt/c`.

```bash
curl -LsSf https://astral.sh/uv/0.14.0/install.sh | sh   # once, unless `uv --version` says 0.14.0
git clone https://github.com/seanreed1111/durable-loan-agent-mcp-hitl.git
cd durable-loan-agent-mcp-hitl
uv sync
cp .env.example .env                           # made-up passwords for a local database
docker compose run --build --rm migrate        # starts Postgres and creates the tables
uv run desk loan seed loans/tiny-loan.toml     # adds the invented loan, without any terms
```

## Commands and settings

| Command | What it does |
|---|---|
| `desk db migrate` | Creates or updates the tables. The Compose job above runs this |
| `desk loan seed FILE` | Adds a loan, its facilities and the terms to track from a TOML file |
| `desk loan terms [--loan ID] [--as-of DATE]` | Shows the approved terms on a date, today by default |
| `desk demo run` | Alice has the scripted agent propose changes for the invented loan |
| `desk demo review --as NAME` | Shows each proposal and records your decision |

All of them are safe to repeat. Run them from the top folder of the repo.

| Setting | Default | What it does |
|---|---|---|
| `DESK_OWNER_DB_PASSWORD` | none | For the role that creates tables and adds loans |
| `DESK_LOANBOOK_DB_PASSWORD` | none | For the only role that can write loan terms |
| `DESK_DB_HOST`, `DESK_DB_PORT`, `DESK_DB_NAME` | `127.0.0.1`, `5433`, `desk` | Where Postgres is |
| `DESK_ALLOWS_SELF_APPROVAL` | `false` | Lets the person who started a job approve its changes |
| `DESK_MODEL_SOURCE` | `scripted` | What will play the model. Only `scripted` is accepted for now, so nothing can call a paid model by accident |

Settings come from environment variables or a `.env` file in the repo root, which Git ignores.

## Testing and CI

```bash
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest                  # no Docker or network needed
uv run pytest -m integration   # starts its own Postgres 18 in Docker
```

The tests are free: none of them calls a model. The integration tests give every test a database of its own and check each rule above against it, including what each database role is refused. One of the others looks for code that reads environment variables outside the settings object, and fails the build if it finds any. GitHub Actions runs the same checks on every pull request, goes through the demo above on the Compose stack, scans the full history for secrets with gitleaks and audits its own workflow with zizmor. Fake secrets in tests must contain `FAKEFAKEFAKE`; `.gitleaks.toml` lets those through and stops realistic ones.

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
