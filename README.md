# invoke_custom_subagent

A portable Antigravity skill for spawning, inspecting, messaging, collecting, and stopping nested subagents attached to the current conversation via `LanguageServerService/StartCascade` — using any live model and reasoning effort returned by `GetCascadeModelConfigData` (including models omitted from `invoke_subagent`'s enum, such as Claude Opus 5.5 and Claude Sonnet 5.5).

## Install

Copy **this entire folder** as `invoke_custom_subagent` into your agent skills directory:

| Agent | Project scope | User scope |
|---|---|---|
| Antigravity | `.agents/skills/` | `~/.gemini/config/skills/` |
| Claude Code | `.claude/skills/` | `~/.claude/skills/` |
| Codex | `.agents/skills/` | `~/.agents/skills/` |
| OpenCode | `.opencode/skills/` | `~/.config/opencode/skills/` |

Requires Python 3.8+ (standard library only, zero external packages).

## Quick Start

```bash
# 1. List live models and enum IDs
python scripts/invoke_custom_subagent.py models --filter claude

# 2. Spawn a nested subagent (enum ID, exact label, or slug)
python scripts/invoke_custom_subagent.py spawn \
  --model "claude-sonnet-5-5-medium" \
  --type-name "doc-reviewer" \
  --role "Docs Reviewer" \
  --prompt "Review README.md for broken links and reply concisely via send_message."

# 3. Native manage_subagents(Action="list") and built-in send_message now work directly;
# optional CLI helpers:
python scripts/invoke_custom_subagent.py status --id <conversationId>
python scripts/invoke_custom_subagent.py collect --id <conversationId> --wait --timeout 120 --out reply.md
python scripts/invoke_custom_subagent.py send --id <conversationId> --prompt "Summarize in 2 bullets."
python scripts/invoke_custom_subagent.py stop --id <conversationId> --notify-parent

# Run offline self-tests
python scripts/invoke_custom_subagent.py --self-test
```

## Notes

- Inside Antigravity agent shells, `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are used to reach `LanguageServerService`, and `ANTIGRAVITY_CONVERSATION_ID` is used automatically as `parentConversationId` (`--parent-id` overrides, `--detached` omits).
- Attached spawns use `StartCascade` (`subagentDescriptor`) → `SendAgentMessage` (`"Message from Parent Agent"`) → empty `SendUserCascadeMessage` wakeup (zero `USER_INPUT` steps), so children appear with role/type in `manage_subagents`, reply natively via `send_message`, and wake on built-in `send_message` follow-ups while keeping their requested model.

## License

Licensed under the [Creative Commons Attribution 4.0 International Public License](LICENSE) (`CC BY 4.0`).
