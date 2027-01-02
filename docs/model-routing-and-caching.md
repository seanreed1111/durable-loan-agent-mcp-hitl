# Model routing and prompt caching

How the desk decides which AI model does which step of a job, and what it does so that the API can reuse prompts. It describes the code as it is after phase 13. **Both models are still played by a script, so nothing here says how well a model reads or what any of this saves.**

- [In short](#in-short)
- [Which model does what](#which-model-does-what)
- [The first look](#the-first-look)
- [What the program flags by itself](#what-the-program-flags-by-itself)
- [When it goes wrong](#when-it-goes-wrong)
- [What people see of it](#what-people-see-of-it)
- [Settings](#settings)
- [Check it yourself (WSL)](#check-it-yourself-wsl)
- [Prompt caching](#prompt-caching)
- [What nobody knows yet](#what-nobody-knows-yet)

## In short

By default one model, Claude Opus 5.5, does everything. With `DESK_USES_MODEL_ROUTING=true`, a cheaper one, Claude Haiku 5.5, goes through each long filing first and lists passages that may change a tracked term. The program adds every section that its own fixed rules point to. The main model then reads those sections and decides everything itself, as before.

The danger of this is a change that the cheaper model misses, because then nobody would hear of it. Most of the design is about that.

## Which model does what

```mermaid
flowchart TD
  N["a filing is next"] --> R{"has part of it to be done again?"}
  R -- yes --> H["main model, with more effort"]
  R -- no --> L{"8,000 tokens or more?"}
  L -- no --> M["main model reads all of it"]
  L -- yes --> A{"do the program's rules point to every section?"}
  A -- yes --> M
  A -- no --> S["cheaper model lists passages"]
  S --> Q{"is every quote in the filing?"}
  Q -- "no, after a second try" --> M
  Q -- yes --> U["the program adds the sections that it flags, and those that the cheaper model didn't read"]
  U --> T["main model reads these sections, and any other that it wants"]
  M & T & H --> P["main model proposes, a person decides"]
```

The program picks the route, by the fixed rules in [`agent/router.py`](../src/loan_desk/agent/router.py). No model has a say in it, and nothing in a filing does but its length and which sections are flagged. `ModelRouter` is a Protocol with one method, `route(step, facts)`, which gives a model, an effort and a reason. `OneModelRouter` is the default, and `ScreeningRouter` takes over when routing is on.

| Step | Model | Effort | Why |
|---|---|---|---|
| First look at a long filing | `DESK_SCREEN_MODEL` | `DESK_SCREEN_EFFORT` | Much text and little judgement, and the program checks the result |
| Deciding what a filing changes | Opus 5.5 | medium | A wrong value ends up in front of an approver |
| Doing part of a filing again | Opus 5.5 | `DESK_REDO_EFFORT` | A person has said that it was wrong, or something before it has changed |

Each route is saved in `desk.model_routes` before the model is asked, with its reason, and each reply in `desk.model_usage` points to its route. So what `desk usage show` says is what was really asked for, and the model that answered is recorded beside it.

## The first look

The cheaper model runs in a Claude Code of its own ([`agent/screening.py`](../src/loan_desk/agent/screening.py)).

- **It can read filings and hand in a list, and that is all.** It gets the five reading tools and `report_passages`. It has neither the address of the loan book nor a token for it, and no notes.
- **It can't talk to the main model.** An entry in its list is a section, a tracked term and a quote. The program looks up the quote in the filing. There is no field for words of its own, so a filing that has talked it into something can't use it to pass that on.
- **A section counts as read only if the model had all of it when it wrote its report.** The program follows what the model is sent, page by page. Sections that it never opened, opened only in part, or asked for in the same breath as it reported are passed on. So are those that it read in another loan by the same name.
- **It never gets a summary of its own conversation.** That could leave out what it had found. A filing is split beforehand, so that the text takes up at most half of `DESK_SCREEN_STOP_TOKENS` in each session. One that reaches the limit anyway has failed.
- **Each part is saved when it is done,** in `desk.screenings`. A worker that is killed costs the part that it was at, and no try at the filing. If the filing is read differently by then, or there is a new term to look for, the saved part isn't used.

## What the program flags by itself

These sections are always passed on, whatever the cheaper model says ([`filings/signals.py`](../src/loan_desk/filings/signals.py)):

| Flag | When |
|---|---|
| `redline` | Words in the section are marked as deleted or inserted |
| `differs` | The filing is a full copy of the agreement, and the full copy before it doesn't have this section with the same words |
| `amended_since` | A filing between the two copies may be about the section. It gives its number, in digits or words, alone, in a list or in a range. Or it has all the telling words of its heading in one paragraph. Or it has an amount, a rate, a ratio, a date or a term in quotes that is in the section too. The new copy may leave that amendment out again, and then it says the same as the old one |
| `term_words` | The section has the words of a tracked term, in any form that begins alike: "matures" counts for "maturity" |

A filing is a full copy if it has at least half of the numbered sections of the first filing. Sections of the old copy that the new one doesn't have are listed for the main model too, because a term can be deleted with one.

**What they can't catch.** In these two cases all depends on the cheaper model. If it misses the change too, nobody is told to read that section:

- **A long filing that isn't a full copy changes something in words that don't name the term.** A test shows exactly this happening.
- **A full copy leaves an amendment out again, and the program couldn't tell what that amendment was about.** An example is "The covenant on ready money is waived" for a section with the heading "Cash on Hand". The copy then says the same as the one before it, so nothing differs. If the section doesn't name a tracked term either, it gets no flag. A test shows that too.

They are why routing is off by default, and why the sections that were left out are shown to people.

## When it goes wrong

| What happens | What the desk does |
|---|---|
| A quote isn't in the filing, or the list makes no sense | The cheaper model gets one more try. After that the main model reads the whole filing |
| The cheaper model stops without a list, fails, takes 20 minutes or reaches its limit | The main model reads the whole filing. It costs the filing no try |
| A spending limit, a used-up credit or an ended sign-in | The job waits, as it does in any other step. Then that part is looked at again |
| The worker is killed | The next one repeats the part that was cut off. After three of those the main model reads the whole filing |

## What people see of it

- **On the page of a proposal, and with the job:** which model took the first look, and the name of every section that was left out or is gone. A filing that changes nothing has no proposal to decide on, so the job shows it.
- **In the terminal:** `uv run desk usage show --job ID` lists every step with its model, effort, reason and use, what was passed on and why, and what was left out. It ends with how many of the changes the program's flags point to by themselves.

Whoever wrote an invented loan of this project wrote the flags too. So for those loans that last figure only shows that the flags work. It says nothing about real filings, and the command says so beside it.

## Settings

Put them in `.env`. They are for the worker.

| Setting | Default | What it does |
|---|---|---|
| `DESK_USES_MODEL_ROUTING` | `false` | Turns all of this on |
| `DESK_SCREEN_MODEL` | `claude-haiku-5-5` | The model for the first look |
| `DESK_SCREEN_EFFORT` | `low` | How much it thinks |
| `DESK_REDO_EFFORT` | `high` | How much the main model thinks about what has to be done again. Without routing it stays at medium |
| `DESK_SCREEN_MIN_TOKENS` | `8000` | From what length on a filing gets a first look. The length is an estimate: four characters for a token |
| `DESK_SCREEN_STOP_TOKENS` | `90000` | How much one session of a first look may take in, from 40,000 to 150,000. Haiku 5.5 costs five times as much for a prompt of more than 100,000 |

## Check it yourself (WSL)

This runs the same job twice, with routing off and on, and compares the proposals. It is free, needs Docker, takes about a minute, and starts a Postgres of its own:

```bash
uv run python -m benchmarks.kill_benchmark fetch-loan   # once, and again after an update that moves the data
uv run python -m benchmarks.routing_check
```

The loan is the invented one of the kill benchmark, with two long full copies of its agreement added ([`benchmarks/long_copies.py`](../benchmarks/long_copies.py)). They are written by a program into a folder that is deleted afterwards, and the loan has a name of its own. So the benchmark's filings, and its count of 112 requests, stay as they are.

- **The first copy changes nothing,** and most of its sections are new. The rules point to every one of them, so it gets no first look.
- **The second copy changes four terms.** 32 of its 40 sections are the same as in the first copy and name no tracked term, and those are left out. One of the changes is in words that don't name the term, in a new section. The comparison flags it.

The script can't cheat: when it is told what to read, it proposes a change only if the quote is in text that it was really sent. So a change that nobody passes on is missing in the end.

## Prompt caching

Every request to a model repeats the whole conversation so far. The API charges much less for a beginning that it has seen in the last few minutes: on Opus 5.5, $0.20 and not $4 for a million tokens. One changed character near the beginning loses that for everything after it.

- **The beginning never changes.** The instructions and the list of tools are fixed text in a fixed order, for both models. What varies, such as the state of the job or the sections to read, comes in a message after them.
- **One model for each conversation.** A cache belongs to one model. The first look has a conversation of its own, and the main model's goes on from filing to filing. No other model steps in by itself. If one answers anyway, the worker's log and `desk usage show` say so.
- **Always the cache that lasts five minutes.** Requests are seconds apart.
- **An old conversation isn't carried on.** After five minutes its cache is gone, so a job starts a new one from its saved state. A first look doesn't count as part of it: if one takes longer than that, the next filing starts a new conversation.
- **Every reply is recorded** with what was read from the cache and written to it, and its price. Tests compare the prices of all three models that the desk knows, in both of Haiku's tiers, with what the Agent SDK charges.

## What nobody knows yet

- **How well a real model takes a first look.** That needs real runs, which cost money and wait for a later phase.
- **Whether routing saves anything.** The flags could cover most of a real filing. Then the main model reads nearly everything anyway, and the first look comes on top. This can be checked without a model on the five long copies of the real agreement, once those filings are in [rag-source-datasets](https://github.com/seanreed1111/rag-source-datasets). They aren't there yet.
- **Whether the flags fit real filings.** They have only seen invented ones.
