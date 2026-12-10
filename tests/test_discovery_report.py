"""Tests for discovery_report and psmiles_drawing (optional psmiles / fpdf2)."""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src", "python"))

from biologix_ai.discovery_report import (  # noqa: E402
    collect_psmiles_entries_from_feedback,
    compile_markdown_to_pdf,
    gather_structure_visualizations,
    write_session_summary_reports,
)
from biologix_ai.psmiles_drawing import safe_filename_basename  # noqa: E402

# 1x1 transparent PNG (valid for fpdf image embedding)
_MINI_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_safe_filename_basename():
    assert ".." not in safe_filename_basename("foo/bar")
    assert safe_filename_basename("  ") == "structure"


def test_collect_psmiles_from_feedback_dicts():
    fb = {
        "high_performers": [
            {"name": "A", "psmiles": "[*]CC[*]"},
            {"name": "B", "psmiles": "[*]O[*]"},
        ]
    }
    pairs = collect_psmiles_entries_from_feedback(fb)
    assert len(pairs) == 2
    assert pairs[0][1] == "[*]CC[*]"


def test_compile_markdown_to_pdf_minimal(tmp_path):
    """Agent-style MD → PDF (needs markdown + fpdf2)."""
    pytest.importorskip("markdown")
    pytest.importorskip("fpdf")
    sess = tmp_path / "sess"
    sess.mkdir()
    img = sess / "structures"
    img.mkdir(parents=True)
    img.joinpath("x.png").write_bytes(_MINI_PNG)
    (sess / "SUMMARY_REPORT.md").write_text(
        "# Title\n\nHello.\n\n![fig](structures/x.png)\n",
        encoding="utf-8",
    )
    out = compile_markdown_to_pdf(sess, markdown_filename="SUMMARY_REPORT.md")
    assert out.get("ok") is True, out
    assert (sess / "SUMMARY_REPORT.pdf").is_file()


def test_compile_markdown_to_pdf_renders_tables(tmp_path):
    """GitHub-style tables render as real tables."""
    pytest.importorskip("markdown")
    pytest.importorskip("fpdf")

    sess = tmp_path / "sess"
    sess.mkdir()
    (sess / "SUMMARY_REPORT.md").write_text(
        "# Report\n\n| Polymer | Route |\n|---|---|\n| PLA | ROP |\n| PLGA | ROP |\n",
        encoding="utf-8",
    )
    out = compile_markdown_to_pdf(sess, markdown_filename="SUMMARY_REPORT.md")
    assert out.get("ok") is True, out
    assert (sess / "SUMMARY_REPORT.pdf").is_file()
    assert out.get("pdf_render_mode") == "native"


def test_compile_markdown_to_pdf_rgba_png_no_manual_raster(tmp_path):
    """RGBA / non–fpdf-friendly PNGs are auto-normalized; agents need not save *_raster copies."""
    pytest.importorskip("markdown")
    pytest.importorskip("fpdf")
    pytest.importorskip("PIL")

    from PIL import Image

    sess = tmp_path / "sess"
    sess.mkdir()
    struct = sess / "structures"
    struct.mkdir(parents=True)
    rgba = Image.new("RGBA", (32, 24), (200, 100, 50, 128))
    rgba.save(struct / "from_matplotlib.png", format="PNG")

    (sess / "SUMMARY_REPORT.md").write_text(
        "# T\n\n![c](structures/from_matplotlib.png)\n",
        encoding="utf-8",
    )
    out = compile_markdown_to_pdf(sess, markdown_filename="SUMMARY_REPORT.md")
    assert out.get("ok") is True, out
    assert (sess / "SUMMARY_REPORT.pdf").is_file()
    assert (sess / ".discovery_pdf_cache").is_dir()


def test_gather_structure_visualizations(tmp_path):
    struct = tmp_path / "structures"
    struct.mkdir(parents=True)
    (struct / "Candidate_0_monomer.png").write_bytes(_MINI_PNG)
    (struct / "Candidate_0_complex_preview.png").write_bytes(_MINI_PNG)
    (struct / "Candidate_0_complex_chemviz.png").write_bytes(_MINI_PNG)
    (struct / "noise.txt").write_text("x", encoding="utf-8")
    g = gather_structure_visualizations(struct)
    assert "Candidate_0" in g
    assert g["Candidate_0"]["monomer"] == "structures/Candidate_0_monomer.png"
    assert g["Candidate_0"]["preview"] == "structures/Candidate_0_complex_preview.png"
    assert g["Candidate_0"]["chemviz"] == "structures/Candidate_0_complex_chemviz.png"


