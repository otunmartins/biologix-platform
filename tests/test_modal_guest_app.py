"""Exercise the public contract without a Modal account or GPU."""

import asyncio
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src" / "python"))

import pytest

import modal_guest_app as guest
from biologix_ai import guest_workflow_mcp as workflow_mcp


async def _no_staged_tools():
    return []


def test_guest_mcp_is_anonymous_cpu_only_and_uses_signed_handles(monkeypatch):
    origin = "https://guest.example.com"
    monkeypatch.setenv("BIOLOGIX_DOWNLOAD_KEY", "unit-test-key")
    monkeypatch.setattr(workflow_mcp, "_original_tools", _no_staged_tools)
    monkeypatch.setattr(guest, "JOBS_PER_HOUR", 3)
    reservations = set()
    submissions = []

    async def put(key, value, *, skip_if_exists):
        assert skip_if_exists
        if key in reservations:
            return False
        reservations.add(key)
        return True

    async def spawn(target, candidate, **kwargs):
        submissions.append((target, candidate, kwargs))
        return SimpleNamespace(object_id="fc-test")

    async def get(*, timeout):
        assert timeout == 0
        return {
            "result": {"ok": True, "compute": "cpu"},
            "files": {"structures/example.pdb": b"example"},
        }

    monkeypatch.setattr(guest, "quota", SimpleNamespace(put=SimpleNamespace(aio=put)))
    monkeypatch.setattr(guest, "guest_cpu_worker", SimpleNamespace(spawn=SimpleNamespace(aio=spawn)))
    monkeypatch.setattr(guest.modal, "FunctionCall", SimpleNamespace(
        from_id=lambda call_id: SimpleNamespace(get=SimpleNamespace(aio=get)),
    ))

    async def verify():
        app = guest.create_guest_http_app(origin)
        headers = {"Accept": "application/json, text/event-stream"}
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, headers=headers,
        ) as client:
            async def rpc(method, params):
                response = await client.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })
                response.raise_for_status()
                return response.json()["result"]

            async def call(name, **arguments):
                return await rpc("tools/call", {"name": name, "arguments": arguments})

            initialization = await rpc("initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "guest-test", "version": "1"},
            })
            assert initialization["serverInfo"]["name"] == "Biologix CPU discovery"
            tools = (await rpc("tools/list", {}))["tools"]
            assert {tool["name"] for tool in tools} == {
                "simulate_biologic", "get_simulation_result", "find_biologix_literature", "run_biologix_discovery",
                "await_biologix_job", "biologix_runtime_status",
            }
            assert all(tool["_meta"]["securitySchemes"] == [{"type": "noauth"}] for tool in tools)

            args = {"biologic_target": "insulin", "psmiles": "[*]OCC[*]"}
            assert (await call("simulate_biologic", **args, compute="gpu"))["isError"]
            assert not reservations and not submissions

            first = (await call("simulate_biologic", **args))["structuredContent"]
            assert first["status"] == "running"
            assert submissions == [("insulin", "[*]OCC[*]", {})]

            rejected = await call("run_biologix_discovery", **args, polymer_name="../guest")
            assert rejected["structuredContent"]["status"] == "rejected"
            rejected = await call("run_biologix_discovery", **args, polymer_name="PEG", reaction_extractions="[1]")
            assert rejected["structuredContent"]["status"] == "rejected"
            assert len(reservations) == 1

            await call("find_biologix_literature", biologic_target="insulin", polymer_topic="PEG")
            assert submissions[-1] == ("insulin", "", {"mode": "literature", "polymer": "PEG"})
            evidence = {"cited fixture": "Reaction evidence"}
            discovery = await call("run_biologix_discovery", **args, polymer_name="PEG", reaction_extractions=json.dumps(evidence))
            assert discovery["structuredContent"]["status"] == "running"
            assert submissions[-1] == ("insulin", "[*]OCC[*]", {
                "mode": "discovery", "polymer": "PEG", "extractions": evidence,
            })
            assert (await call("simulate_biologic", **args))["structuredContent"]["status"] == "busy"

            job = first["job"]
            forged = job + "0"
            assert (await call("get_simulation_result", job=forged))["structuredContent"]["status"] == "not_found"
            assert (await client.get(f"/downloads/{forged}")).status_code == 404

            completed = (await call("get_simulation_result", job=job))["structuredContent"]
            assert completed["status"] == "completed"
            assert completed["result"]["compute"] == "cpu"
            download = (await client.get(completed["download_url"])).raise_for_status()
            with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
                assert archive.read("structures/example.pdb") == b"example"

    asyncio.run(verify())


