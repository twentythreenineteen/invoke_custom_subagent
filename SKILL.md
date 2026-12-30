---
name: invoke_custom_subagent
description: Spawn, inspect, message, collect, and stop nested Antigravity subagents using any live model and reasoning effort exposed by LanguageServerService (including Claude Opus/Sonnet 5.5, Gemini Neon/Carbon/Helium/Hydrogen, and Orchestrator) via StartCascade. Use when invoke_subagent's model enum lacks the requested model or effort level.
---

# Invoke Custom Subagent

Spawn and manage nested subagents attached to the current conversation (`conversation://<id>`, `nestingDepth: 1`) with any model and reasoning effort returned by `LanguageServerService/GetCascadeModelConfigData` — including models omitted from `invoke_subagent`'s enum (such as Claude Opus 5.5 and Claude Sonnet 5.5).

## When to use

- You need to spawn a nested subagent on **Claude Opus 5.5** (`Low`/`Medium`/`High`), **Claude Sonnet 5.5** (`Low`/`Medium`/`High`), or another model/effort missing from `invoke_subagent`.
- You want live discovery of available model enum IDs instead of hardcoded placeholders.
- You want programmatic `status`, `collect`, follow-up `send`, or `stop` over an already-spawned subagent.

## Workflow / Quick start

Requires Python 3.8+ (stdlib only) inside an Antigravity shell with `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`. `ANTIGRAVITY_CONVERSATION_ID` is used automatically as `parentConversationId` unless `--parent-id` or `--detached` is passed.

```bash
# 1. List live models and placeholder enum IDs
python scripts/invoke_custom_subagent.py models --filter claude

# 2. Spawn a nested subagent (enum ID, exact label, or slug; single-line works in bash & pwsh)
python scripts/invoke_custom_subagent.py spawn --model "claude-sonnet-5-5-medium" --type-name "doc-reviewer" --role "Docs Reviewer" --prompt "Review README.md for broken links and reply via send_message."

# 3. Link [Open Nested Subagent](conversation://<id>) immediately.
# CLI helpers for optional programmatic inspection/control:
python scripts/invoke_custom_subagent.py status --id <conversationId>
python scripts/invoke_custom_subagent.py collect --id <conversationId> --wait --timeout 120 --out reply.md
python scripts/invoke_custom_subagent.py send --id <conversationId> --prompt "Summarize in 2 bullets."
python scripts/invoke_custom_subagent.py stop --id <conversationId> --notify-parent

# Offline unit tests
python scripts/invoke_custom_subagent.py --self-test
```

## Notes

- **Accepted `--model` formats:** live enum ID (e.g. `MODEL_PLACEHOLDER_M404` from `models`), exact label (`"Claude Sonnet 5.5 (Medium)"`), or slug (`claude-sonnet-5-5-medium`, `gemini-neon-xhigh`, `orchestrator-neon`).
- **3-RPC native subagent bootstrap (handled automatically):**
  1. `StartCascade` with `source: "CORTEX_TRAJECTORY_SOURCE_SUBAGENT"`, `trajectoryType: "CORTEX_TRAJECTORY_TYPE_CASCADE"`, `requestedModel`, `parentConversationId`, and `subagentDescriptor` (`typeName`/`role`).
  2. `SendAgentMessage` delivering the initial prompt as `"Message from Parent Agent"` (`eventType: "agent_message"`, `senderId: <parentId>`).
  3. Empty `SendUserCascadeMessage` (`items: []`, `messageOrigin: "AGENT_MESSAGE_ORIGIN_SUBAGENT"`, `cascadeConfig.plannerConfig.planModel`) to initialize the executor and drain the queued parent message with zero `USER_INPUT` steps.
- **Native tools work after spawn:** Attached children appear with their `role`/`type` in `manage_subagents(Action="list")`, reply natively via `send_message`, and wake automatically on built-in `send_message` follow-ups while keeping their spawned model.
- **Prompt files:** Use `--prompt-file <path>` (or `--prompt -` for stdin) for multi-line prompts to avoid shell quoting issues.

## Anti-Patterns

- DO NOT hardcode `MODEL_PLACEHOLDER_*` IDs across scripts when `models` / live resolution can look them up from `GetCascadeModelConfigData`.
- DO NOT treat `CASCADE_RUN_STATUS_RUNNING` as finished; wait for the idle wakeup or pass `--wait` to `collect`.
- DO NOT print or persist `ANTIGRAVITY_CSRF_TOKEN`.
- DO NOT retry bypassing RPC errors if a local server returns `401`/`403` — report the block and stop.