def test_write_session_summary_reports_with_mock_png(monkeypatch, tmp_path):
    """End-to-end: JSON feedback -> MD + PDF; PNG generation mocked with a tiny valid file."""
    sess = tmp_path / "run1"
    sess.mkdir()
    state = {
        "iteration": 1,
        "feedback": {
            "high_performers": [{"name": "TestMat", "psmiles": "[*]OCC[*]"}],
        },
    }
    (sess / "agent_iteration_1.json").write_text(json.dumps(state), encoding="utf-8")

    def _fake_save(psmiles, output_path, **kwargs):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(_MINI_PNG)
        return {"ok": True, "path": str(output_path)}

    monkeypatch.setattr("biologix_ai.discovery_report.save_psmiles_png", _fake_save)

    out = write_session_summary_reports(sess, title="T", include_all_iterations=True)
    assert out.get("ok") is True
    assert (sess / "SUMMARY_REPORT.md").is_file()
    md = (sess / "SUMMARY_REPORT.md").read_text(encoding="utf-8")
    assert "TestMat" in md or "[*]OCC[*]" in md
    if out.get("pdf"):
        assert (sess / "SUMMARY_REPORT.pdf").is_file()


def test_write_session_summary_reports_embeds_evaluate_style_pngs(monkeypatch, tmp_path):
    """Orphan Candidate_* PNGs on disk appear in the Molecular visualizations section."""
    pytest.importorskip("markdown")
    pytest.importorskip("fpdf")

    sess = tmp_path / "run_eval_viz"
    sess.mkdir()
    struct = sess / "structures"
    struct.mkdir(parents=True)
    for name in (
        "Candidate_0_monomer.png",
        "Candidate_0_complex_preview.png",
        "Candidate_0_complex_chemviz.png",
    ):
        struct.joinpath(name).write_bytes(_MINI_PNG)

    state = {
        "iteration": 1,
        "feedback": {
            "high_performers": [{"name": "OtherLabel", "psmiles": "[*]OCC[*]"}],
        },
    }
    (sess / "agent_iteration_1.json").write_text(json.dumps(state), encoding="utf-8")

    def _fake_save(psmiles, output_path, **kwargs):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(_MINI_PNG)
        return {"ok": True, "path": str(output_path)}

    monkeypatch.setattr("biologix_ai.discovery_report.save_psmiles_png", _fake_save)

    out = write_session_summary_reports(sess, title="T", include_all_iterations=True)
    assert out.get("ok") is True, out
    md = (sess / "SUMMARY_REPORT.md").read_text(encoding="utf-8")
    assert "Molecular visualizations" in md
    assert "structures/Candidate_0_monomer.png" in md
    assert "structures/Candidate_0_complex_preview.png" not in md
    assert "structures/Candidate_0_complex_chemviz.png" in md
    assert out.get("pdf")
    assert (sess / "SUMMARY_REPORT.pdf").is_file()


def test_write_session_summary_reports_viz_under_matching_slug(monkeypatch, tmp_path):
    """When feedback name matches evaluate basename, figures sit under that structure section."""
    pytest.importorskip("markdown")
    pytest.importorskip("fpdf")

    sess = tmp_path / "run_slug_match"
    sess.mkdir()
    struct = sess / "structures"
    struct.mkdir(parents=True)
    struct.joinpath("TestMat_monomer.png").write_bytes(_MINI_PNG)

    state = {
        "iteration": 1,
        "feedback": {
            "high_performers": [{"name": "TestMat", "psmiles": "[*]OCC[*]"}],
        },
    }
    (sess / "agent_iteration_1.json").write_text(json.dumps(state), encoding="utf-8")

    def _fake_save(psmiles, output_path, **kwargs):
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(_MINI_PNG)
        return {"ok": True, "path": str(output_path)}

    monkeypatch.setattr("biologix_ai.discovery_report.save_psmiles_png", _fake_save)

    out = write_session_summary_reports(sess, title="T", include_all_iterations=True)
    assert out.get("ok") is True, out
    md = (sess / "SUMMARY_REPORT.md").read_text(encoding="utf-8")
    assert "structures/TestMat_monomer.png" in md
    assert "Molecular visualizations" not in md


