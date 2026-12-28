# durable-loan-agent-mcp-hitl

A long-running AI agent that will read loan amendments and propose updates to a loan database, for lending teams that need a named person to approve every change.

> **Status:** in progress, phase 0 of 16. **The agent doesn't exist yet.** What works today is the project's foundation: a command that installs and prints its version, checks on every pull request, and an ordered list of the work ahead. Everything marked **planned** below is a design, not a result.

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
| pytest, Ruff, ty | 9.2.0, 0.17.8, 1.5.0 | Tests, lint and format, type checks |
| GitHub Actions, gitleaks, zizmor | 8.30.1, 1.33.1 (the last two) | Run every check, block committed secrets, audit the workflow itself |
| beads (`bd`) | 1.4.2 | Tracks the 17 phases inside the repo |

**Planned**

| Technology | Version | What it is for |
|---|---|---|
| Claude Agent SDK | 0.2.205 | Runs the agent loop |
| Model Context Protocol (`mcp`) | 2.4.1 | Two servers that give the agent its tools: one for filings, one for the loan book |
| Keycloak | 26.8.4 | Sign-in, and separate permissions to read, propose and approve |
| PostgreSQL | 18.7 | Holds the loan terms, job progress, approvals and audit log |
| FastAPI, procrastinate | 0.169.1, 3.12.0 | The job API and its queue |
| Docker Compose | | Runs everything on one machine |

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
- **A person decides.** Approving a change is what writes it. The approver sees the old value, the new value and the sentence from the filing, and their name is stored with the result.

The same agent will run on a free scripted model by default, so anyone can try it without an API key. Later phases add a kill test that measures how many jobs still finish correctly when workers die at random. **There are no measured results yet.**

## Setup (WSL)

Run these in a WSL terminal (open a new one after installing uv), with the clone in your WSL home directory rather than under `/mnt/c`.

```bash
curl -LsSf https://astral.sh/uv/0.14.0/install.sh | sh   # once, unless `uv --version` says 0.14.0
git clone https://github.com/seanreed1111/durable-loan-agent-mcp-hitl.git
cd durable-loan-agent-mcp-hitl
uv sync
```

## Usage

```bash
uv run desk --version
```

That is all it does so far.

| Setting | Default | What it does |
|---|---|---|
| `DESK_MODEL_SOURCE` | `scripted` | What will play the model. Only `scripted` is accepted for now, so nothing can call a paid model by accident |

Settings come from environment variables or a `.env` file in the repo root, which Git ignores.

## Testing and CI

```bash
uv run ruff check && uv run ruff format --check
uv run ty check
uv run pytest
```

The tests are free and run offline. One of them looks for code that reads environment variables outside the settings object, and fails the build if it finds any. GitHub Actions runs the same checks on every pull request, scans the full history for secrets with gitleaks and audits its own workflow with zizmor. Fake secrets in tests must contain `FAKEFAKEFAKE`; `.gitleaks.toml` lets those through and stops realistic ones.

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
