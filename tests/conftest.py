"""Root test suite configuration for MajestyGuard.

Guarantees ONNX and ONNXRuntime native C++ DLLs are initialized before any
PyQt6 DLL is loaded during test session collection, preventing Windows DLL
initialization conflict: `ImportError: DLL load failed while importing onnx_cpp2py_export`.
"""
import os
from tempfile import TemporaryDirectory

os.environ.setdefault("MG_AUDIT_LOG", "0")  # tests never write the real audit trail
# Some daemon modules resolve state paths at import, before fixtures run.
# Installer lifecycle tests are explicitly gated to a disposable user instead.
if os.environ.get("MG_TEST_INNO_LIFECYCLE") != "1" and os.environ.get("MG_TEST_SIGNED_UPGRADE") != "1":
    _test_profile = TemporaryDirectory(prefix="mg-test-profile-", ignore_cleanup_errors=True)
    os.environ["LOCALAPPDATA"] = _test_profile.name

try:
    import onnx
    import onnxruntime
except ImportError:
    pass
