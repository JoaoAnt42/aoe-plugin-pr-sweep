# Contributing

Issues and pull requests are welcome. For anything bigger than a fix, open an issue first so we can agree on the shape.

## Before you open a PR

Run the checks CI runs:

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest
```

`uv run pre-commit install` adds the hooks that check whitespace and the commit message format.

## Tests

- The tests use fake `gh`, `az`, `glab`, `git` and `aoe` commands from `tests/harness.py`. They need no network, no login and no aoe install. Keep it that way.
- Add a test for a new behaviour or a fixed bug. Extend an existing one when it covers the same setup.

## Pull requests

- Link the issue the PR fixes, with `Closes #N`.
- The PR title follows [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `docs:` ...) and starts lowercase. CI checks it.
- PRs are squash merged, so the title is the commit that lands, and the changelog is built from it. Mark a change that breaks existing setups with `!`, as in `feat!:`.
- Update the README or [the guide](docs/guide.md) when the change makes them wrong.
- A change to what the inbox, the home pane or a session shows includes a screenshot.
