#!/usr/bin/env python3
"""Spawn and manage nested Antigravity subagents via LanguageServerService/StartCascade."""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

IDLE_STATES: Tuple[str, ...] = ("CASCADE_RUN_STATUS_IDLE", "RUN_STATE_IDLE")
DEFAULT_TRAJECTORY_SOURCE = "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT"
SUBAGENT_TRAJECTORY_SOURCE = "CORTEX_TRAJECTORY_SOURCE_SUBAGENT"
DEFAULT_TRAJECTORY_TYPE = "CORTEX_TRAJECTORY_TYPE_CASCADE"
DEFAULT_SUBAGENT_TYPE = "custom-subagent"
PARENT_MESSAGE_TITLE = "Message from Parent Agent"


def ls_rpc(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Call Antigravity's local Connect HTTP+JSON LanguageServerService."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not token:
        raise RuntimeError("Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN in environment")
    url = f"http://{addr}/exa.language_server_pb.LanguageServerService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-codeium-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} on {method}: {body}") from exc


def slugify(text: str) -> str:
    """Normalize a model label into a lowercase hyphenated slug."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def list_models(
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
    filter_text: str = "",
) -> List[Dict[str, Any]]:
    """Fetch live model configs from GetCascadeModelConfigData."""
    data = rpc_fn("GetCascadeModelConfigData", {})
    needle = filter_text.strip().lower()
    items: List[Dict[str, Any]] = []
    for cfg in data.get("clientModelConfigs", []):
        label = str(cfg.get("label") or "")
        model_id = str((cfg.get("modelOrAlias") or {}).get("model") or "")
        if not model_id:
            continue
        slug = slugify(label)
        if needle and needle not in label.lower() and needle not in model_id.lower() and needle not in slug:
            continue
        items.append({"label": label, "slug": slug, "modelId": model_id})
    return items


def resolve_model(
    spec: str,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
) -> Tuple[str, str]:
    """Resolve an enum ID, exact label, or slug to (modelId, label)."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Model specifier cannot be empty")
    models = list_models(rpc_fn=rpc_fn)
    by_id = {m["modelId"]: m["label"] for m in models}
    if raw in by_id:
        return raw, by_id[raw]
    if raw.upper() in by_id:
        mid = raw.upper()
        return mid, by_id[mid]
    if raw.upper().startswith("MODEL_"):
        return raw.upper(), raw.upper()

    raw_lower = raw.lower()
    for m in models:
        if m["label"].lower() == raw_lower:
            return m["modelId"], m["label"]

    raw_slug = slugify(raw)
    slug_matches = [m for m in models if m["slug"] == raw_slug]
    if len(slug_matches) == 1:
        return slug_matches[0]["modelId"], slug_matches[0]["label"]
    if len(slug_matches) > 1:
        labels = ", ".join(m["label"] for m in slug_matches)
        raise RuntimeError(f"Ambiguous model {spec!r}; matches: {labels}")

    available = ", ".join(m["label"] for m in models)
    raise RuntimeError(f"Unknown model {spec!r}. Available: {available}")


