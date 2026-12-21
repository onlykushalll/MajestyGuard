"""Read enrollment metadata without importing the camera or recognition stack."""
import json
from pathlib import Path

_CRYPTPROTECT_UI_FORBIDDEN = 0x1
RECOGNIZER_SHA256 = "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43"
_LEGACY_DESCRIPTION = "MajestyGuard biometric embeddings"
GALLERY_DESCRIPTION = f"{_LEGACY_DESCRIPTION};w600k_r50:{RECOGNIZER_SHA256}"
MAX_GALLERY_BYTES = 4 * 1024 * 1024


def compatible_gallery(description: str) -> bool:
    # Earlier installations used the same 512-dimensional recognizer without
    # a model tag. Never infer compatibility from vector width alone for new data.
    return description in (_LEGACY_DESCRIPTION, GALLERY_DESCRIPTION)


def load_enrollment_metadata(path: Path, *, allow_plaintext: bool = True) -> dict:
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_GALLERY_BYTES + 1)
    if len(raw) > MAX_GALLERY_BYTES:
        raise ValueError("Enrollment metadata is too large")
    try:
        import win32crypt

        decoded = win32crypt.CryptUnprotectData(raw, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN)[1]
    except Exception as exc:
        if not allow_plaintext:
            raise ValueError(
                f"Refusing to load unencrypted or unreadable enrollment metadata {path}: {exc}"
            ) from exc
        decoded = raw  # Legacy enrollment metadata was plain UTF-8 JSON.
    result = json.loads(decoded.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Enrollment metadata must contain a JSON object")
    return result
