from types import SimpleNamespace

import numpy as np

from diagnostic_common import enhance_frame, posture_label, select_primary_face


def test_posture_label_normalizes_human_descriptions():
    assert posture_label(None) == "unspecified"
    assert posture_label("") == "unspecified"
    assert posture_label(" leaning back / away ") == "leaning-back-away"


def test_select_primary_face_prefers_centered_foreground_face():
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    tiny_high_confidence = SimpleNamespace(bbox=[12, 20, 62, 70], det_score=0.99)
    centered_user = SimpleNamespace(bbox=[180, 100, 460, 420], det_score=0.82)

    selected = select_primary_face(frame, [tiny_high_confidence, centered_user])

    assert selected is centered_user


def test_select_primary_face_rejects_invalid_boxes():
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    invalid = SimpleNamespace(bbox=[10, 10, 10, 50], det_score=0.99)

    assert select_primary_face(frame, [invalid]) is None


def test_enhance_frame_returns_frame_shape_and_dtype():
    frame = np.full((32, 32, 3), 20, dtype=np.uint8)

    enhanced = enhance_frame(frame)

    assert enhanced.shape == frame.shape
    assert enhanced.dtype == frame.dtype


def test_load_embeddings_array_loads_plaintext_and_dpapi(tmp_path, monkeypatch):
    import io
    import sys
    import pytest
    from types import SimpleNamespace
    from diagnostic_common import load_embeddings_array

    arr = np.random.randn(5, 512).astype(np.float32)
    plain_path = tmp_path / "plain.npy"
    np.save(plain_path, arr)

    # Strict default: plaintext gallery must fail closed when DPAPI decryption fails.
    with pytest.raises(ValueError, match="Refusing to load unencrypted"):
        load_embeddings_array(plain_path)

    # Explicit opt-in permits legacy plaintext diagnostics.
    loaded_plain = load_embeddings_array(plain_path, allow_plaintext=True)
    np.testing.assert_allclose(loaded_plain, arr, rtol=1e-5)

    # Encrypted DPAPI payload loads cleanly under default allow_plaintext=False.
    buf = io.BytesIO()
    np.save(buf, arr, allow_pickle=False)
    monkeypatch.setitem(
        sys.modules,
        "win32crypt",
        SimpleNamespace(
            CryptUnprotectData=lambda data, *_args: ("emb", data[6:])
            if data.startswith(b"DPAPI:")
            else (_ for _ in ()).throw(ValueError("not dpapi"))
        ),
    )
    enc_path = tmp_path / "enc.npy"
    enc_path.write_bytes(b"DPAPI:" + buf.getvalue())
    loaded_enc = load_embeddings_array(enc_path)
    np.testing.assert_allclose(loaded_enc, arr, rtol=1e-5)


def test_load_enrollment_metadata_reads_legacy_plaintext_and_dpapi(tmp_path, monkeypatch):
    import json
    import sys
    import pytest
    from diagnostic_common import load_enrollment_metadata

    expected = {"profile": "robust", "selected_count": 12}
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps(expected), encoding="utf-8")
    assert load_enrollment_metadata(legacy_path) == expected

    def unprotect(data, *_args):
        if not data.startswith(b"DPAPI:"):
            raise ValueError("not DPAPI")
        return "metadata", data[6:]

    monkeypatch.setitem(sys.modules, "win32crypt", SimpleNamespace(CryptUnprotectData=unprotect))
    with pytest.raises(ValueError, match="Refusing to load unencrypted"):
        load_enrollment_metadata(legacy_path, allow_plaintext=False)

    encrypted_path = tmp_path / "encrypted.json"
    encrypted_path.write_bytes(b"DPAPI:" + json.dumps(expected).encode("utf-8"))

    assert load_enrollment_metadata(encrypted_path) == expected
    assert load_enrollment_metadata(encrypted_path, allow_plaintext=False) == expected


def test_resolve_resource_dir_finds_existing_repo_models():
    from diagnostic_common import resolve_resource_dir
    models_dir = resolve_resource_dir("models")
    assert models_dir.exists()