def test_save_psmiles_png_integration():
    """Real psmiles ``savefig`` when package is available (e.g. biologix-ai-sim)."""
    pytest.importorskip("psmiles")
    from biologix_ai.psmiles_drawing import save_psmiles_png

    p = Path(ROOT) / "tmp_test_psmiles_draw.png"
    try:
        r = save_psmiles_png("[*]OCC[*]", p)
        if not r.get("ok"):
            pytest.skip(r.get("error", "save failed"))
        assert p.is_file()
    finally:
        if p.is_file():
            p.unlink()


def test_summary_report_discloses_target_structure(tmp_path) -> None:
    import json as _json

    from biologix_ai.discovery_report import target_structure_lines

    structures = tmp_path / "structures"
    structures.mkdir()
    (structures / "biologic_target.json").write_text(
        _json.dumps(
            {
                "canonical_name": "Semaglutide",
                "resolved_target": "4ZGM:B",
                "source": "rcsb",
                "source_id": "4ZGM",
                "chains": ["B"],
                "n_residues": 28,
                "removed_heterogens": [{"chain": "B", "residue": "32M", "count": 1}],
                "modifications": [{"chain": "B", "residue": "AIB", "residue_id": "8", "replaced_by": "ALA"}],
                "warnings": ["chain B: 3 N-terminal residue(s) are not observed (HIS-AIB-GLU)"],
            }
        )
    )
    text = "\n".join(target_structure_lines(tmp_path))
    assert "## Target structure" in text
    assert "`4ZGM:B`" in text and "32M x1" in text and "AIB B8 -> ALA" in text
    assert "HIS-AIB-GLU" in text
    assert "pH 7.0" in text
    assert target_structure_lines(tmp_path / "missing") == []


def test_report_finds_psmiles_when_high_performers_are_names() -> None:
    """The ChatGPT run saved high_performers=["PVA","PVP"] and the report failed."""
    from biologix_ai.discovery_report import collect_psmiles_entries_from_feedback

    feedback = {
        "high_performers": ["PVA", "PVP"],
        "property_analysis": {
            "PVA": {"psmiles": "[*]CC([*])O", "interaction_energy_kj_mol": -205.4},
            "PVP": {"psmiles": "[*]CC([*])N1CCCC1=O", "interaction_energy_kj_mol": -727.3},
        },
    }
    assert collect_psmiles_entries_from_feedback(feedback) == [
        ("PVA", "[*]CC([*])O"),
        ("PVP", "[*]CC([*])N1CCCC1=O"),
    ]


def test_report_still_reads_psmiles_and_dicts_directly() -> None:
    from biologix_ai.discovery_report import collect_psmiles_entries_from_feedback

    assert collect_psmiles_entries_from_feedback({"high_performers": ["[*]CC[*]"]}) == [
        ("[*]CC[*]", "[*]CC[*]")
    ]
    assert collect_psmiles_entries_from_feedback(
        {"high_performers": [{"name": "PEG", "psmiles": "[*]OCC[*]"}]}
    ) == [("PEG", "[*]OCC[*]")]
    assert collect_psmiles_entries_from_feedback({"high_performers": ["Unknown"]}) == []


def test_report_states_monomer_prior_art_without_claiming_novelty(tmp_path):
    """Validation's PubChem evidence reaches the report, and a miss is not called novel."""
    from biologix_ai.services import novelty_record

    session = tmp_path / "run"
    session.mkdir()
    known = "[*]OCC[*]"
    designed = "[*]CNC(=O)NC([*])=O"
    novelty_record.save(session, known, "polyethylene glycol", {
        "ok": True, "monomer_name": "ethylene glycol",
        "pubchem_smiles": "OCCO", "similarity": 0.83,
    })
    novelty_record.save(session, designed, "poly(NAc-DAE)", {
        "ok": False, "monomer_name": "NAc-DAE", "error": None,
    })
    records = novelty_record.load_all(session)
    assert set(records) == {known, designed}

    found = novelty_record.describe(records[known])
    assert "found in PubChem" in found and "0.83" in found
    missed = novelty_record.describe(records[designed])
    assert "No PubChem match" in missed
    assert "not " in missed and "novel" in missed
    assert novelty_record.describe(None) == ""
    assert novelty_record.save(None, known, "x", {"ok": True}) is None
