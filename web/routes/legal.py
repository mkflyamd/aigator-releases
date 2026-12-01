"""Legal documents shipped inside the desktop build.

The five documents are copied to ``legal/`` next to the backend in packaged builds
(``shell/package.json`` -> ``build.extraResources``). In a development checkout they
are read from the repository root. The route serves one fixed allow-list by name;
it never joins caller input into a path, so traversal is not possible.

The Terms of Use and Privacy Policy are accepted on the Windows installer page, so
there is no in-app acknowledgement endpoint.
"""

import os
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

router = APIRouter()

# Only these five names are served. THIRD_PARTY_NOTICES.txt is shipped separately
# at the resources root and is referenced from NOTICE.
LEGAL_DOCS: dict[str, str] = {
    "TERMS.md": "text/markdown; charset=utf-8",
    "PRIVACY.md": "text/markdown; charset=utf-8",
    "TRADEMARKS.md": "text/markdown; charset=utf-8",
    "NOTICE": "text/plain; charset=utf-8",
    "LICENSE": "text/plain; charset=utf-8",
}


def _legal_dir() -> Path:
    """Directory holding the five documents, for a packaged app or a checkout."""
    override = os.environ.get("AIGATOR_LEGAL_DIR")
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        # Packaged: <resources>/backend/aigator-backend[.exe]; docs in <resources>/legal.
        exe_dir = Path(sys.executable).resolve().parent
        candidate = exe_dir.parent / "legal"
        if candidate.is_dir():
            return candidate
    # web/routes/legal.py -> web/routes -> web -> repository root
    return Path(__file__).resolve().parents[2]


def _read_legal_doc(name: str) -> Path:
    if name not in LEGAL_DOCS:
        raise HTTPException(status_code=404, detail="Not found")
    path = _legal_dir() / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return path


@router.get("/api/legal/{name}")
async def get_legal_doc(name: str):
    """Return one of the packaged legal documents as text. No CSRF: this is a GET."""
    path = _read_legal_doc(name)
    return PlainTextResponse(
        path.read_text(encoding="utf-8"),
        media_type=LEGAL_DOCS[name],
        headers={"X-Content-Type-Options": "nosniff"},
    )
