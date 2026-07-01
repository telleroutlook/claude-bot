# Design Philosophy

## Core goal

> The true goal is for the system to have self-judgment capability — to make autonomous decisions in any situation, rather than producing edge cases that require human judgment.

The system is not measured by how many issues it resolves. It is measured by **how rarely a human needs to intervene**.

Every time a human must SSH in, manually close an issue, push a deploy, or make a judgment call, that is a design failure that should become a future issue.

This principle is quantified by the **autonomy score** (`db.compute_autonomy`,
served at `/autonomy` on the status server): the share of resolved issues the
bot completed end-to-end without a human — `merged / (merged + gave_up +
discuss_only_mode)`. Outcomes that are the bot's own judgment calls
(`permanently_excluded`, `repo_not_registered`) do not count against it. The
score is the number we want to drive toward 100.

## What autonomous means

- Discovers its own problems (via patrol, logs, CI failures)
- Opens its own issues
- Implements its own fixes
- Merges and deploys its own PRs
- **Judges edge cases itself** — already-resolved issues, ambiguous tasks, deployment conflicts — without asking a human

## What the bot should do when it cannot proceed

If the bot encounters a situation where it cannot make progress:

1. **Do not silently fail** — never produce an empty diff without explanation
2. **Post a GitHub comment** explaining what was found and why it cannot proceed
3. **Close the issue** if it is already resolved or genuinely unimplementable
4. **Ask for clarification** only when truly necessary, with a specific question

## Design principle for every new feature

Before implementing anything, ask:
- Does this require human judgment to operate? → If yes, add self-judgment logic
- Will this produce edge cases that silently fail? → If yes, add explicit handling
- After this is deployed, will a human ever need to intervene for this scenario? → If yes, redesign

## Reference issues

- #84: auto-judge repeated empty diffs
- #85: scheduler checks if GitHub issue is still open
- #86: self-update auto-fetches new commits
- #89: auto-close unimplementable issues
- #91: pre-implementation judgment preamble in implement_prompt
- #98: autonomy score dashboard (quantifies "how rarely a human intervenes")
