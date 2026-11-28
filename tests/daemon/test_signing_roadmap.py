from pathlib import Path


def test_signing_roadmap_documents_current_signing_boundary():
    text = (Path(__file__).resolve().parents[2] / "docs" / "signing" / "CODE_SIGNING_AND_RELEASES.md").read_text(
        encoding="utf-8"
    )

    assert "Smart App Control" in text
    assert "publicly trusted publisher identity" in text
    assert "not currently eligible" in text
    assert "Credential Provider" in text
    assert "do not disable smart app control" in text.lower()
