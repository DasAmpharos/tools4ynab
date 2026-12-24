# tools4ynab overview

## Purpose

Command-line tools that automate [YNAB](https://www.ynab.com) budgets, run through one command, `tools4ynab`. The [README](../README.md) is the user guide and holds the full behavior of each command. This document covers what a contributor needs beyond it.

This repo is only the shared code. Each person keeps their rules, settings, and credentials in a separate private config repo that installs tools4ynab from a pinned git tag. Nothing here may be specific to anyone's budget, so examples and tests use made-up names.

## Main features

- `rules`: categorizes, splits, and merges transactions from a user's `rules.yaml`, with an audit log and undo.
- `reports`: read-only monthly report on spending trends and recurring charges.
- `budget`: copies assigned amounts between months, and compares a month with a saved snapshot.

## Architecture

- `src/tools4ynab/cli.py` registers one click group per tool. Each tool is a package beside it (`rules`, `reports`, `budget`) with its commands in its own `cli.py`.
- `src/tools4ynab/core/` is shared by the tools: the YNAB client, session and secret handling, email, and click plumbing.
- `reports` and `budget` commands run through `execute` in `src/tools4ynab/core/commands.py`. `rules` has its own version in `src/tools4ynab/rules/cli.py`, because a failed `--apply` run also sends an email with what was already applied. A change to error handling usually belongs in both.
- A rules run builds a complete plan first, then applies it. A transaction goes to a transfer pair, then a split, then a categorization rule, then the optional AI fallback (only for unapproved, unflagged transactions in budget accounts that no rule matches, counting disabled rules and incomplete transfers).
- External systems: the YNAB REST API, the Anthropic Messages/Models API or Google's Gemini Interactions API (optional AI fallback, picked by model name), SMTP for email, and the `gh` CLI for `undo --from-github`.

## Behavior to preserve

- **Writes are opt-in.** Commands that change YNAB are dry runs unless given `--apply`.
- **Approved transactions are final.** Categorization rules, splits, and AI fallback never change a category that is already set on an approved transaction. AI suggestions always leave `approved` false and use flag colors (`flag_color` / `abstain_flag_color`) for idempotency.
- **Transfer merges never lose money.** The imported inflow is deleted only after YNAB confirms a new counterpart, so a failure leaves at worst a duplicate.
- **GitHub Actions logs hold no spending data.** Anyone with access to a repo can read its logs and artifacts, so new output needs a quiet version. [Logging and privacy](../README.md#logging-and-privacy) lists what may appear, including in the audit artifact. Emails are not redacted.
- **Errors never expose secrets.** The YNAB API key, budget id, SMTP password, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` must stay out of messages, including raw exception text.
- **AI failures never block deterministic rules.** AI provider errors, and YNAB errors while loading what only the AI needs, become warnings while deterministic rules still apply.
- **Email failures never fail a run.** The changes have already been made by then.

## Setup

- Python 3.14 is required. uv installs it.
- The version comes from the git tag, so there is no version number to edit. See [Releasing](../README.md#releasing).
- Commands read `.env` and YAML settings from the current folder, not from this repo.
- Tests need no credentials. They run against an in-memory fake YNAB.

## Where to look

- `src/tools4ynab/core/client.py`: every YNAB API call.
- `src/tools4ynab/core/session.py`: environment, quiet mode, and secret scrubbing.
- `src/tools4ynab/rules/planner.py`: builds and applies a rules run.
- `src/tools4ynab/rules/rules.py`: the `rules.yaml` format, `ai:` config, and matching.
- `src/tools4ynab/rules/ai.py`: Anthropic and Gemini clients (a shared base class with JSON schema output; model globs are Anthropic only), fallback planning, and `ai-backtest`.
- `src/tools4ynab/reports/render.py`: report content, as email HTML and terminal text.
- `src/tools4ynab/budget/snapshot.py`: saving and comparing a month's budget.
- `scripts/fill_env.py`: fills a `.env` from Bitwarden. Standalone, not part of the installed package; add new `.env` settings to its list.
- `tests/fake_ynab.py`: the fake API. Extend it when the client uses a new endpoint.
- `tests/test_quiet.py`: checks that Actions output stays free of spending data.
- `renovate.json5`: dependency update policy and the reasons for it.

## Decisions and known limits

- YNAB's API cannot link two existing transactions, unsplit one, or recreate a deleted one. This is why transfers are merged by converting one half, and why `undo` covers only field edits.
- YNAB's docs do not say whether setting a transfer payee creates a counterpart or links an existing one. The code and the fake API handle both. The README notes that splits and transfer merges have not been confirmed against a live write.
- YNAB keeps no history of assigned amounts, so `budget snapshot` has to save them. Month-end numbers can be fetched at any time.
