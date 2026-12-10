"""Public MCP simulation entry point. Deploy separately from the private app."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import modal

if modal.is_local():
    from modal_app import image
else:
    # The deployed Function already has its image. Its runtime imports this
    # module, but does not need the private app's build configuration.
    image = None


app = modal.App("biologix-mcp-guest")
quota = modal.Dict.from_name("biologix-mcp-guest-quota", create_if_missing=True)
workflow_volume = modal.Volume.from_name("biologix-mcp-guest-runs", create_if_missing=True)
signing_secret = modal.Secret.from_name(
    "biologix-mcp-guest", required_keys=["BIOLOGIX_DOWNLOAD_KEY"]
)

JOBS_PER_HOUR = 8
JOB_TTL_S = 24 * 3600
# ChatGPT's proxy completed a 144.5 s call but returned HTTP 504 at 240 s, so hold
# the connection well inside that; the client just calls await_biologix_job again.
MAX_AWAIT_WAIT_S = 120
AWAIT_POLL_INTERVAL_S = 5.0
MAX_TARGET_ATOMS = 15_000
MAX_TARGET_TEXT = 1_200
MAX_PSMILES_LENGTH = 512
MAX_EXTRACTION_LENGTH = 16_000
GUEST_CPU_ENV = {
    "BIOLOGIX_AI_OPENMM_PLATFORM": "CPU",
    "OPENMM_CPU_THREADS": "8",
    "OMP_NUM_THREADS": "8",
    "BIOLOGIX_AI_OPENMM_CANDIDATE_TIMEOUT_S": "1200",
    "BIOLOGIX_AI_COMPUTE_BACKEND": "local",
    "BIOLOGIX_DEFAULT_COMPUTE": "cpu",
    "BIOLOGIX_GUEST_WORKFLOW": "1",
}


def _run_guest_simulation(biologic_target: str, psmiles: str) -> dict[str, Any]:
    from biologix_ai.compute.openmm_job import OpenMMJobSpec, run_openmm_job_remote, target_for_spec
    from biologix_ai.run_paths import repo_root_from_package
    from biologix_ai.services.biologic_resolver import resolve_biologic_target

    with tempfile.TemporaryDirectory(prefix="biologix_guest_target_") as cache:
        target = resolve_biologic_target(biologic_target, repo_root_from_package(), cache_dir=Path(cache))
        if not target.fetch_ok or not target.pdb_path:
            return {"result": {"ok": False, "error": "The target structure could not be prepared."}}
        if not target.n_atoms or target.n_atoms > MAX_TARGET_ATOMS:
            return {"result": {"ok": False, "error": "This target exceeds the public CPU atom limit."}}

        spec = OpenMMJobSpec(psmiles=[psmiles], target_chains=",".join(target.chains))
        response = run_openmm_job_remote({**spec.to_dict(), **target_for_spec(target.pdb_path)})

    result = response["result"]
    outcomes = result.get("candidate_outcomes") or []
    if not result.get("ok") or not outcomes or outcomes[0].get("status") != "completed":
        return {"result": {"ok": False, "error": "OpenMM could not complete this CPU simulation."}}

    result.pop("structure_artifacts_dir", None)
    result["compute"] = "cpu"
    result["target"] = target.resolved_target
    return {"result": result, "files": response["files"]}


@app.function(
    image=image,
    env=GUEST_CPU_ENV,
    cpu=8.0,
    memory=16384,
    max_containers=2,
    startup_timeout=900,
    timeout=2700,
    volumes={"/app/runs": workflow_volume},
    single_use_containers=True,
)
def guest_cpu_worker(
    biologic_target: str,
    psmiles: str,
    *,
    mode: Literal["simulation", "literature", "discovery", "workflow"] = "simulation",
    polymer: str = "",
    extractions: dict[str, str] | None = None,
    step_arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if mode == "workflow":
        from biologix_ai.guest_workflow import execute_guest_step

        # Web gateway supplies an authenticated run ID and allowlisted tool name.
        result = execute_guest_step(biologic_target, psmiles, step_arguments or {})
        workflow_volume.commit()
        return result
    if mode == "literature":
        from biologix_ai.guest_discovery import guest_literature

        return {"result": guest_literature(biologic_target, polymer)}
    if mode == "discovery":
        from biologix_ai.guest_discovery import run_guest_discovery

        return run_guest_discovery(biologic_target, polymer, psmiles, extractions or {}, _run_guest_simulation)
    return _run_guest_simulation(biologic_target, psmiles)


async def _reserve_guest_slot(now: float) -> bool:
    hour = int(now // 3600)
    for slot in range(JOBS_PER_HOUR):
        if await quota.put.aio((hour, slot), True, skip_if_exists=True):
            return True
    return False


async def _guest_result(job: str) -> dict[str, Any]:
    from biologix_ai.guest_workflow_mcp import job_identity

    call_id, _ = job_identity(job)
    if not call_id:
        return {"status": "not_found"}
    try:
        response = await modal.FunctionCall.from_id(call_id).get.aio(timeout=0)
    except (modal.exception.NotFoundError, modal.exception.OutputExpiredError):
        return {"status": "not_found"}
    except TimeoutError:
        return {"status": "running"}
    except Exception:
        logging.exception("Guest simulation failed")
        return {"status": "failed", "error": "The CPU job failed before returning a result."}

    result = response["result"]
    if not result.get("ok"):
        return {"status": "failed", "error": result["error"]}
    return {"status": "completed", **response}


def _valid_target(target: str) -> bool:
    return bool(target and len(target) <= MAX_TARGET_TEXT)


def _valid_polymer_name(polymer: str) -> bool:
    return (
        0 < len(polymer) <= 120 and polymer.isprintable()
        and any(c.isalnum() for c in polymer) and not any(c in polymer for c in "/\\")
    )


def create_guest_http_app(origin: str):
    from biologix_ai.guest_workflow_mcp import GuestWorkflowMCP, job_identity
    from biologix_ai.session_export import sign_token, signing_available
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
    from starlette.requests import Request
    from starlette.responses import Response

    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
        raise ValueError("BIOLOGIX_GUEST_PUBLIC_ORIGIN must be the public HTTPS origin")
    if not os.environ.get("BIOLOGIX_DOWNLOAD_KEY", "").strip() or not signing_available():
        raise RuntimeError("A guest job signing key is required")

    server = FastMCP(
        "Biologix CPU discovery",
        instructions=("For full discovery, call begin_biologix_discovery first. Keep its signed run handle for every step. "
                      "Each result names protocol.next_required_tool. Poll running jobs with await_biologix_job; "
                      "export_session_outputs returns the report and structures. Ask before another iteration. Guest compute is CPU only."),
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[url.netloc], allowed_origins=[origin]
        ),
    )
    guest_auth = {"securitySchemes": [{"type": "noauth"}]}
    submits_work = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)

    async def spawn_step(run_id: str, name: str, arguments: dict[str, Any]):
        return await guest_cpu_worker.spawn.aio(run_id, name, mode="workflow", step_arguments=arguments)

    workflow = GuestWorkflowMCP(quota, spawn_step)

    async def poll(job: str) -> dict[str, Any]:
        result = await _guest_result(job)
        call_id, run_id = job_identity(job)
        if call_id and run_id and result["status"] != "running":
            await workflow.release(run_id, call_id)
        if result["status"] == "completed":
            if result.pop("files", {}):
                result["download_url"] = f"{origin}/downloads/{job}"
        elif result["status"] == "running":
            result["poll_after_seconds"] = 20
        return result

    @server.tool(meta=guest_auth, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    async def await_biologix_job(job_id: str, wait_s: int = 0) -> dict[str, Any]:
        """Check the current workflow step, waiting up to wait_s seconds for it to finish.

        Follow the result's next_required_tool once it does. A step that is still
        running after the wait comes back as "running": call this again.
        """
        # Honour the wait instead of returning at once: every step of a run costs the
        # client a round trip, and a 30-step campaign spent most of its calls polling.
        deadline = time.monotonic() + min(max(int(wait_s or 0), 0), MAX_AWAIT_WAIT_S)
        result = await poll(job_id)
        while result.get("status") == "running" and time.monotonic() < deadline:
            await asyncio.sleep(min(AWAIT_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
            result = await poll(job_id)
        call_id, run_id = job_identity(job_id)
        if not call_id or not run_id:
            return result
        run = sign_token(run_id, ttl_s=JOB_TTL_S)
        if result["status"] == "running":
            return {**result, "run": run, "job_id": job_id, "protocol": {
                "next_required_tool": "await_biologix_job", "next_arguments": {"job_id": job_id},
            }}
        if result["status"] != "completed":
            return {**result, "run": run}
        payload = result["result"]["workflow"]
        protocol = payload.get("protocol")
        if protocol and protocol.get("next_required_tool"):
            protocol.setdefault("next_arguments", {})["run"] = run
        return {"status": "completed", **payload, "run": run,
                **({"download_url": result["download_url"]} if "download_url" in result else {})}

    @server.tool(meta=guest_auth, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    async def biologix_runtime_status() -> dict[str, Any]:
        """Return public discovery limits and supported compute."""
        return {"compute": "cpu", "max_iterations": 2, "max_target_atoms": MAX_TARGET_ATOMS}

    async def submit(target: str, candidate: str, **kwargs: Any) -> dict[str, Any]:
        if not await _reserve_guest_slot(time.time()):
            return {"status": "busy", "error": "The public CPU hourly limit has been reached. Try again next hour."}
        call = await guest_cpu_worker.spawn.aio(target, candidate, **kwargs)
        return {"status": "running", "job": sign_token(call.object_id, ttl_s=JOB_TTL_S), "poll_after_seconds": 20}

    @server.tool(meta=guest_auth, annotations=submits_work)
    async def find_biologix_literature(biologic_target: str, polymer_topic: str = "polymer candidates") -> dict[str, Any]:
        """Find papers to guide polymer selection. Poll with get_simulation_result and use real citations."""
        target, topic = biologic_target.strip(), polymer_topic.strip()
        if not _valid_target(target) or not _valid_polymer_name(topic):
            return {"status": "rejected", "error": "Enter a biologic target and a short polymer topic."}
        return await submit(target, "", mode="literature", polymer=topic)

    @server.tool(meta=guest_auth, annotations=submits_work)
    async def run_biologix_discovery(
        biologic_target: str, polymer_name: str, psmiles: str, reaction_extractions: str = ""
    ) -> dict[str, Any]:
        """Run literature, validation, ADMET, compliance, CPU OpenMM, retrosynthesis and reporting.

        Choose one polymer and its repeat-unit PSMILES. Supply supported synthesis reactions as a JSON
        object mapping a paper citation to reaction text with Reactants, Products and Conditions.
        Never invent reactions. Without evidence, the report will mark retrosynthesis as awaiting evidence.
        Poll with get_simulation_result, then share the downloadable report and structures.
        """
        target, polymer, candidate = biologic_target.strip(), polymer_name.strip(), psmiles.strip()
        if not _valid_target(target) or not _valid_polymer_name(polymer):
            return {"status": "rejected", "error": "Enter a biologic target and a short polymer name."}
        if not candidate or len(candidate) > MAX_PSMILES_LENGTH:
            return {"status": "rejected", "error": "Enter one polymer PSMILES of at most 512 characters."}
        try:
            if len(reaction_extractions) > MAX_EXTRACTION_LENGTH:
                raise ValueError
            evidence = json.loads(reaction_extractions) if reaction_extractions.strip() else {}
            if not isinstance(evidence, dict) or len(evidence) > 8 or any(
                not citation.strip() or not isinstance(reaction, str) or not reaction.strip()
                for citation, reaction in evidence.items()
            ):
                raise ValueError
        except ValueError:
            return {"status": "rejected", "error": "Supply up to eight citations and reaction texts as one JSON object."}
        return await submit(target, candidate, mode="discovery", polymer=polymer, extractions=evidence)

    @server.tool(meta=guest_auth, annotations=submits_work)
    async def simulate_biologic(
        biologic_target: str, psmiles: str, compute: Literal["cpu"] = "cpu"
    ) -> dict[str, Any]:
        """Start one CPU simulation for a biologic name or structure ID and a single polymer PSMILES."""
        if compute != "cpu":
            return {"status": "rejected", "error": "Guest simulations are CPU only."}
        target, candidate = biologic_target.strip(), psmiles.strip()
        if not _valid_target(target):
            return {"status": "rejected", "error": "Enter a biologic name, PDB ID, or UniProt accession."}
        if not candidate or len(candidate) > MAX_PSMILES_LENGTH:
            return {"status": "rejected", "error": "Enter one polymer PSMILES of at most 512 characters."}
        return await submit(target, candidate)

    @server.tool(meta=guest_auth, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
    async def get_simulation_result(job: str) -> dict[str, Any]:
        """Check a literature, simulation, or discovery job. Simulations and discovery reports include files when available."""
        return await poll(job)

    @server.custom_route("/downloads/{job}", methods=["GET"])
    async def download(request: Request) -> Response:
        response = await _guest_result(request.path_params["job"])
        files = response.get("files")
        if not files:
            return Response(status_code=404)
        output = io.BytesIO()
        if set(files) == {"biologix-results.zip"}:
            data = files["biologix-results.zip"]
        else:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, content in files.items():
                    archive.writestr(name, content)
            data = output.getvalue()
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="biologix-results.zip"',
            "Cache-Control": "private, no-store",
        })

    workflow.install(server)
    return server.streamable_http_app()


@app.function(
    image=image,
    env={"BIOLOGIX_GUEST_PUBLIC_ORIGIN": os.environ.get("BIOLOGIX_GUEST_PUBLIC_ORIGIN", "")},
    secrets=[signing_secret],
    max_containers=1,
    memory=1024,
)
@modal.concurrent(max_inputs=8)
@modal.asgi_app()
def serve_guest():
    return create_guest_http_app(os.environ["BIOLOGIX_GUEST_PUBLIC_ORIGIN"].rstrip("/"))
