"""Per-candidate novelty evidence, saved during validation and read by the report.

``validate_psmiles`` already asks PubChem for the monomer behind a material name and
computes a Tanimoto similarity against the capped repeat unit. That evidence only
reached the agent, so the report could not say whether a candidate's monomer is a
known compound. This module persists it under ``<session>/novelty/`` and renders
one line per candidate.

A PubChem miss is not proof of novelty: the lookup strips a ``poly`` prefix and
searches by name, so an unnamed or oddly named monomer misses even when it is known.
The wording below says what was searched and what came back, and never claims novelty.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

log = logging.getLogger(__name__)

FOLDER = "novelty"
_MAX_RECORDS = 400


def _slug(psmiles: str) -> str:
    return hashlib.sha256(psmiles.strip().encode("utf-8")).hexdigest()[:16]


def save(session_dir: Optional[Path], psmiles: str, material_name: str, lookup: Mapping[str, Any]) -> Optional[Path]:
    """Record one candidate's PubChem evidence. Returns the path, or None when not saved.

    Never raises: a failure here must not lose a validation result. It does log,
    because an earlier version swallowed the error silently and the missing records
    could not be diagnosed from the server's output at all.
    """
    if session_dir is None:
        log.warning("novelty: no session directory, so %s was not recorded", psmiles[:60])
        return None
    if not str(psmiles).strip():
        return None
    folder = Path(session_dir) / FOLDER
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in folder.glob("*.json")) >= _MAX_RECORDS:
            return None
        payload = {
            "psmiles": str(psmiles).strip(),
            "material_name": str(material_name or "").strip(),
            "monomer_name": lookup.get("monomer_name"),
            "found": bool(lookup.get("ok")) and bool(lookup.get("pubchem_smiles")),
            "pubchem_smiles": lookup.get("pubchem_smiles"),
            "similarity": lookup.get("similarity"),
            "error": lookup.get("error"),
        }
        path = folder / f"{_slug(psmiles)}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path
    except (OSError, TypeError, ValueError) as exc:
        log.warning("novelty: could not record %s under %s: %s", psmiles[:60], folder, exc)
        return None


def load_all(session_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Every saved record, keyed by PSMILES."""
    folder = Path(session_dir) / FOLDER
    if not folder.is_dir():
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for path in sorted(folder.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("psmiles"):
            out[record["psmiles"]] = record
    return out


def describe(record: Optional[Mapping[str, Any]]) -> str:
    """One report line about a candidate's monomer, or "" when there is nothing to say."""
    if not record:
        return ""
    monomer = str(record.get("monomer_name") or "").strip()
    searched = f"searched PubChem for “{monomer}”" if monomer else "searched PubChem by monomer name"
    if record.get("found"):
        similarity = record.get("similarity")
        if isinstance(similarity, (int, float)):
            return (
                f"Monomer found in PubChem ({searched}); Tanimoto similarity to this repeat "
                f"unit {float(similarity):.2f}."
            )
        return f"Monomer found in PubChem ({searched})."
    if record.get("error"):
        return f"PubChem lookup did not complete ({record['error']}); novelty unchecked."
    return (
        f"No PubChem match ({searched}). The lookup searches by name, so this is not "
        "evidence of novelty on its own."
    )
