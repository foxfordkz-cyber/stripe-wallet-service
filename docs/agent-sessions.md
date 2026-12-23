# Agent session logs (`agent_sessions/`)

The first version of the project was made by two AI agents one after another on 18 December 2026 (times are UTC+5). The logs are exported as JSONL, one event per line. They keep the order of events, the reasoning, the tool calls with their output, the failed attempts and the corrections. Later work, from pull request #1 on, is not in these logs.

| File | Agent | Stage | Commits |
| --- | --- | --- | --- |
| [`01_codex_architecture_design.jsonl`](../agent_sessions/01_codex_architecture_design.jsonl) | OpenAI Codex (Codex Desktop), main thread, 14:49 to 15:02 | Design: the first version of `docs/architecture.md` with the data model, ledger, locks, top-up life cycle and test plan | `dbb4b20` |
| [`01_codex_architecture_design.subagent_herschel.jsonl`](../agent_sessions/01_codex_architecture_design.subagent_herschel.jsonl) | Codex subagent "Herschel", started by the main thread | Task `reader_orders`: check that `architecture.md` alone is enough to predict the API answers and ledger entries in the order scenarios ($100 and two orders of $80, `pay` against `cancel`, a repeated key after a refund) | none |
| [`01_codex_architecture_design.subagent_newton.jsonl`](../agent_sessions/01_codex_architecture_design.subagent_newton.jsonl) | Codex subagent "Newton", started by the main thread | Task `reader_stripe`: the same check for top-ups (declined card, lost answer from Stripe, repeated webhooks). It noted two unclear places in sections 4 and 5 | none |
| [`02_claude_code_implementation.jsonl`](../agent_sessions/02_claude_code_implementation.jsonl) | Claude Code (Claude Opus 5.5, desktop app), 15:02 to 16:28 | Smaller scope in `architecture.md`. Stage 1: infrastructure, models, migration. Stage 2: services, API, CLI, Stripe mock. Stage 3: tests and README. Then a security audit and the export of these logs | `1e572b0`, `d0a9e4d`, `cc7ac1f`, `bb334b0`, `ce32a18`, `c5b6616` and `9a8dbb4`, which added the logs |

The work went in stages. After each stage the agent showed the result of a check (the migration on a clean PostgreSQL, the scenario in Compose, the `pytest` runs), and it committed and pushed only after a person confirmed.

## How to read them

- Codex: a `session_meta` line, then `response_item` lines (`message` for the dialogue, `reasoning` for the reasoning, which Codex itself encrypted, `custom_tool_call` or `function_call` and their `*_output` for commands and output) and service lines `event_msg`.
- Claude Code: `user` and `assistant` lines (`message.content` holds text, `tool_use` with the tool input and `tool_result` with the output), `attachment` lines (context that the app adds to a request) and service lines of the app. The context was compressed once: the `user` line that starts with "This session is being continued" is the summary of the part before it. The events before it are kept in full.
- The Claude Code log was taken during the session, before the commit that added `agent_sessions/`. That commit and the merge into `main` are not in it.

## What is masked

Only values were replaced, no lines were removed.

- `<user>`, `<git-user>`, `<email>`, `<email-user>`: the OS user name in paths and `ls` output, the git author name, the e-mail address.
- `<timezone>`: the time zone from the environment description.
- `<redacted>`: a personal setting from the memory of the app that has nothing to do with the project.
- `pi_..._secret_<redacted>`: client secrets of PaymentIntents of the mock.

The logs contain no real Stripe keys, GitHub tokens or Anthropic keys. This command gives 0 for every file:

```bash
grep -cE 'sk_live_[A-Za-z0-9]|sk_test_[A-Za-z0-9]{16}|gh[pousr]_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9]|sk-ant-[A-Za-z0-9]' agent_sessions/*.jsonl
```

The values `sk_test_mock`, `whsec_dev_only` and `dev-only-*` in the logs are the public placeholders from `docker-compose.yml`.
