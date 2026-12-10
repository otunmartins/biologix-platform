"""One bounded guest discovery campaign, using the existing scientific services."""

from __future__ import annotations

import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Callable


def guest_literature(biologic_target: str, polymer_name: str) -> dict[str, Any]:
    from biologix_ai.literature.literature_scholar_only import run_scholar_mine

    evidence = run_scholar_mine(
        base_query=f"{biologic_target} {polymer_name} polymer excipient formulation stability",
        iteration=1,
        max_papers_per_query=5,
        max_total_papers=8,
        num_candidates=5,
    )
    return {"ok": True, **evidence}


def _retrosynthesis(
    session: Path, biologic: str, polymer: str, psmiles: str, extractions: dict[str, str]
) -> dict[str, Any]:
    from biologix_ai.retrosynthesis.models import RetrosynthesisConstraints, RetrosynthesisRequest
    from biologix_ai.retrosynthesis.retro_adapter import write_llm_res
    from biologix_ai.services.retrosynthesis_service import plan_retrosynthesis
    from biologix_ai.services.toxicity_service import screen_monomers_batch

    if not extractions:
        return {"status": "needs_evidence", "routes": [], "monomer_admet": [],
                "message": "Supply cited reaction extractions to run the polymer route planner."}
    try:
        write_llm_res(session, polymer, extractions, target_psmiles=psmiles)
    except ValueError:
        return {"status": "invalid_evidence", "routes": [], "monomer_admet": [],
                "message": "The extracted reactions must include the named polymer as a product."}

    plan = plan_retrosynthesis(RetrosynthesisRequest(
        target=psmiles, biologic_target=biologic, session_dir=str(session),
        constraints=RetrosynthesisConstraints(max_routes=2),
    ))
    monomers = list(dict.fromkeys(
        molecule.smiles for route in plan.polymer_routes for molecule in route.monomers if molecule.smiles
    ))[:12]
    return {
        "status": "routes_found" if plan.polymer_routes else "no_route_found",
        "routes": [route.model_dump(mode="json") for route in plan.polymer_routes],
        "monomer_admet": [item.model_dump(mode="json") for item in screen_monomers_batch(monomers)] if monomers else [],
        "sources": list(extractions),
        "provenance": plan.metadata.get("route_provenance", "none"),
        "warnings": plan.warnings,
        "errors": plan.errors,
    }


def _label(text: str) -> str:
    """Keep user-supplied labels literal in the generated Markdown and PDF."""
    return re.sub(r"[^\w .(),:+-]", " ", text).strip()


def run_guest_discovery(
    biologic: str,
    polymer: str,
    psmiles: str,
    extractions: dict[str, str],
    simulate: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any]:
    from biologix_ai.material_mappings import repeat_unit_screen_smiles
    from biologix_ai.report.pdf_render import render_markdown_to_pdf
    from biologix_ai.services.compliance_service import check_excipient_compliance
    from biologix_ai.services.psmiles_service import validate_psmiles
    from biologix_ai.services.toxicity_service import screen_monomer

    validation = validate_psmiles(psmiles)
    if not validation.get("valid"):
        return {"result": {"ok": False, "error": "The candidate polymer PSMILES did not validate."}}

    literature = guest_literature(biologic, polymer)
    proxy = repeat_unit_screen_smiles(psmiles)
    admet = screen_monomer(proxy).model_dump(mode="json")
    compliance = check_excipient_compliance(psmiles).to_dict()
    simulation = simulate(biologic, psmiles)
    physics = simulation["result"]

    with tempfile.TemporaryDirectory(prefix="biologix_guest_discovery_") as workspace:
        session = Path(workspace)
        try:
            retro = _retrosynthesis(session, biologic, polymer, psmiles, extractions)
        except Exception:
            logging.exception("Guest retrosynthesis failed")
            retro = {"status": "failed", "routes": [], "monomer_admet": [],
                     "message": "The route planner failed before returning a result."}

        gaps = []
        papers = literature.get("papers_analyzed", 0)
        if not papers:
            gaps.append("Literature search returned no papers.")
        if not (admet.get("admet") or {}).get("available"):
            gaps.append("ADMET predictions were unavailable for the capped repeat-unit proxy.")
        if not physics.get("ok"):
            gaps.append(physics["error"])
        if retro["status"] != "routes_found":
            gaps.append(retro.get("message", "Retrosynthesis did not produce a route."))

        result = {
            "ok": True,
            "workflow_status": "completed_with_gaps" if gaps else "completed",
            "biologic_target": biologic,
            "polymer": polymer,
            "psmiles": psmiles,
            "literature_papers": papers,
            "compliance_status": compliance.get("overall_status"),
            "openmm": physics,
            "retrosynthesis_status": retro["status"],
            "routes_found": len(retro["routes"]),
            "gaps": gaps,
        }
        energy = (physics.get("candidate_outcomes") or [{}])[0].get("interaction_energy_kj_mol")
        report = "\n".join([
            "# Biologix discovery report", "",
            f"Target: {_label(biologic)}", "", f"Candidate: {_label(polymer)}", "",
            "## Results", "", f"- Literature records retrieved: {papers}",
            "- Polymer repeat-unit notation validated",
            f"- Excipient compliance status: {_label(str(compliance.get('overall_status') or 'unknown'))}",
            f"- CPU OpenMM interaction energy: {energy} kJ/mol" if energy is not None else "- CPU OpenMM: no completed energy",
            f"- Retrosynthesis routes found: {len(retro['routes'])}",
            f"- Route monomers screened: {len(retro['monomer_admet'])}", "",
            "ADMET screens a small-molecule proxy for the repeat unit. Detailed evidence, predictions, routes, and structures are in this archive.",
            *(["", "## Gaps", "", *(f"- {_label(gap)}" for gap in gaps)] if gaps else []),
        ]) + "\n"
        pdf = session / "SUMMARY_REPORT.pdf"
        render_markdown_to_pdf(report, pdf, session)

        details = {**result, "literature": literature, "validation": validation,
                   "repeat_unit_admet": admet, "compliance": compliance, "retrosynthesis": retro}
        files = {
            "SUMMARY_REPORT.md": report.encode("utf-8"),
            "SUMMARY_REPORT.pdf": pdf.read_bytes(),
            "discovery.json": json.dumps(details, indent=2, default=str).encode("utf-8"),
            **simulation.get("files", {}),
        }
    return {"result": result, "files": files}
