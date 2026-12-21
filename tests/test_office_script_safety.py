"""Destructive and network-facing paths in the vendored Office scripts."""

import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parent.parent / "web" / "skills"
SHARED_SCRIPTS = SKILLS / "_scripts"
if str(SHARED_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SHARED_SCRIPTS))

from office import soffice  # noqa: E402


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, SKILLS / relative)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


clean = _load("ppt_clean", "ppt/scripts/clean.py")
accept = _load("docx_accept_changes", "docx/scripts/accept_changes.py")
comment = _load("docx_comment", "docx/scripts/comment.py")

REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"


def _deck(tmp_path, listed, resolved, on_disk, prefix="p"):
    ppt = tmp_path / "ppt"
    (ppt / "_rels").mkdir(parents=True)
    (ppt / "slides" / "_rels").mkdir(parents=True)
    ids = "".join(f'<{prefix}:sldId\n   r:id="{rid}" id="{256 + i}"/>' for i, rid in enumerate(listed))
    (ppt / "presentation.xml").write_text(
        f'<?xml version="1.0"?><{prefix}:presentation xmlns:{prefix}="{P_NS}" xmlns:r="{REL}">'
        f"<{prefix}:sldIdLst>{ids}</{prefix}:sldIdLst></{prefix}:presentation>",
        encoding="utf-8",
    )
    rels = "".join(
        f'<Relationship Id="{rid}" Type="{REL}/slide" Target="slides/{name}"/>' for rid, name in resolved.items()
    )
    (ppt / "_rels" / "presentation.xml.rels").write_text(
        f'<?xml version="1.0"?><Relationships xmlns="{PKG_REL}">{rels}</Relationships>', encoding="utf-8"
    )
    for name in on_disk:
        (ppt / "slides" / name).write_text("<slide/>", encoding="utf-8")
    return tmp_path


def _slides(tmp_path):
    return sorted(p.name for p in (tmp_path / "ppt" / "slides").glob("slide*.xml"))


def test_clean_refuses_when_one_listed_slide_does_not_resolve(tmp_path):
    deck = _deck(
        tmp_path,
        listed=["rId2", "rId3"],
        resolved={"rId2": "slide1.xml"},
        on_disk=["slide1.xml", "slide2.xml", "slide3.xml"],
    )

    with pytest.raises(clean.RefusedToClean, match="rId3"):
        clean.clean_unused_files(deck)

    assert _slides(deck) == ["slide1.xml", "slide2.xml", "slide3.xml"]


def test_clean_removes_only_unlisted_slides_when_every_listed_slide_resolves(tmp_path):
    deck = _deck(
        tmp_path,
        listed=["rId2", "rId3"],
        resolved={"rId2": "slide1.xml", "rId3": "slide3.xml", "rId9": "slide2.xml"},
        on_disk=["slide1.xml", "slide2.xml", "slide3.xml"],
    )

    removed = clean.remove_orphaned_slides(deck)

    assert {r.replace("\\", "/") for r in removed} == {"ppt/slides/slide2.xml"}
    assert _slides(deck) == ["slide1.xml", "slide3.xml"]


def test_clean_reads_the_slide_list_as_xml_not_text(tmp_path):
    deck = _deck(
        tmp_path,
        listed=["rId2", "rId3"],
        resolved={"rId2": "slide1.xml", "rId3": "slide2.xml", "rId9": "slide3.xml"},
        on_disk=["slide1.xml", "slide2.xml", "slide3.xml"],
        prefix="pres",
    )

    clean.remove_orphaned_slides(deck)

    assert _slides(deck) == ["slide1.xml", "slide2.xml"]


def test_accept_changes_does_not_claim_success_when_libreoffice_times_out(monkeypatch, tmp_path):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("soffice", 30)

    monkeypatch.setattr(accept, "run_basic_macro", slow)
    source = tmp_path / "in.docx"
    source.write_bytes(b"docx")

    result, message = accept.accept_changes(str(source), str(tmp_path / "out.docx"))

    assert result is None
    assert message.startswith("Error")
    assert "Successfully" not in message
    assert "timed out" in message


def _rels(*entries):
    body = "".join(f"<Relationship {attrs}/>" for attrs in entries)
    return f'<?xml version="1.0"?><Relationships xmlns="{PKG_REL}">{body}</Relationships>'.encode()


def test_cut_outside_links_keeps_hyperlinks_and_cuts_resources():
    cut = soffice._cut_outside_links(
        _rels(
            f'Id="rId1" Type="{REL}/hyperlink" Target="https://example.com/page" TargetMode="External"',
            f'Id="rId2" Type="{REL}/hyperlink" Target="mailto:a@example.com" TargetMode="External"',
            f'Id="rId3" Type="{REL}/image" Target="https://169.254.169.254/x.png" TargetMode="External"',
            f'Id="rId4" Type="{REL}/oleObject" Target="http://intranet.local/o" TargetMode="External"',
            f'Id="rId5" Type="{REL}/attachedTemplate" Target="https://example.com/t.dotm" TargetMode="External"',
            f'Id="rId6" Type="{REL}/hyperlink" Target="file:///C:/secret" TargetMode="External"',
            f'Id="rId7" Type="{REL}/slide" Target="slides/slide1.xml"',
        )
    ).decode()

    assert 'Target="https://example.com/page"' in cut
    assert 'Target="mailto:a@example.com"' in cut
    assert 'Target="slides/slide1.xml"' in cut
    for fetched in ("169.254.169.254", "intranet.local", "t.dotm", "file:///"):
        assert fetched not in cut
    assert cut.count("about:blank") == 4


def test_cut_outside_links_leaves_a_clean_part_alone():
    rels = _rels(f'Id="rId1" Type="{REL}/hyperlink" Target="https://example.com" TargetMode="External"')

    assert soffice._cut_outside_links(rels) is None


def test_rendering_copy_has_no_external_resource_relationships(tmp_path):
    source = tmp_path / "deck.pptx"
    with zipfile.ZipFile(source, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            _rels(
                f'Id="rId1" Type="{REL}/image" Target="http://attacker.example/pixel.png" TargetMode="External"',
                f'Id="rId2" Type="{REL}/hyperlink" Target="https://example.com" TargetMode="External"',
            ),
        )

    copy = Path(soffice._without_outside_links(str(source), tmp_path / "copy"))

    with zipfile.ZipFile(copy) as zf:
        rels = zf.read("ppt/slides/_rels/slide1.xml.rels").decode()
    assert copy != source
    assert "attacker.example" not in rels
    assert "https://example.com" in rels
    with zipfile.ZipFile(source) as zf:
        assert "attacker.example" in zf.read("ppt/slides/_rels/slide1.xml.rels").decode()


def _unpacked_docx(tmp_path):
    (tmp_path / "word").mkdir(parents=True)
    return tmp_path


def test_add_comment_rejects_the_old_argument_order(tmp_path):
    docx = _unpacked_docx(tmp_path)

    with pytest.raises(TypeError):
        comment.add_comment(docx, 0, "Old style text")
    with pytest.raises(TypeError):
        comment.add_comment(docx, "7", "Old style text")

    assert not (docx / "word" / "comments.xml").exists()


def test_comment_cli_rejects_the_old_positional_order_without_writing(tmp_path):
    docx = _unpacked_docx(tmp_path)

    run = subprocess.run(
        [sys.executable, str(SKILLS / "docx" / "scripts" / "comment.py"), str(docx), "0", "Old style text"],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert run.returncode != 0
    assert not (docx / "word" / "comments.xml").exists()
