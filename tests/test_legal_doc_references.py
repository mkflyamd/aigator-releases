"""Every file TERMS.md and PRIVACY.md point to by name must exist in the repo or be a packaged artifact."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("TERMS.md", "PRIVACY.md")
FILE_REF = re.compile(r"`([A-Z][A-Z0-9_]*(?:\.(?:md|txt))?)`")


def _packaged_names() -> set[str]:
    build = json.loads((ROOT / "shell" / "package.json").read_text(encoding="utf-8"))["build"]
    return {Path(item["to"]).name for item in build.get("extraResources", []) if isinstance(item, dict)}


def test_named_files_exist_or_are_packaged():
    packaged = _packaged_names()
    missing = []
    for doc in DOCS:
        text = (ROOT / doc).read_text(encoding="utf-8")
        for name in sorted(set(FILE_REF.findall(text))):
            if not (ROOT / name).exists() and name not in packaged:
                missing.append(f"{doc}: {name}")
    assert not missing, missing


def test_third_party_notices_is_packaged_and_terms_use_exact_name():
    assert "THIRD_PARTY_NOTICES.txt" in _packaged_names()
    terms = (ROOT / "TERMS.md").read_text(encoding="utf-8")
    assert "THIRD_PARTY_NOTICES.txt" in terms
    assert not re.search(r"THIRD_PARTY_NOTICES(?!\.txt)", terms)
