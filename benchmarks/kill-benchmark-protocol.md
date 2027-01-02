# Protocol of the kill benchmark

Fixed on January 1, 2027, before the first counted run. The result depends on the kill rate: with the right rate, almost any pair of numbers would come out. So the rates, the budget, the seeds and what counts as finished are written down first, and all four rates are published, whatever they say.

## Question

When workers are killed at random, how many jobs still end with the right result, with checkpoints and without?

## What is real, and what isn't

- **Real:** the job queue, the workers, Claude Code with the Agent SDK, both MCP servers, Postgres, and the kill, which is a SIGKILL from outside. Claude Code dies with its worker.
- **Scripted:** the model. It makes the same calls for a filing each time. It runs in the benchmark's own process, so a kill doesn't reset it. So the benchmark says nothing about how a real model would do after a kill.
- **A stand-in:** Keycloak. It signs tokens by the same rules, as in the project's tests. The job API and its pages aren't used: the benchmark starts a job with the function behind them.
- **Invented:** the loan, which is `fictional-term-loan` from [rag-source-datasets](https://github.com/seanreed1111/rag-source-datasets): a credit agreement and 12 amendments, with 25 changes to seven terms. What is right comes from that dataset's test cases and not from the agent's script.

Every job has a database of its own, with the loan in it and nothing else. Nobody approves anything: a job is over when all of it waits for approval.

## The two arms

- **With checkpoints:** as the project works by default. Another worker takes over at the first filing that isn't done, and goes on with the same conversation.
- **Without checkpoints:** the same program with `DESK_SKIPS_CHECKPOINTS=true`. The next worker takes back every proposal that nobody has decided on, drops the conversation and the notes, and starts again at the first filing. This is a simple baseline that loses everything at once. It isn't the best that one could do without checkpoints.

Everything else is the same for both: the loan, the script, the kills, the budget and the settings.

## The kills

- A job without a kill takes **112 model requests**, in both arms. This is a property of the loan and the script, and it was counted before these rules were written.
- Every model request has the same chance of a kill: the expected kills divided by 112. The four rates are **0.5, 1, 2 and 4 expected kills** in a clean run.
- The draws are seeded with the rate and the seed. So a seed gives the same kills on every computer, and both arms get the same ones for as long as both are running. Each rate has draws of its own.
- A second draw says where the worker dies. Each place that there is for the request is as likely as the others:
  1. **At the request:** the model gets it and never answers.
  2. **In the tool call:** the model has answered, the tool call arrives, and it is never done. For `finish_filing`, which runs inside the worker, it is the moment when the worker asks the loan book about the filing. Only if the answer is a tool call.
  3. **Between a write and its answer:** the loan book has saved it, and the agent never hears so. Only for the two calls that change the loan book, `propose_changes` and `submit_change_set`.
- A kill counts once the worker has ended by SIGKILL and no Claude Code of it is left. Then a new worker starts at once. It takes the dead one's job after 4 seconds of silence. In normal use that is a minute, and it is this short only so that the benchmark doesn't spend most of its time waiting.

## The budget

Each job gets **224 model requests**, twice a clean run, in both arms. Requests that end with a kill count as well. The benchmark stops the job when it sends one more. Without a limit, every job would finish in the end, and there would be nothing to compare.

The limit on tries for one filing is set above the budget, so that it never decides how a job ends.

## What counts as finished

All four have to be true:

1. The job waits for approval, and nothing else, within the budget.
2. Its proposals are exactly the dataset's answers: every filing, term, old and new value, first day, section and quote, and nothing more.
3. No filing has two proposals, and no proposal has a term twice.
4. The audit log is intact: every row still fits its hash and the row before.

A job that ends in any other way isn't finished, whatever the reason.

## Size

100 seeds, 1 to 100, for each of the four rates in each arm: **800 jobs**. Expect an uncertainty of about 10 points either way. The number is fixed: nobody stops early or adds more because of what the numbers say.

If the benchmark itself goes wrong, the job has no result and is run again with the same seed. That is a kill that doesn't land, a Postgres that stops, two minutes in which nothing happens, or a job that is taken from a worker that nobody has killed, because a busy or sleeping computer kept it silent for those 4 seconds. How often that happened, and why, is published with the results. A job that only ends badly is never run again. That includes one whose worker failed by itself, for whatever reason: nobody decides afterwards that it was only bad luck.

The seeds from 10,001 on are for trying the benchmark out, and never count.

## What is reported

- For every rate and arm, how many of the 100 jobs finished, with a 95% Wilson interval.
- Repeated work: how many more requests than 112 the finished jobs took.
- Time to go on: from a kill to the next model request, with the 4 seconds above in it.
- How many jobs ended with wrong proposals, duplicates or a broken audit log, apart from those that ran out of budget.
- **Each job against its own kills.** The model is a script and the kills are drawn beforehand, so nothing about a job is left to chance, in either arm. From its kills and the script alone one can work out how many requests it takes, where each kill lands and whether it stays within its budget. [`prediction.py`](prediction.py) does that without running anything. Every job that went otherwise is listed with the results. It counts as it ended.
- **One check on all of them together.** Without checkpoints, the chance to finish is a formula. With n requests in a clean run and q as the chance that one request survives, a job finishes with the chance P = qⁿ (1 + n(1 − q)). That gives 90.9%, 73.2%, 39.9% and 8.5%. One test for all four rates together, at the 99% level, says whether the counts fit. If they don't, something is wrong with the benchmark, and the results say so at the top. This check only sees large errors: if a rate were 5 points too low, it would notice about one time in four. The one before it sees every single job.

So in both arms the kills decide how many jobs *can* finish. What the benchmark measures is whether the real programs do as well as that: whether a killed job really goes on where it should, never loses or doubles anything, and ends with exactly the right result, hundreds of times.

## Before these rules

While the benchmark was being written, it ran a few jobs with kill points chosen by hand, to count the requests of a clean run and to see kills land, and 16 jobs with the seeds 10,001 and 10,002 of each rate. None of them changed a rule. The rates, the budget and the formula were in the plan before any of them.

Then somebody who hadn't written the benchmark tried to break it, with more trial jobs. That added the check of each job against its own kills. To try that check, the arithmetic was also worked out once for the seeds 1 to 100, without running a job. It says that every job with checkpoints can stay within its budget, and that the counts without them can fit the formula. The rates, the budget and the seeds were fixed before that and stayed as they were.
