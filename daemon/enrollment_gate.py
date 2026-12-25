"""Safety rails around replacing the enrolled face gallery.

Pure logic (numpy + stdlib; DPAPI is injected) so it is testable without Windows.

* Owner continuity: a new enrollment may only replace an existing gallery when the new
  face is recognisably the enrolled one. Without this, anyone at an unlocked desktop could
  press "Re-enroll" and make their own face the owner. Someone whose look changed a lot
  starts over through an explicit reset instead. The environment requests a
  reset; it cannot authorize one. The writer checks the Windows account.
* Backups: every enrollment keeps a DPAPI-protected copy of what it replaced. They are
  pruned (old faces must not pile up on disk) and the newest *valid* one can bring back a
  gallery that has become unreadable.
* Result file: a tiny non-biometric ``enroll_result.json`` so the Control Center can say
  what happened without ever seeing biometric data.
"""
from __future__ import annotations

import io
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

import numpy as np

try:
    from .enrollment_metadata import MAX_GALLERY_BYTES, compatible_gallery, load_enrollment_metadata
except ImportError:
    from enrollment_metadata import MAX_GALLERY_BYTES, compatible_gallery, load_enrollment_metadata

CONTINUITY_ENV = "MG_ENROLL_CONTINUITY"
RESULT_FILE = "enroll_result.json"

# Cosine similarity thresholds for InsightFace buffalo_l / w600k_r50 embeddings: impostors sit
# well below ~0.30, the same person across lighting/pose/glasses changes stays above ~0.45.
MEDIAN_BEST_MIN = 0.45
PER_TEMPLATE_MIN = 0.35
FRACTION_MIN = 0.70
KEEP_BACKUPS = 2
EXPECTED_EMBEDDING_DIM = 512


def refusal(reason: str) -> tuple[str, str]:
    if reason == "different_person":
        return "rejected_different_person", "The new face did not match the stored profile. Nothing was replaced."
    if reason == "reset_not_authorized":
        return "reset_not_authorized", "Windows did not confirm this account. Nothing was replaced."
    if reason == "profile_changed":
        return "failed", "The saved profile changed during setup. Close setup and start again."
    if reason == "approval_expired":
        return "failed", "Reset approval expired. Start over again to confirm your account."
    if reason == "existing_unreadable":
        return "existing_unreadable", "The previous profile could not be read. Use Start over to recover it."
    return "failed", "The new profile could not be validated. Nothing was replaced."

Unprotect = Callable[[bytes], bytes]

_RESET_DECISION: Optional[bool] = None
_RESET_STARTED = 0.0
_RESET_TARGET = None
# One guided scan (240s), model startup, fresh views and the final review.
RESET_WINDOW_SECONDS = 360


def authorize_reset_once() -> bool:
    """Ask Windows once per process: is the person at the keyboard this account's owner?

    Cached, so the writer can ask before the scan starts and check_continuity later reuses the
    answer instead of interrupting the person with a second prompt after minutes of capturing.
    """
    global _RESET_DECISION, _RESET_STARTED
    if _RESET_DECISION is None:
        try:
            from enroll_reauth import verify_windows_password

            _RESET_DECISION = bool(verify_windows_password())
            _RESET_STARTED = time.monotonic()
        except Exception:
            _RESET_DECISION = False
    if _RESET_DECISION and not 0 <= time.monotonic() - _RESET_STARTED < RESET_WINDOW_SECONDS:
        # Expiry is final. Do not open another credential dialog on a worker thread.
        _RESET_DECISION = False
    return _RESET_DECISION


def leftovers_exist(gallery_path: Path) -> bool:
    """Is there any trace of an earlier profile (backups, metadata, the legacy store)?"""
    gallery_path = Path(gallery_path)
    return bool(list_backups(gallery_path)
                or gallery_path.with_name(gallery_path.stem + "_meta.json").exists()
                or gallery_path.with_name("biometric.mgd").exists())


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str            # "first_enrollment" | "existing_unreadable" | "continuity_ok" |
    #                        "continuity_waived" | "different_person" | "invalid_new_gallery"
    median_best: float = 0.0
    fraction: float = 0.0


def continuity_required(env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(CONTINUITY_ENV, "1")).strip() != "0"


