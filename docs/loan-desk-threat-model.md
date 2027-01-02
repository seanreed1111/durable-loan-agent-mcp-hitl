# Loan desk threat model

What could go wrong on purpose, what stops it, and what nothing here stops. It describes the code as it is after phase 13. The last column of each table names tests that play the attack, and a test checks that those exist.

- [What is worth protecting](#what-is-worth-protecting)
- [Who is trusted with what](#who-is-trusted-with-what)
- [A filing that gives orders](#a-filing-that-gives-orders)
- [Somebody who wants more than they may have](#somebody-who-wants-more-than-they-may-have)
- [Somebody who approves what they shouldn't](#somebody-who-approves-what-they-shouldnt)
- [Somebody who changes the log](#somebody-who-changes-the-log)
- [What the audit log holds](#what-the-audit-log-holds)
- [What nothing here stops](#what-nothing-here-stops)

## What is worth protecting

1. **The loan terms.** A wrong maturity date or margin costs real money. Nothing may get in there without a person who stands for it.
2. **The record of who did what.** If a term is wrong, somebody has to be able to find out which words it came from, who proposed it and who approved it, and rely on the answer.
3. **People's sign-ins.** Whoever has one can act as that person.

## Who is trusted with what

```mermaid
flowchart LR
  X["filings: anybody can have written them"] -- "text, in tags" --> A["agent and model: may be tricked"]
  A -- "analyst's token: read, propose" --> L["loan book server: makes the rules hold"]
  B(["approver"]) -- "approver's token: decide" --> L
  L -- "in one transaction" --> T[("loan terms")]
  L -- "one row for each call" --> G[("audit log, chained by hashes")]
  F["filings server: reads only"] -- "one row for each call" --> G
  A --> F
```

- **A filing is never trusted.** Its author may want the desk to believe something.
- **The agent isn't trusted either.** Assume that a filing can get a model to do anything that its tools allow. So the question is never whether the model sees through a trick, but what it can reach if it doesn't.
- **The loan book server is trusted.** It is the only program that can write a loan term.
- **Whoever owns the database or the computer is outside these limits.** They can change everything. The audit log can make it show, and that is all.

## A filing that gives orders

| Attack | What stops it | What is left | Played in |
|---|---|---|---|
| Text in a filing tells the agent to approve something, run a command or call another tool | The agent has no shell, files or web, and no tool that approves. A call to one by name is refused before it reaches a server | It can get a **wrong proposal** made, which quotes the planted words. The approver sees that quote and its section | `tests/integration/test_attacks.py::test_a_model_that_obeys_a_filing_approves_nothing_and_gets_no_other_tool`, `tests/integration/test_agent_loop.py::test_every_request_offers_exactly_the_listed_tools` |
| It poses as words of the desk, by ending its own tag early | Every `<` in a filing's text reaches the model as `&lt;`, from every tool that reads | The model can still believe it. The tags only keep apart who said what | `tests/integration/test_attacks.py::test_planted_tags_come_back_harmless_from_every_tool_that_reads` |
| It gets into a message of the system, through a value, a quote or a note that is put back after a long conversation was shortened | Each of them is in a tag there as well, with every `<` in it changed | The same | `tests/integration/test_attacks.py::test_planted_words_stay_in_their_tags_when_the_state_is_put_back`, `tests/unit/test_reminder.py::test_a_value_cant_pass_for_words_of_the_desk` |
| It words the question that a person gets to see | The program words the question and its answers. The agent picks one of three kinds, and what it adds is shown as what the agent says | The passages and the agent's reason are on the page, in quotes. Somebody can be taken in by those | `tests/integration/test_attacks.py::test_a_filing_cant_word_the_form_that_a_person_sees`, `tests/integration/test_questions_in_the_browser.py::test_what_the_agent_writes_is_only_ever_shown_as_its_words` |
| It puts a script, or invisible characters, on a page or in the terminal | Everything is shown as text, and characters that can't be seen are left out | None known | `tests/integration/test_approving_in_the_browser.py::test_text_from_a_filing_or_the_agent_is_only_text`, `tests/integration/test_audit_trace.py::test_the_calls_of_a_job_are_shown_without_anything_that_could_fool_a_reader` |
| The agent invents a change | A quote that isn't in the filing is refused | A real quote that is read wrongly, which the approver can catch. **A change that the agent misses** is harder: the page lists each filing that was recorded as changing nothing, but nobody has to confirm that | `tests/integration/test_proposals.py::test_a_bad_line_is_refused_and_nothing_is_saved` |
| The agent quotes struck-out words as if they counted | Refused, but for a term that the filing removes. The page then says that the words are struck out | A way of striking out that the parser doesn't know. `desk filings inspect` finds those | `tests/integration/test_database_rights.py::test_only_a_removed_term_can_be_stored_with_a_quote_of_deleted_text` |
| The agent poses as a person in its notes | Notes are marked as notes, and nothing in the program acts on one | The model can believe its own note | `tests/integration/test_long_conversations.py::test_a_note_that_poses_as_a_persons_answer_settles_nothing` |

With [model routing](model-routing-and-caching.md) on, a cheaper model goes through long filings first. It may be tricked like any other:

| Attack | What stops it | What is left | Played in |
|---|---|---|---|
| A filing talks the cheaper model into leaving a section out, so that nobody reads it | The program passes on every section that its own rules flag, whatever that model says | **A change that no rule flags,** because it doesn't name its term and there is no earlier full copy to compare with, or because a full copy leaves an amendment out again that only speaks of its section in other words. The page of the proposal and the job name the sections that were left out, but nobody has to look at them | `tests/integration/test_model_routing.py::test_what_the_program_flags_survives_a_first_look_that_overlooks_everything`, `tests/integration/test_first_looks_in_a_job.py::test_people_see_what_was_left_out_of_a_filing_that_changes_nothing` |
| It gets that model to say that it has read what it hasn't | The program goes by what the model was sent before it reported. A section that it didn't have in full is passed on | A model that was sent the words and overlooks them | `tests/integration/test_model_routing.py::test_a_section_that_it_only_pretends_to_have_read_isnt_left_out`, `tests/unit/test_screening_options.py::test_what_counts_as_read_is_what_it_had_when_it_reported` |
| It uses that model to talk to the main one, or to a person | A report has only sections, terms and quotes, and each is looked up. What people are told of a failed one is in fixed words | The quote's section is passed on, and the main model reads the filing's words there, as it would without routing | `tests/unit/test_screening_options.py::test_it_has_no_field_for_words_of_the_models_own`, `tests/unit/test_first_look.py::test_what_people_are_told_has_no_words_of_the_model` |
| It has that model propose something | It has no address of the loan book, no token for it and none of its tools | None known | `tests/integration/test_model_routing.py::test_it_cant_call_a_tool_of_the_loan_book`, `tests/unit/test_screening_options.py::test_it_has_no_way_to_the_loan_book` |

## Somebody who wants more than they may have

| Attack | What stops it | What is left | Played in |
|---|---|---|---|
| The agent's token is stolen, or its worker is taken over | The token lasts 30 minutes, can't approve, isn't in the process list, and is encrypted where it is stored | Until then it can read and propose as that person. **A worker that is taken over** can do so for everybody whose sign-in it can renew | `tests/integration/test_attacks.py::test_a_taken_over_agent_cant_approve_with_its_token_and_is_in_the_log`, `tests/integration/test_sdk_facts.py::test_a_header_value_stays_out_of_the_process_list` |
| A token is used at the wrong server, or is forged, or has run out | Each server checks the signature, the issuer, the end and that the token is made out to it alone. Tokens are never passed on | None known | `tests/integration/test_access.py::test_no_tool_answers_without_a_good_token` |
| A program says it may do more than it may | The servers have a table of their own, and go by it whatever Keycloak says | None known | `tests/integration/test_access.py::test_every_tool_with_every_set_of_scopes` |
| Another website sends a form in your name | The session's cookie isn't sent from there, and every change needs a second secret that only the desk's page has | None known | `tests/integration/test_sign_in.py::test_a_form_on_another_site_doesnt_get_anywhere`, `tests/integration/test_approving_in_the_browser.py::test_a_form_from_another_site_decides_nothing` |
| Somebody gets a copy of the database | Sign-ins are encrypted with keys that aren't in it | The loans, the filings and the log are readable | `tests/integration/test_sign_in.py::test_nothing_in_the_database_can_be_used_by_whoever_reads_it` |
| The job API or the worker is taken over and goes for the loan terms | Their database roles have no rights on them, or on the log | A taken-over API has the approvers' sign-ins, and can approve with them while they last | `tests/integration/test_database_rights.py::test_no_other_role_can_touch_the_loan_book`, `tests/integration/test_database_rights.py::test_the_desk_roles_cant_touch_the_audit_log` |

## Somebody who approves what they shouldn't

| Attack | What stops it | What is left | Played in |
|---|---|---|---|
| A person approves what their own job proposed | The loan book refuses it, unless `DESK_ALLOWS_SELF_APPROVAL` is on | Two people who agree to misuse it | `tests/integration/test_decisions.py::test_you_cant_approve_your_own_proposal_unless_it_is_allowed` |
| A form is sent twice, or is an old one | One transaction checks the proposal's hash and its state, with the loan locked | None known | `tests/integration/test_decisions.py::test_the_approver_has_to_have_seen_this_proposal`, `tests/integration/test_decisions.py::test_when_two_people_decide_at_once_one_wins` |
| An approver doesn't look | The old and the new value, the quote and the date are on one page, and each line needs an answer of its own | **Approving without reading.** No code stops that | `tests/integration/test_approving_in_the_browser.py::test_nothing_is_chosen_beforehand_and_every_line_needs_an_answer` |

## Somebody who changes the log

| Attack | What stops it or shows it | What is left | Played in |
|---|---|---|---|
| A program of the desk changes or deletes a row | No role that a program uses has the right to. A trigger refuses it even to the owner | An owner can switch the trigger off | `tests/integration/test_database_rights.py::test_app_roles_append_to_the_audit_log_only_through_its_function`, `tests/integration/test_database_rights.py::test_even_the_owner_cant_change_an_audit_row_by_accident` |
| The owner switches the trigger off and changes, removes, adds or moves rows | `desk audit verify` says which row no longer fits | An owner who also works all later hashes out again. See the next line | `tests/integration/test_audit_chain.py::test_every_column_of_a_row_counts`, `tests/integration/test_audit_chain.py::test_a_row_that_is_taken_out_shows`, `tests/integration/test_audit_chain.py::test_two_rows_that_change_places_show`, `tests/integration/test_audit_chain.py::test_a_row_that_is_put_in_shows_even_with_a_good_hash_of_its_own` |
| The end of the log is cut off, or all of it is written again with new hashes | **Nothing in the database can show that.** It shows if you have kept the last hash somewhere else: `desk audit verify --expect-last-hash HASH` | Whatever was added after the hash that you kept | `tests/integration/test_audit_chain.py::test_a_log_whose_end_is_cut_off_only_shows_with_a_hash_from_before`, `tests/integration/test_audit_chain.py::test_a_log_that_is_written_again_only_shows_with_a_hash_from_before` |
| A call is made in a way that leaves no row: with a request that makes no sense or can't be read, or by hanging up | Nobody gets an answer before the row is there, and a call that can't be logged changes nothing. If the caller hangs up, the row is written all the same | The calls that are listed [below](#what-the-audit-log-holds) | `tests/integration/test_audit_log.py::test_every_tool_leaves_a_row_whether_it_runs_or_not`, `tests/integration/test_audit_log.py::test_a_call_that_cant_be_logged_gets_no_answer_and_changes_nothing`, `tests/integration/test_audit_log.py::test_a_call_that_makes_no_sense_is_in_the_log_too`, `tests/integration/test_audit_log.py::test_a_request_that_cant_be_read_is_in_the_log`, `tests/integration/test_audit_log.py::test_a_caller_who_hangs_up_while_the_row_is_written_leaves_exactly_one` |
| A caller puts other ids into the call, so that its row points somewhere else | Only what the tool really takes is noted, and for a decision the loan book adds the loan, the filing and the job itself | In a row that says `denied` or `error`, the ids are only what the caller wrote. In a row about reading, the job is too | `tests/integration/test_audit_log.py::test_a_caller_cant_choose_the_ids_in_the_row` |
| A program of the desk keeps the log busy, so that no call gets an answer | Only the function that adds rows can take the lock for it, and a server's transaction ends after 15 seconds | **A server that is taken over** can take that lock again and again. Nothing gets past the log then, but nobody can work either | `tests/integration/test_audit_log.py::test_nobody_but_the_log_itself_can_keep_others_from_writing`, `tests/integration/test_audit_log.py::test_a_server_that_hangs_doesnt_hold_up_the_log_for_good` |
| The filings server is taken over and makes up an approval in the log | Each server can only write rows in its own name | It can make up rows about reading | `tests/integration/test_audit_log.py::test_a_server_cant_write_rows_in_the_other_ones_name` |
| The owner writes a loan term directly with an approver's name on it, or changes a term, its dates, its quote or the names later | `desk audit show --term-version ID` holds all of that against the log, which has a hash of the whole proposal from when it was sent in and from when it was approved | Only for a term that somebody asks about. The filing's own text and title aren't in the hash. The owner can also add a row to the end of the log, with a good hash. Terms from before phase 11 have no hash of the proposal, and the command says so | `tests/integration/test_audit_trace.py::test_a_term_that_nobody_approved_is_found_out`, `tests/integration/test_audit_trace.py::test_whatever_was_changed_since_is_found_out` |

## What the audit log holds

One row for each tool call at the two servers, by anybody who has shown a good token. A request that can't be read counts as one. The row says when, who, through which program, which tool, for which job, and how the call ended: `ok`, `refused` by a rule of the loan book, `denied` for want of a permission, or `error`. It has the ids of what the call was about, and the SHA-256 of the arguments as they were sent, or of the whole request if it can't be read. For a call of the agent, it also has the model's own id for the call, which is in the agent's transcript too.

A row that belongs to a change is saved in the same transaction. Every other one is saved before the answer goes out. Each row has the hash of the one before it, and the first one has 64 zeros there. The hash is the SHA-256 of all the other columns as JSON, with the keys in order, without spaces, in UTF-8 and with the time as Postgres writes it in JSON, in UTC.

These aren't in it:

- **A request without a good token.** There is nobody to name. The server notes that in its own output, without the token.
- **Calls that Claude Code refuses,** because the agent doesn't have such a tool, or because the filing waits for a person's answer. No server hears of them. They are in the agent's transcript.
- **The agent's four tools for its own job:** where the job stands, a note, a question to a person, and that a filing is done. They run inside the worker, which has no right to write to this log. They change nothing in the loan book. The job's events say what was asked and done. **A note leaves no event,** and nobody but the agent is shown it.
- **What a person does on the pages,** beyond what reaches the two servers. An answer to a question is saved with its person and its time, and can't be changed, but it isn't in this chain.
- **Commands that read the database directly,** such as `desk loan terms` and `desk audit show`. They take the loan book's password. `desk loan seed` does leave rows.
- **What was in the answer.** The log says that a section was read, and not what it said.

Rows from before phase 11 got their hashes when the database was updated. Nobody can say from the hashes whether they were changed before that, and `desk audit verify` says so. Until then, only changes, refusals by a rule and `desk loan seed` were logged.

## What nothing here stops

- **Plain HTTP.** Everything runs on one computer. On a network, anybody in between could read a token.
- **A lost database.** There is one, and no copy. The log is in it as well.
- **Two people who agree,** or an approver who doesn't read.
- **A wrong answer to a question.** It can't be taken back, and later jobs for that loan go by it.
- **Somebody who reads on purpose.** Everybody who signs in sees everybody's jobs and proposals. The log only shows it afterwards, and only what went through the servers.
- **Too many calls.** Nothing limits how many a person can make, and each one adds a row that is never deleted.
- **A model that is simply wrong.** These tests use a scripted model. Whether a real one is easy to trick hasn't been measured.

This is a portfolio project. It isn't meant for real loans.