def test_guest_step_requires_signed_run_and_serializes_calls(monkeypatch):
    from mcp.types import Tool

    monkeypatch.setenv("BIOLOGIX_DOWNLOAD_KEY", "unit-test-key")
    entries = {}
    calls = []

    async def catalog():
        return [Tool(name=name, inputSchema={"type": "object", "properties": {"run": {"type": "string"}}})
                for name in ("begin_biologix_discovery", "mine_literature")]

    async def put(key, value, *, skip_if_exists=False):
        if skip_if_exists and key in entries:
            return False
        entries[key] = value
        return True

    async def get(key):
        return entries.get(key)

    async def pop(key, default):
        return entries.pop(key, default)

    async def spawn(run_id, name, args):
        calls.append((run_id, name, args))
        return SimpleNamespace(object_id=f"fc-{len(calls)}")

    monkeypatch.setattr(workflow_mcp, "_original_tools", catalog)
    quota = SimpleNamespace(put=SimpleNamespace(aio=put), get=SimpleNamespace(aio=get), pop=SimpleNamespace(aio=pop))

    async def verify():
        workflow = workflow_mcp.GuestWorkflowMCP(quota, spawn)
        a = await workflow.submit("begin_biologix_discovery", {})
        b = await workflow.submit("begin_biologix_discovery", {})
        assert a["run"] != b["run"]
        assert (await workflow.submit("mine_literature", {"run": a["run"] + "x"}))["status"] == "not_found"
        assert not (await workflow.submit("mine_literature", {"run": b["run"], "run_dir": "/app/runs/other"}))["ok"]
        busy = await workflow.submit("mine_literature", {"run": a["run"]})
        assert busy["job_id"] == a["job_id"] and len(calls) == 2
        call_id, run_id = workflow_mcp.job_identity(a["job_id"])
        await workflow.release(run_id, call_id)

        fresh = workflow_mcp.GuestWorkflowMCP(quota, spawn)
        resumed = await fresh.submit("mine_literature", {"run": a["run"]})
        assert resumed["status"] == "running" and len(calls) == 3
        assert calls[-1] == (run_id, "mine_literature", {})
        assert (await fresh.submit("mine_literature", {"run": b["run"]}))["job_id"] == b["job_id"]

    asyncio.run(verify())


def test_guest_steps_use_private_defaults_as_ceilings():
    from biologix_ai.guest_workflow import _tool_arguments

    literature = {"max_candidates": {}, "query": {}}
    assert "max_candidates" not in _tool_arguments("mine_literature", {"query": "x"}, literature, None)
    assert _tool_arguments("mine_literature", {"max_candidates": 40}, literature, None)["max_candidates"] == 15
    screen = {"max_candidates": {}, "psmiles_list": {}}
    assert _tool_arguments("screen_candidate_library", {"max_candidates": 30}, screen, None)["max_candidates"] == 30
    assert _tool_arguments("screen_candidate_library", {"max_candidates": 90}, screen, None)["max_candidates"] == 50
    retro = {"max_routes": {}, "max_pdfs": {}, "target": {}}
    capped = _tool_arguments("plan_retrosynthesis", {"max_routes": 9, "max_pdfs": 9}, retro, None)
    assert (capped["max_routes"], capped["max_pdfs"]) == (5, 5)
    md = {"max_workers": {}, "psmiles_list": {}, "compute": {}}
    assert _tool_arguments("openmm_evaluate_psmiles", {"max_workers": 4}, md, None)["max_workers"] == 1


def test_a_registered_precursor_carries_to_the_next_candidate(tmp_path):
    """Registering a commodity reagent once must cover the whole run, not one material."""
    from biologix_ai.retrosynthesis import precursor_registry as reg

    session = tmp_path / "run"
    first = session / "retrosynthesis" / "retro_workspace" / "poly_a"
    second = session / "retrosynthesis" / "retro_workspace" / "poly_b"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    assert reg.load_session_registered(first) == {}
    reg.add_session_registered(first, {"Ethanolamine": "NCCO"})

    shared = reg.session_registry_path(first)
    assert shared == reg.session_registry_path(second)
    assert reg.load_session_registered(second) == {"ethanolamine": "NCCO"}


def test_commodity_chemicals_are_in_the_bundled_precursor_database():
    """These blocked real routes until 2026-12-10; each is sold by the tonne."""
    from biologix_ai.retrosynthesis.precursor_registry import get_bundled_precursors

    bundled = get_bundled_precursors()
    for name in ("ethanolamine", "propionic acid", "diethanolamine", "urea"):
        assert name in bundled, f"{name} should be purchasable"


def test_every_bundled_precursor_smiles_parses():
    """Two entries carried Cyrillic homoglyphs, so they silently contributed nothing."""
    import json
    from pathlib import Path

    pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit import RDLogger

    RDLogger.DisableLog("rdApp.*")
    entries = json.loads(
        (Path(__file__).resolve().parents[1] / "data" / "retrosynthesis" / "precursors.json")
        .read_text(encoding="utf-8")
    )["entries"]
    bad = [e["name"] for e in entries if e.get("smiles") and Chem.MolFromSmiles(e["smiles"]) is None]
    assert bad == []
    non_ascii = [e["name"] for e in entries if any(ord(c) > 127 for c in e.get("smiles") or "")]
    assert non_ascii == []


def test_await_honours_wait_s_within_the_proxy_ceiling():
    from modal_guest_app import AWAIT_POLL_INTERVAL_S, MAX_AWAIT_WAIT_S

    assert 0 < AWAIT_POLL_INTERVAL_S <= MAX_AWAIT_WAIT_S
    # ChatGPT's proxy returned 504 at 240 s; stay well inside it.
    assert MAX_AWAIT_WAIT_S <= 180