def _profile_revision(path: Path) -> tuple:
    """Detect concurrent replacement, including deletion before the final check."""
    path = Path(path).absolute()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path, None, leftovers_exist(path)
    return path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def prepare_enrollment(path: Path) -> bool:
    """Prompt before opening the camera for a replacement. The final writer still checks."""
    global _RESET_TARGET
    if continuity_required():
        return True
    try:
        revision = _profile_revision(path)
    except OSError:
        write_result(path.parent, *refusal("existing_unreadable"))
        return False
    if _RESET_TARGET is not None and _RESET_TARGET != revision:
        write_result(path.parent, *refusal("profile_changed"))
        return False
    _RESET_TARGET = revision
    status, gallery = read_gallery(path)
    if gallery is not None:
        gallery.fill(0)
    if status == "none" and not leftovers_exist(path):
        return True
    if authorize_reset_once():
        return True
    outcome, message = refusal("reset_not_authorized")
    write_result(path.parent, outcome, message)
    return False


def _default_unprotect(data: bytes) -> bytes:
    import win32crypt  # type: ignore

    description, payload = win32crypt.CryptUnprotectData(data, None, None, None, 1)
    if not compatible_gallery(description):
        raise ValueError("Incompatible face profile")
    return payload


def _normalised(arr: np.ndarray) -> Optional[np.ndarray]:
    try:
        out = np.asarray(arr, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if out.ndim != 2 or out.shape[0] < 1 or out.shape[1] < 2 or not np.all(np.isfinite(out)):
        return None
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms)) or float(norms.min()) < 1e-6:
        return None
    return out / norms


def read_gallery(path: Path, unprotect: Optional[Unprotect] = None) -> tuple[str, Optional[np.ndarray]]:
    """('none', None) when absent, ('ok', array) when it decrypts and validates, else ('unreadable', None).

    Never falls back to treating the bytes as plaintext.
    """
    path = Path(path)
    unprotect = unprotect or _default_unprotect
    try:
        with path.open("rb") as stream:
            blob = stream.read(MAX_GALLERY_BYTES + 1)
        if len(blob) > MAX_GALLERY_BYTES:
            return "unreadable", None
    except FileNotFoundError:
        return ("unreadable" if path.is_symlink() else "none"), None
    except OSError:
        return "unreadable", None
    try:
        raw = unprotect(blob)
        arr = _normalised(np.load(io.BytesIO(raw), allow_pickle=False))
    except Exception:
        return "unreadable", None
    return ("ok", arr) if arr is not None else ("unreadable", None)


def check_continuity(
    new_gallery: np.ndarray,
    existing_path: Path,
    *,
    required: Optional[bool] = None,
    unprotect: Optional[Unprotect] = None,
    authorize_reset: Optional[Callable[[], bool]] = None,
    final: bool = True,
) -> Verdict:
    """May ``new_gallery`` replace whatever is stored at ``existing_path``?"""
    global _RESET_DECISION
    new = _normalised(new_gallery)
    if new is None:
        return Verdict(False, "invalid_new_gallery")
    status, old = read_gallery(existing_path, unprotect)
    try:
        existing_path = Path(existing_path)
        resetting = not (continuity_required() if required is None else required)
        if resetting and authorize_reset is None and _RESET_TARGET is not None:
            try:
                if _RESET_TARGET != _profile_revision(existing_path):
                    return Verdict(False, "profile_changed")
            except OSError:
                return Verdict(False, "existing_unreadable")
        if status == "none" and not leftovers_exist(existing_path):
            return Verdict(True, "first_enrollment")
        if resetting:
            # The environment requests recovery. Only the writer's own challenge authorizes it.
            cached = _RESET_DECISION is True
            try:
                approved = (authorize_reset or authorize_reset_once)()
            except Exception:
                approved = False
            if authorize_reset is None:
                if not approved and cached:
                    return Verdict(False, "approval_expired")
                if final:
                    _RESET_DECISION = False
            return Verdict(bool(approved), "continuity_waived" if approved else "reset_not_authorized")
        if status != "ok" or old is None or old.shape[1] != new.shape[1]:
            return Verdict(False, "existing_unreadable")
        best = (new @ old.T).max(axis=1)                    # each new template vs its closest old one
        median = float(np.median(best))
        fraction = float(np.mean(best >= PER_TEMPLATE_MIN))
        if median >= MEDIAN_BEST_MIN and fraction >= FRACTION_MIN:
            return Verdict(True, "continuity_ok", median, fraction)
        return Verdict(False, "different_person", median, fraction)
    finally:
        if isinstance(new, np.ndarray) and new.flags.writeable:
            new.fill(0)
        if isinstance(old, np.ndarray) and old.flags.writeable:
            old.fill(0)


# ----------------------------------------------------------------------------- backups
def _backup_sort_key(path: Path) -> str:
    return path.name                                    # names embed %Y%m%d-%H%M%S-%f: lexicographic = chronological


