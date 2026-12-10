"""Expose the original discovery tools with signed, client-independent guest handles."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from biologix_ai.guest_workflow import INTERNAL_ARGUMENTS, valid_run_id
from biologix_ai.protocol_gate import BOOTSTRAP_TOOL, REMOTE_PROTOCOL_TOOLS, REMOTE_TOOL_STEPS
from biologix_ai.session_export import sign_token, verify_token


WORKFLOW_STARTS_PER_HOUR = 2
JOB_TTL_S = 24 * 3600
MAX_STEP_ARGUMENT_BYTES = 48_000
PUBLIC_AUTH = {"securitySchemes": [{"type": "noauth"}]}
GATEWAY_TOOLS = {"await_biologix_job", "biologix_runtime_status"}


async def _original_tools() -> list:
    from biologix_ai_mcp_server import _configure_protocol_surface, mcp, portable_schema

    _configure_protocol_surface(mcp)
    catalog = {tool.name: tool for tool in await mcp.list_tools()}
    public = []
    for name in REMOTE_PROTOCOL_TOOLS:
        if name in GATEWAY_TOOLS:
            continue
        original = catalog[name]
        schema = portable_schema(original.inputSchema)
        properties = {key: value for key, value in schema["properties"].items() if key not in INTERNAL_ARGUMENTS}
        required = [key for key in schema.get("required", []) if key in properties]
        properties["run"] = {"type": "string", "description": "Signed guest run handle returned by begin_biologix_discovery."}
        if name != BOOTSTRAP_TOOL:
            required.append("run")
        if "compute" in properties:
            properties["compute"] = {"type": "string", "enum": ["cpu"], "default": "cpu"}
        schema.update(properties=properties, required=required, additionalProperties=False)
        description = REMOTE_TOOL_STEPS[name].replace("session_dir as run_dir", "signed run handle")
        public.append(original.model_copy(update={
            "inputSchema": schema,
            "outputSchema": None,
            "description": f"{description} Poll queued steps with await_biologix_job, then follow protocol.next_required_tool.",
            "meta": PUBLIC_AUTH,
        }))
    return public


def _verified(token: str) -> str | None:
    return verify_token(token) if isinstance(token, str) and len(token) <= 512 else None


def job_identity(token: str) -> tuple[str | None, str | None]:
    value = _verified(token)
    if not value:
        return None, None
    call_id, _, run_id = value.partition("|")
    if not call_id.startswith("fc-") or (run_id and not valid_run_id(run_id)):
        return None, None
    return call_id, run_id or None


class GuestWorkflowMCP:
    def __init__(self, quota: Any, spawn_step: Any):
        self.quota = quota
        self.spawn_step = spawn_step
        self.lock = asyncio.Lock()
        self.catalog: dict[str, Any] | None = None

    async def tools(self) -> dict[str, Any]:
        if self.catalog is None:
            self.catalog = {tool.name: tool for tool in await _original_tools()}
        return self.catalog

    async def release(self, run_id: str, call_id: str) -> None:
        async with self.lock:
            key = f"pending:{run_id}"
            if await self.quota.get.aio(key) == call_id:
                await self.quota.pop.aio(key, None)

    async def _reserve_start(self) -> bool:
        hour = int(time.time() // 3600)
        for slot in range(WORKFLOW_STARTS_PER_HOUR):
            if await self.quota.put.aio(f"workflow:{hour}:{slot}", True, skip_if_exists=True):
                return True
        return False

    @staticmethod
    def running(run_id: str, call_id: str, run: str) -> dict[str, Any]:
        job = sign_token(f"{call_id}|{run_id}", ttl_s=JOB_TTL_S)
        return {
            "status": "running", "run": run, "job_id": job, "poll_after_seconds": 15,
            "protocol": {"next_required_tool": "await_biologix_job", "next_arguments": {"job_id": job}},
        }

    async def submit(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        schema = (await self.tools())[name].inputSchema
        if not isinstance(arguments, dict) or len(json.dumps(arguments).encode("utf-8")) > MAX_STEP_ARGUMENT_BYTES:
            return {"ok": False, "error": "The tool arguments are too large or have the wrong format."}
        fields = set(arguments)
        if fields - schema["properties"].keys() or set(schema.get("required", [])) - fields:
            return {"ok": False, "error": "Provide the advertised tool arguments. Server paths cannot be specified."}
        if "compute" in arguments and arguments["compute"] != "cpu":
            return {"ok": False, "error": "Guest discovery supports CPU only."}

        run = arguments.get("run", "")
        step = {key: value for key, value in arguments.items() if key != "run"}
        if not run and name == BOOTSTRAP_TOOL:
            if not await self._reserve_start():
                return {"status": "busy", "error": "The public discovery start limit has been reached for this hour."}
            run_id = f"guest-{uuid.uuid4().hex}"
            run = sign_token(run_id, ttl_s=JOB_TTL_S)
        else:
            run_id = _verified(run)
            if not run_id or not valid_run_id(run_id):
                return {"status": "not_found", "error": "The guest run handle is missing, invalid, or expired."}

        async with self.lock:
            key = f"pending:{run_id}"
            if not await self.quota.put.aio(key, "starting", skip_if_exists=True):
                pending = await self.quota.get.aio(key)
                if isinstance(pending, str) and pending.startswith("fc-"):
                    return self.running(run_id, pending, run)
                return {"status": "busy", "run": run, "error": "A step is already being submitted for this run."}
            try:
                call = await self.spawn_step(run_id, name, step)
            except Exception:
                await self.quota.pop.aio(key, None)
                raise
            await self.quota.put.aio(key, call.object_id)
        return self.running(run_id, call.object_id, run)

    def install(self, server: Any) -> None:
        @server._mcp_server.list_tools()
        async def list_tools():
            return [*(await self.tools()).values(), *await server.list_tools()]

        @server._mcp_server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict[str, Any]):
            if name in await self.tools():
                return await self.submit(name, arguments)
            return await server.call_tool(name, arguments)
