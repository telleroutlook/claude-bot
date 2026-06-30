# claude-bot

Autonomous GitHub development bot powered by Claude Code + Z.AI GLM.

## What it does

- Polls GitHub issues labeled `claude` across registered repositories
- Uses Claude Code to implement issues automatically
- Runs local tests, creates PRs, performs AI code review, and merges
- Patrols repos every 2 hours when idle: code review, dependency research, iteration suggestions
- Self-introspection: clusters recurring errors from its own logs/journals and files `self-fix` issues on claude-bot (issue #13)
- Graceful shutdown, per-job logs, watchdog auto-recovery

## Structure

```
scheduler.py        Poll GitHub, enqueue jobs, AI priority + dependency analysis
worker.py           Claim jobs, run Claude Code, test, PR, review, merge
patrol.py           Idle-time code review / research / iteration patrol + self-introspection
discussion_responder.py  Replies to external GitHub Discussions comments with full org context (opus)
bin/
  bash-guard.sh     PreToolUse hook — blocks git push, publish, ssh, secrets
  watchdog.sh       Service monitor + daily token report
.claude/
  agents/           implementer, reviewer, deep-reviewer
  settings.json     Permission deny list + PreToolUse hooks
systemd/            Service and timer unit files
repos.yml           Monitored repositories configuration
```

## Setup

See `claude-bot.env.example` for required environment variables.