def list_backups(gallery_path: Path) -> list[Path]:
    gallery_path = Path(gallery_path)
    pattern = f"{gallery_path.stem}.backup-*{gallery_path.suffix}"
    return sorted(gallery_path.parent.glob(pattern), key=_backup_sort_key)


def prune_backups(paths: list[Path], keep: int = KEEP_BACKUPS) -> list[Path]:
    """Delete all but the ``keep`` newest backups of each file. Returns what was removed."""
    removed: list[Path] = []
    for target in paths:
        backups = list_backups(target)
        for old in backups[: max(0, len(backups) - max(0, int(keep)))]:
            try:
                old.unlink()
                removed.append(old)
            except OSError:
                pass
    return removed


def restore_confirmed_backup(gallery_path: Path, meta_path: Path) -> Optional[Path]:
    """Automatic rollback needs a link in the current protected profile metadata."""
    try:
        from .enrollment_commit import _enrollment_write_mutex
    except ImportError:
        from enrollment_commit import _enrollment_write_mutex

    with _enrollment_write_mutex():
        try:
            metadata = load_enrollment_metadata(meta_path, allow_plaintext=False)
        except (OSError, ValueError):
            return None
        expected = metadata.get("recovery_sha256")
        if not isinstance(expected, str) or len(expected) != 64 or not gallery_path.is_file():
            return None
        return restore_latest_valid_backup(gallery_path, meta_path, expected_sha256=expected)


def restore_latest_valid_backup(
    gallery_path: Path,
    meta_path: Optional[Path] = None,
    *,
    unprotect: Optional[Unprotect] = None,
    expected_dim: int = EXPECTED_EMBEDDING_DIM,
    expected_sha256: Optional[str] = None,
) -> Optional[Path]:
    """Bring back the newest backup that decrypts and validates (512-dim), but only if the live
    gallery is unusable. Returns the backup used, or None (live gallery fine / no good backup)."""
    gallery_path = Path(gallery_path)
    status, live_arr = read_gallery(gallery_path, unprotect)
    live_valid = status == "ok" and live_arr is not None and live_arr.shape[1] == expected_dim
    if isinstance(live_arr, np.ndarray) and live_arr.flags.writeable:
        live_arr.fill(0)
    if live_valid:
        return None
    for candidate in reversed(list_backups(gallery_path)):
        cand_status, cand_arr = read_gallery(candidate, unprotect)
        cand_valid = cand_status == "ok" and cand_arr is not None and cand_arr.shape[1] == expected_dim
        if isinstance(cand_arr, np.ndarray) and cand_arr.flags.writeable:
            cand_arr.fill(0)
        if not cand_valid:
            continue
        tmp = gallery_path.with_name(gallery_path.name + f".restore-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
        try:
            payload = candidate.read_bytes()
            if expected_sha256 is not None and hashlib.sha256(payload).hexdigest() != expected_sha256:
                continue
            with tmp.open("wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, gallery_path)
        except OSError:
            tmp.unlink(missing_ok=True)
            continue
        if meta_path is not None:
            _restore_meta(Path(meta_path), candidate)
        return candidate
    return None


def _restore_meta(meta_path: Path, gallery_backup: Path) -> None:
    """Metadata backups share the gallery backup's timestamp; restore the matching one if present."""
    stamp = gallery_backup.name.split(".backup-", 1)[-1].rsplit(".", 1)[0]
    mate = meta_path.with_name(f"{meta_path.stem}.backup-{stamp}{meta_path.suffix}")
    if not mate.is_file():
        return
    tmp = meta_path.with_name(meta_path.name + f".restore-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        data = mate.read_bytes()
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, meta_path)
    except OSError:
        tmp.unlink(missing_ok=True)


# ----------------------------------------------------------------------------- result file
def write_result(state_dir: Path, outcome: str, detail: str = "") -> bool:
    """outcome: 'ok' | 'rejected_different_person' | 'failed'. Never contains biometric data."""
    path = Path(state_dir) / RESULT_FILE
    payload = {"outcome": str(outcome)[:40], "detail": str(detail)[:160], "ts": round(time.time(), 3)}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload).encode("utf-8")
        with tmp.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


def read_result(state_dir: Path, max_age_s: float = 600.0) -> Optional[dict]:
    try:
        data = json.loads((Path(state_dir) / RESULT_FILE).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        age = time.time() - float(data.get("ts", 0))
        if age < -60.0 or age > max_age_s:
            return None
        return {"outcome": str(data.get("outcome", "")), "detail": str(data.get("detail", "")), "ts": float(data["ts"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None
