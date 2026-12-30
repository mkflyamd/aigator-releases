"""validate.py without the OOXML XSD schemas: skip schema checks, keep the rest."""

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

docx = pytest.importorskip("docx")
pptx = pytest.importorskip("pptx")

OFFICE = Path(__file__).resolve().parent.parent / "web" / "skills" / "_scripts" / "office"
SKIPPED = "Skipped XSD schema validation"


def _validate(path):
    return subprocess.run(
        [sys.executable, str(OFFICE / "validate.py"), str(path)],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_schemas_are_not_bundled():
    assert not (OFFICE / "schemas").exists()


@pytest.mark.parametrize("kind", ["docx", "pptx"])
def test_validate_passes_and_says_schema_check_was_skipped(tmp_path, kind):
    path = tmp_path / f"doc.{kind}"
    (docx.Document() if kind == "docx" else pptx.Presentation()).save(path)

    result = _validate(path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert SKIPPED in result.stdout
    assert "Traceback" not in result.stderr


def test_other_checks_still_fail_a_broken_package_without_schemas(tmp_path):
    path = tmp_path / "doc.docx"
    docx.Document().save(path)
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr("word/extra.xml", "<root/>")

    result = _validate(path)

    assert result.returncode == 1
    assert "Unreferenced file" in result.stdout
    assert SKIPPED in result.stdout
