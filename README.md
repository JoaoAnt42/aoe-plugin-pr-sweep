# PR Sweep

An [Agent of Empires](https://github.com/agent-of-empires/agent-of-empires) plugin that sweeps your open PRs on a schedule and hands the ones that need you to aoe sessions.

Every run it does this for each repository you list:

- Finds your open PRs on GitHub and Azure DevOps, and your open merge requests on GitLab (experimental).
- Checks each one for unresolved review threads, changes requested, new comments, merge conflicts and red CI.
- Launches an aoe session for a PR that needs you, or sends a message to its live session.
- Batches other people's PRs that are due for your review into one review session per repository.
- Keeps an inbox session, titled `pr-sweep`, with the run's notes and a ready-to-merge list.

## See it

https://github.com/user-attachments/assets/ceb8526b-efc3-4df6-86fc-04c16b547a54

The video is an illustration of a run, with made-up repositories, not a recording of a real one. The [slides](docs/media/pr-sweep-slides.pdf) go through it in more detail.

## Requirements

- aoe 1.28 or newer (plugin API 38).
- Python 3.11. The install step builds a virtualenv with `python3 -m venv`.
- `gh` logged in for GitHub repositories, `az` logged in (with the `azure-devops` extension) for Azure DevOps ones, `glab` logged in for GitLab ones (experimental), once per host: `glab auth login --hostname <host>`.
- `git`, and a local checkout of every repository you list.

## Install

```bash
aoe plugin install gh:JoaoAnt42/aoe-plugin-pr-sweep
```

Installing from a local clone is in the [guide](docs/guide.md#install).

## Quick start

1. Add a repository to aoe's `config.toml` (`~/.config/agent-of-empires/config.toml` on Linux), after the `[plugins."io.github.joaoant42.pr-sweep"]` table the install wrote. Give it a new `_id` from `uuidgen`, and copy the file first: a broken `config.toml` stops aoe from loading its config.

   ```toml
   [[plugins."io.github.joaoant42.pr-sweep".settings.repos]]
   _id = "6f1c2a9e-3b7d-4c55-9a0e-1d2f3a4b5c6d"
   repo = "acme/widgets"
   path = "~/src/widgets"
   profile = "default"
   ```

   You can also add it in the host Settings in the TUI or the web dashboard.

2. Run it once:

   ```bash
   aoe plugin call io.github.joaoant42.pr-sweep run_now
   ```

3. It starts in dry run, so it only lists what it would do. Read the `would` lines in the PR Sweep home pane on the web overview.
4. When they look right, turn `dry_run` off in the host Settings, or set `dry_run = false` in `config.toml`. The next run, 20 minutes later by default, opens sessions for real.

## Learn more

The [guide](docs/guide.md) has the rest:

- [Settings](docs/guide.md#settings), including [repository items](docs/guide.md#repository-items), [GitLab](docs/guide.md#gitlab-experimental) and the [gate](docs/guide.md#gate)
- [Follow-ups](docs/guide.md#follow-ups), the second job, for checks you owe after a deploy
- [How a run decides](docs/guide.md#how-a-run-decides) and [what the inbox says](docs/guide.md#what-the-inbox-says)
- [How sessions are launched](docs/guide.md#how-sessions-are-launched), [state](docs/guide.md#state), [capabilities](docs/guide.md#capabilities) and [development](docs/guide.md#development)

## Credits

- [PR Watch](https://github.com/cwrau/aoe-plugin-pr-watch-mcp), by cwrau. It watches the PRs your sessions already work on and messages them when a review, comment, red CI, conflict or merge lands. Two ideas here came from it: keeping PR text out of the prompts, and the gate command. If you want messages in sessions you already have, not new sessions per PR, use it instead.
- The Agent of Empires author showed a demo of a workbench idea, which also shaped this plugin.

## License

MIT. See `LICENSE`.
