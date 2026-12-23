# Agent instructions

<!-- repo-context:start -->
## Repo context

- Before work that needs project knowledge, read `context/overview.md`. Then use `context/routes.md`, if it exists, to pick only the documents the task needs. Skip this for small, self-contained edits.
- Before changing or reviewing code covered by a document in `context/code-standards/`, read that document.
- Treat these documents as a guide and confirm details in the code. If the two disagree, tell the user. Do not change code just to match a document.
- After a change to behavior, requirements, setup, dependencies, or where major code lives, use the `repo-context` skill to update the affected document. Most code changes need no update.
- When reviewing a change, mention any context document it leaves out of date.
<!-- repo-context:end -->

## Commands

```bash
uv sync  # install Python and dependencies
uv run --locked pytest  # all tests
uv run --locked ruff check  # lint
uv run --locked ruff format --check  # check formatting (drop --check to fix)
uv run tools4ynab -h  # run the CLI
```

CI runs the tests, lint, and formatting check on every pull request.