def read_prompt(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    """Load prompt text from flag, file, or stdin ('-')."""
    if prompt_file:
        return pathlib.Path(prompt_file).read_text(encoding="utf-8").strip()
    if prompt == "-":
        return sys.stdin.read().strip()
    if prompt:
        return prompt.strip()
    raise ValueError("Provide --prompt <text>, --prompt -, or --prompt-file <path>")


def get_app_data_dir() -> pathlib.Path:
    """Resolve Antigravity AppData directory."""
    val = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    return pathlib.Path(val) if val else pathlib.Path.home() / ".gemini" / "antigravity"


def load_transcript(conv_id: str, app_data_dir: Optional[pathlib.Path] = None) -> List[Dict[str, Any]]:
    """Load transcript_full.jsonl (falling back to transcript.jsonl)."""
    root = app_data_dir or get_app_data_dir()
    logs_dir = root / "brain" / conv_id / ".system_generated" / "logs"
    for filename in ("transcript_full.jsonl", "transcript.jsonl"):
        path = logs_dir / filename
        if path.exists():
            return [json.loads(line) for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    return []


def extract_response_models(gen_meta: Dict[str, Any]) -> List[str]:
    """Extract sorted responseModel names from GetCascadeTrajectoryGeneratorMetadata."""
    found = set()
    for entry in gen_meta.get("generatorMetadata", []):
        if isinstance(entry, dict):
            cm = entry.get("chatModel") or {}
            rm = cm.get("responseModel") or cm.get("modelName")
            if rm:
                found.add(str(rm))
    return sorted(found)


def parse_tool_source_metadata() -> Optional[Dict[str, Any]]:
    """Extract clean ToolSourceMetadata from ANTIGRAVITY_SOURCE_METADATA if present."""
    raw = os.environ.get("ANTIGRAVITY_SOURCE_METADATA", "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("tool"), dict):
        return {"tool": parsed["tool"]}
    return None


def extract_latest_send_message(rows: List[Dict[str, Any]]) -> Tuple[str, Optional[str]]:
    """Return (message, model) from the most recent send_message tool call in transcript rows."""
    for row in reversed(rows):
        for tc in reversed(row.get("tool_calls") or []):
            if tc.get("name") == "send_message":
                msg = str((tc.get("args") or {}).get("Message") or "").strip()
                if msg:
                    return msg, row.get("model")
    return "", None


def extract_latest_response(
    traj: Dict[str, Any],
    rows: List[Dict[str, Any]],
) -> Tuple[str, Optional[str]]:
    """Return (content, transcript_model), preferring send_message reply when present."""
    sent_msg, sent_model = extract_latest_send_message(rows)
    if sent_msg:
        return sent_msg.lstrip("\ufeff"), sent_model
    for row in reversed(rows):
        if row.get("type") == "PLANNER_RESPONSE" and row.get("content"):
            return str(row["content"]).lstrip("\ufeff"), row.get("model")
    for step in reversed(traj.get("steps", [])):
        pr = step.get("plannerResponse") or {}
        text = pr.get("modifiedResponse") or pr.get("response") or ""
        if text:
            return str(text).lstrip("\ufeff"), None
    return "", None


def spawn_subagent(
    model_spec: str,
    prompt_text: Optional[str],
    parent_id: Optional[str] = None,
    detached: bool = False,
    type_name: str = DEFAULT_SUBAGENT_TYPE,
    role: Optional[str] = None,
    tags: Optional[List[str]] = None,
    workspace_uris: Optional[List[str]] = None,
    no_send: bool = False,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
) -> Dict[str, Any]:
    """Spawn a nested subagent via StartCascade + SendAgentMessage + empty wakeup."""
    model_id, label = resolve_model(model_spec, rpc_fn=rpc_fn)
    resolved_role = (role or label).strip()

    resolved_parent: Optional[str] = None
    if not detached:
        pid = (parent_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
        if pid:
            resolved_parent = pid

    start_payload: Dict[str, Any] = {
        "source": SUBAGENT_TRAJECTORY_SOURCE if resolved_parent else DEFAULT_TRAJECTORY_SOURCE,
        "trajectoryType": DEFAULT_TRAJECTORY_TYPE,
        "requestedModel": model_id,
    }
    if tags:
        start_payload["tags"] = tags
    if workspace_uris:
        start_payload["workspaceUris"] = workspace_uris
    if resolved_parent:
        start_payload["parentConversationId"] = resolved_parent
        start_payload["subagentDescriptor"] = {"typeName": type_name, "role": resolved_role}

    res = rpc_fn("StartCascade", start_payload)
    conv_id = res.get("cascadeId") or (res.get("conversation") or {}).get("id")
    if not conv_id:
        raise RuntimeError(f"StartCascade did not return cascadeId: {res}")

    sent = False
    if not no_send:
        if not prompt_text:
            raise ValueError("prompt_text is required unless no_send=True")
        if resolved_parent:
            msg_payload: Dict[str, Any] = {
                "recipient": conv_id,
                "senderId": resolved_parent,
                "content": prompt_text,
                "displayTitle": PARENT_MESSAGE_TITLE,
            }
            src_meta = parse_tool_source_metadata()
            if src_meta:
                msg_payload["sourceMetadata"] = src_meta
            rpc_fn("SendAgentMessage", msg_payload)
            # Initialize executor CascadeConfig and drain queued parent message with zero USER_INPUT steps
            rpc_fn(
                "SendUserCascadeMessage",
                {
                    "cascadeId": conv_id,
                    "items": [],
                    "messageOrigin": "AGENT_MESSAGE_ORIGIN_SUBAGENT",
                    "cascadeConfig": {"plannerConfig": {"planModel": model_id}},
                },
            )
        else:
            rpc_fn(
                "SendUserCascadeMessage",
                {
                    "cascadeId": conv_id,
                    "items": [{"text": prompt_text}],
                    "cascadeConfig": {"plannerConfig": {"planModel": model_id}},
                },
            )
        sent = True

    nesting_depth: Optional[int] = None
    try:
        meta = rpc_fn("GetConversationMetadata", {"conversationId": conv_id}).get("metadata", {})
        nesting_depth = meta.get("nestingDepth")
        if meta.get("parentConversationId"):
            resolved_parent = meta["parentConversationId"]
    except RuntimeError:
        pass

    return {
        "ok": True,
        "conversationId": conv_id,
        "conversationLink": f"conversation://{conv_id}",
        "parentConversationId": resolved_parent,
        "nestingDepth": nesting_depth,
        "typeName": type_name if resolved_parent else None,
        "role": resolved_role if resolved_parent else None,
        "resolvedLabel": label,
        "requestedModel": model_id,
        "promptSent": sent,
    }


def get_status(
    conv_id: str,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
    app_data_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Return status, nesting metadata, step count, and verified models for a subagent."""
    res = rpc_fn("GetCascadeTrajectory", {"cascadeId": conv_id})
    traj = res.get("trajectory", {}) if isinstance(res, dict) else {}
    meta = traj.get("metadata", {}) if isinstance(traj, dict) else {}
    rows = load_transcript(conv_id, app_data_dir=app_data_dir)
    t_models = {str(r["model"]) for r in rows if r.get("model")}
    s_models: List[str] = []
    try:
        s_models = extract_response_models(
            rpc_fn("GetCascadeTrajectoryGeneratorMetadata", {"cascadeId": conv_id})
        )
    except RuntimeError:
        pass
    content, _ = extract_latest_response(traj, rows)
    return {
        "conversationId": conv_id,
        "runState": res.get("status") if isinstance(res, dict) else None,
        "parentConversationId": meta.get("parentConversationId"),
        "nestingDepth": meta.get("nestingDepth"),
        "stepCount": len(rows) or res.get("numTotalSteps", 0),
        "modelsSeen": sorted(t_models | set(s_models)),
        "latestResponsePreview": content[:200] if content else None,
    }


def collect_response(
    conv_id: str,
    wait: bool = False,
    timeout: int = 120,
    poll_interval: float = 2.0,
    force: bool = False,
    out_path: Optional[str] = None,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
    app_data_dir: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Collect the latest PLANNER_RESPONSE and server-side responseModel."""
    deadline = time.monotonic() + timeout
    res = rpc_fn("GetCascadeTrajectory", {"cascadeId": conv_id})
    while wait and (res.get("status") not in IDLE_STATES) and time.monotonic() < deadline:
        time.sleep(poll_interval)
        res = rpc_fn("GetCascadeTrajectory", {"cascadeId": conv_id})

    run_state = res.get("status") if isinstance(res, dict) else None
    if run_state not in IDLE_STATES and not force:
        raise RuntimeError(f"Subagent {conv_id} is not idle (runState={run_state}); pass --wait or --force")

    traj = res.get("trajectory", {}) if isinstance(res, dict) else {}
    rows = load_transcript(conv_id, app_data_dir=app_data_dir)
    content, transcript_model = extract_latest_response(traj, rows)
    if not content:
        raise RuntimeError(f"No PLANNER_RESPONSE content found for {conv_id}")

    s_models: List[str] = []
    try:
        s_models = extract_response_models(
            rpc_fn("GetCascadeTrajectoryGeneratorMetadata", {"cascadeId": conv_id})
        )
    except RuntimeError:
        pass
    verified_model = s_models[-1] if s_models else transcript_model

    if out_path:
        dest = pathlib.Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content + "\n", encoding="utf-8")

    return {
        "ok": True,
        "conversationId": conv_id,
        "conversationLink": f"conversation://{conv_id}",
        "runState": run_state,
        "verifiedModel": verified_model,
        "content": content,
    }


def send_followup(
    conv_id: str,
    prompt_text: str,
    model_spec: Optional[str] = None,
    parent_id: Optional[str] = None,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
) -> Dict[str, Any]:
    """Send a follow-up parent message to an existing subagent cascade."""
    sender = (parent_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
    resolved_model: Optional[str] = None
    if model_spec:
        resolved_model, _ = resolve_model(model_spec, rpc_fn=rpc_fn)

    if sender:
        msg_payload: Dict[str, Any] = {
            "recipient": conv_id,
            "senderId": sender,
            "content": prompt_text,
            "displayTitle": PARENT_MESSAGE_TITLE,
        }
        src_meta = parse_tool_source_metadata()
        if src_meta:
            msg_payload["sourceMetadata"] = src_meta
        rpc_fn("SendAgentMessage", msg_payload)
        if resolved_model:
            rpc_fn(
                "SendUserCascadeMessage",
                {
                    "cascadeId": conv_id,
                    "items": [],
                    "messageOrigin": "AGENT_MESSAGE_ORIGIN_SUBAGENT",
                    "cascadeConfig": {"plannerConfig": {"planModel": resolved_model}},
                },
            )
    else:
        payload: Dict[str, Any] = {"cascadeId": conv_id, "items": [{"text": prompt_text}]}
        if resolved_model:
            payload["cascadeConfig"] = {"plannerConfig": {"planModel": resolved_model}}
        rpc_fn("SendUserCascadeMessage", payload)
    return {"ok": True, "conversationId": conv_id, "requestedModel": resolved_model}


def stop_subagent(
    conv_id: str,
    notify_parent: bool = False,
    rpc_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]] = ls_rpc,
) -> Dict[str, Any]:
    """Cancel an active subagent invocation."""
    rpc_fn("CancelCascadeInvocation", {"cascadeId": conv_id, "notifyParent": notify_parent})
    return {"ok": True, "conversationId": conv_id, "cancelled": True, "notifyParent": notify_parent}


class InvokeCustomSubagentTests(unittest.TestCase):
    """Offline deterministic unit tests."""

    def _fake_models_rpc(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if method == "GetCascadeModelConfigData":
            return {
                "clientModelConfigs": [
                    {"label": "Claude Opus 5.5 (High)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M402"}},
                    {"label": "Claude Sonnet 5.5 (Medium)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M404"}},
                    {"label": "Orchestrator (Neon)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M537"}},
                ]
            }
        raise AssertionError(f"Unexpected RPC {method}")

    def test_resolve_model_formats(self) -> None:
        self.assertEqual(resolve_model("MODEL_PLACEHOLDER_M402", self._fake_models_rpc)[0], "MODEL_PLACEHOLDER_M402")
        self.assertEqual(resolve_model("Claude Sonnet 5.5 (Medium)", self._fake_models_rpc)[0], "MODEL_PLACEHOLDER_M404")
        self.assertEqual(resolve_model("claude-opus-5-5-high", self._fake_models_rpc)[0], "MODEL_PLACEHOLDER_M402")
        self.assertEqual(resolve_model("orchestrator-neon", self._fake_models_rpc)[0], "MODEL_PLACEHOLDER_M537")
        with self.assertRaises(RuntimeError):
            resolve_model("does-not-exist", self._fake_models_rpc)

    def test_spawn_status_collect_send_stop(self) -> None:
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def fake_rpc(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
            calls.append((method, dict(payload)))
            if method == "GetCascadeModelConfigData":
                return self._fake_models_rpc(method, payload)
            if method == "StartCascade":
                return {"cascadeId": "sub-1"}
            if method in ("SendAgentMessage", "SendUserCascadeMessage"):
                return {}
            if method == "GetConversationMetadata":
                return {"metadata": {"parentConversationId": "parent-9", "nestingDepth": 1}}
            if method == "GetCascadeTrajectory":
                return {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "numTotalSteps": 2,
                    "trajectory": {
                        "metadata": {"parentConversationId": "parent-9", "nestingDepth": 1},
                        "steps": [{"plannerResponse": {"response": "done"}}],
                    },
                }
            if method == "GetCascadeTrajectoryGeneratorMetadata":
                return {"generatorMetadata": [{"chatModel": {"responseModel": "claude-sonnet-5-5-medium"}}]}
            if method == "CancelCascadeInvocation":
                return {}
            raise AssertionError(f"Unexpected RPC {method}")

        spawned = spawn_subagent(
            "claude-sonnet-5-5-medium",
            "hello",
            parent_id="parent-9",
            type_name="reviewer",
            role="Sonnet Reviewer",
            tags=["custom"],
            rpc_fn=fake_rpc,
        )
        self.assertEqual(spawned["conversationId"], "sub-1")
        self.assertEqual(spawned["requestedModel"], "MODEL_PLACEHOLDER_M404")
        self.assertEqual(spawned["nestingDepth"], 1)
        self.assertEqual(spawned["typeName"], "reviewer")
        self.assertEqual(spawned["role"], "Sonnet Reviewer")
        self.assertEqual(
            [m for m, _ in calls[:5]],
            [
                "GetCascadeModelConfigData",
                "StartCascade",
                "SendAgentMessage",
                "SendUserCascadeMessage",
                "GetConversationMetadata",
            ],
        )
        start_body = calls[1][1]
        self.assertEqual(start_body["parentConversationId"], "parent-9")
        self.assertEqual(start_body["source"], SUBAGENT_TRAJECTORY_SOURCE)
        self.assertEqual(start_body["trajectoryType"], DEFAULT_TRAJECTORY_TYPE)
        self.assertEqual(start_body["subagentDescriptor"], {"typeName": "reviewer", "role": "Sonnet Reviewer"})
        self.assertEqual(start_body["tags"], ["custom"])
        self.assertEqual(calls[2][1]["recipient"], "sub-1")
        self.assertEqual(calls[2][1]["senderId"], "parent-9")
        self.assertEqual(calls[2][1]["displayTitle"], PARENT_MESSAGE_TITLE)
        self.assertEqual(calls[3][1]["items"], [])
        self.assertEqual(calls[3][1]["messageOrigin"], "AGENT_MESSAGE_ORIGIN_SUBAGENT")

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            st = get_status("sub-1", rpc_fn=fake_rpc, app_data_dir=root)
            self.assertEqual(st["modelsSeen"], ["claude-sonnet-5-5-medium"])
            self.assertEqual(st["latestResponsePreview"], "done")

            out_file = root / "out.md"
            col = collect_response("sub-1", out_path=str(out_file), rpc_fn=fake_rpc, app_data_dir=root)
            self.assertEqual(col["verifiedModel"], "claude-sonnet-5-5-medium")
            self.assertEqual(col["content"], "done")
            self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "done")

            # send_message tool call payload takes priority over wrap-up text
            logs = root / "brain" / "sub-1" / ".system_generated" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            rows = [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "model": "claude-sonnet-5-5-medium", "tool_calls": [{"name": "send_message", "args": {"Message": "real reply"}}]},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "claude-sonnet-5-5-medium", "content": "Sent reply to parent."},
            ]
            (logs / "transcript_full.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            col2 = collect_response("sub-1", rpc_fn=fake_rpc, app_data_dir=root)
            self.assertEqual(col2["content"], "real reply")

        self.assertTrue(send_followup("sub-1", "next", model_spec="claude-opus-5-5-high", parent_id="parent-9", rpc_fn=fake_rpc)["ok"])
        self.assertTrue(stop_subagent("sub-1", notify_parent=True, rpc_fn=fake_rpc)["cancelled"])


def run_self_tests() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(InvokeCustomSubagentTests)
    buf = io.StringIO()
    result = unittest.TextTestRunner(stream=buf, verbosity=2).run(suite)
    print(buf.getvalue())
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Spawn and manage nested subagents via StartCascade")
    parser.add_argument("--self-test", action="store_true", help="Run deterministic offline unit tests")
    sub = parser.add_subparsers(dest="command")

    p_models = sub.add_parser("models", help="List live models from GetCascadeModelConfigData")
    p_models.add_argument("--filter", default="", help="Substring filter (case-insensitive)")

    p_spawn = sub.add_parser("spawn", help="Spawn a nested subagent")
    p_spawn.add_argument("--model", required=True, help="Enum ID, label, or slug")
    p_spawn.add_argument("--prompt", default=None, help="Prompt text, or '-' for stdin")
    p_spawn.add_argument("--prompt-file", default=None, help="Read prompt from file")
    p_spawn.add_argument("--parent-id", default=None, help="Parent conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")
    p_spawn.add_argument("--type-name", default=DEFAULT_SUBAGENT_TYPE, help="Subagent typeName shown in manage_subagents")
    p_spawn.add_argument("--role", default=None, help="Subagent role label (defaults to resolved model label)")
    p_spawn.add_argument("--detached", action="store_true", help="Omit parentConversationId")
    p_spawn.add_argument("--tags", default="", help="Comma-separated tags")
    p_spawn.add_argument("--workspace-uri", action="append", default=[], help="Workspace URI (repeatable)")
    p_spawn.add_argument("--no-send", action="store_true", help="Call StartCascade without sending initial prompt")

    p_status = sub.add_parser("status", help="Inspect subagent status and verified models")
    p_status.add_argument("--id", required=True, help="Subagent conversation ID")

    p_collect = sub.add_parser("collect", help="Collect latest PLANNER_RESPONSE")
    p_collect.add_argument("--id", required=True, help="Subagent conversation ID")
    p_collect.add_argument("--wait", action="store_true", help="Poll until idle")
    p_collect.add_argument("--timeout", type=int, default=120, help="Max wait seconds")
    p_collect.add_argument("--force", action="store_true", help="Collect even if not idle")
    p_collect.add_argument("--out", default=None, help="Optional output file path")

    p_send = sub.add_parser("send", help="Send a follow-up message")
    p_send.add_argument("--id", required=True, help="Subagent conversation ID")
    p_send.add_argument("--prompt", default=None, help="Prompt text, or '-' for stdin")
    p_send.add_argument("--prompt-file", default=None, help="Read prompt from file")
    p_send.add_argument("--model", default=None, help="Optional model override")
    p_send.add_argument("--parent-id", default=None, help="Sender conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")

    p_stop = sub.add_parser("stop", help="Cancel a running subagent invocation")
    p_stop.add_argument("--id", required=True, help="Subagent conversation ID")
    p_stop.add_argument("--notify-parent", action="store_true", help="Notify parent conversation")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_tests()
    if args.command == "models":
        print(json.dumps(list_models(filter_text=args.filter), indent=2))
        return 0
    if args.command == "spawn":
        prompt_text = None if args.no_send else read_prompt(args.prompt, args.prompt_file)
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
        out = spawn_subagent(
            args.model,
            prompt_text,
            parent_id=args.parent_id,
            detached=args.detached,
            type_name=args.type_name,
            role=args.role,
            tags=tags,
            workspace_uris=args.workspace_uri or None,
            no_send=args.no_send,
        )
        print(json.dumps(out, indent=2))
        return 0
    if args.command == "status":
        print(json.dumps(get_status(args.id), indent=2))
        return 0
    if args.command == "collect":
        out = collect_response(args.id, wait=args.wait, timeout=args.timeout, force=args.force, out_path=args.out)
        print(json.dumps(out, indent=2))
        return 0
    if args.command == "send":
        out = send_followup(args.id, read_prompt(args.prompt, args.prompt_file), model_spec=args.model, parent_id=args.parent_id)
        print(json.dumps(out, indent=2))
        return 0
    if args.command == "stop":
        print(json.dumps(stop_subagent(args.id, notify_parent=args.notify_parent), indent=2))
        return 0
    build_parser().print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
