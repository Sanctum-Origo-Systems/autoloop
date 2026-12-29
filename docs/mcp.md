# Using autoloop from Claude

autoloop has an MCP server: a small program that lets Claude Code run autoloop for you. You can then say "implement the next ready issue" in a chat, also from your phone.

## Set it up

Install autoloop with the `mcp` extra:

```bash
uv tool install --force "autoloop[mcp] @ git+https://github.com/Sanctum-Origo-Systems/autoloop@<tag>"
```

Configure the autoloop MCP server by adding to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "autoloop-mcp": {
      "command": "autoloop-mcp",
      "autoApprove": ["autoloop_status", "autoloop_triage", "autoloop_implement", "autoloop_fix_pr", "autoloop_review_pr"]
    }
  }
}
```

Runs started through the MCP tools (`implement`, `triage`, `fix-pr`, `preflight`) write their stdout and stderr to `~/.autoloop/<repo-hash>/mcp-runs/<UTC timestamp>-<command>.log`; the tool's reply includes the path.

`autoloop_review_pr` and `autoloop_fix_pr` refuse [pull requests from outside](pull-requests.md#pull-requests-from-outside). For `autoloop_fix_pr`, the reason is in that log.

Restart Claude Code after installing or updating, so it picks up the new version.

The tools are `autoloop_status`, `autoloop_triage`, `autoloop_implement`, `autoloop_fix_pr`, `autoloop_review_pr`, `autoloop_preflight` and `autoloop_eval`.

## Mobile workflow

Requires a Claude Code session running in tmux on your VPS. Start it once:

```bash
ssh your-vps
cd ~/your-project
tmux new -s claude
claude
# Detach: Ctrl+B then D
```

The session persists after you disconnect. Reconnect anytime with `tmux attach`.

**Enable remote control:** In the Claude Code session on the VPS, run `/login` to authenticate, then enable remote connections in settings. This allows the Claude mobile app to send messages to the VPS session.

Two mobile apps, two roles:

- **GitHub mobile app** ([iOS](https://apps.apple.com/app/github/id1477376905) / [Android](https://play.google.com/store/apps/details?id=com.github.android)): review diffs, approve, and merge PRs
- **Claude mobile app** ([iOS](https://apps.apple.com/app/claude/id6473753684) / [Android](https://play.google.com/store/apps/details?id=com.anthropic.claude)): tap **Code** at the bottom, select your VPS session from the list, and use the chat to invoke autoloop commands

Example workflow from your phone:

1. **GitHub app**: review and merge a PR
2. **Claude app**: "Implement the next ready issue". Autoloop picks the top issue and starts working
3. **Claude app**: "Check autoloop status". See progress, ready issue count, next timer
4. **Claude app**: "Fix PR 42". Rebases and resolves conflicts or failing checks
