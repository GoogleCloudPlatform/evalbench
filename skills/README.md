# Skills

Agent Skills for working on EvalBench — reviewed and versioned like the rest of
the repo rather than tucked away in tool-specific config.

| Skill | What it does |
| --- | --- |
| [`evalbench-review/`](evalbench-review/) | Reviews a change for whether it works (tests, style, packaging), follows EvalBench architecture and security contracts, still builds and deploys, and is a well-scoped PR. Invoke locally with `/evalbench-review` or on GitHub PRs via `@gemini-cli /review` (or the `gemini-review` label). |

## How agents consume `evalbench-review`

`skills/evalbench-review/` is the single source of truth for both automated
GitHub PR reviews and local AI coding assistants:

- **GitHub PR Review Agent (`.github/workflows/gemini-dispatch.yml` &
  `.github/workflows/gemini-review.yml`)**: Runs
  [`.gemini/commands/evalbench-review.toml`](../.gemini/commands/evalbench-review.toml),
  which injects `AGENTS.md`, `skills/evalbench-review/SKILL.md`, and all
  checklists under `skills/evalbench-review/references/` directly into the
  review prompt. Any improvement to the skill immediately improves GitHub PR
  reviews.
- **Gemini CLI (local)**: Invoking `/evalbench-review` locally picks up
  `.gemini/commands/evalbench-review.toml`, or you can point the agent directly
  at `skills/evalbench-review/SKILL.md`.
- **Claude Code (local)**: Claude Code discovers project skills under
  `.claude/skills/`. To enable a skill in your local checkout, symlink it:

  ```bash
  mkdir -p .claude/skills
  ln -s ../../skills/evalbench-review .claude/skills/evalbench-review
  ```

  Symlinked skill directories are officially supported — Claude Code follows the
  link and reads `SKILL.md` from the target.

## Adding a skill

```bash
mkdir -p skills/<name>
$EDITOR skills/<name>/SKILL.md          # needs `name` and `description` frontmatter
```

Keep `SKILL.md` under ~500 lines and push long checklists into a `references/`
subdirectory, so they load only when that phase of the procedure needs them.
