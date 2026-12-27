"""List DirectShow cameras in the order OpenCV's CAP_DSHOW indexes them.

PnP tools cannot see software-only filters (OBS and friends), and their order is
unrelated to OpenCV's. This reads names and device paths; no camera is opened.
"""
from __future__ import annotations

import ctypes
import logging
import uuid
from ctypes import wintypes
from typing import List, Optional, Tuple

log = logging.getLogger(__name__)

_CLSID_DEV_ENUM = "62be5d10-60eb-11d0-bd3b-00a0c911ce86"
_IID_CREATE_DEV_ENUM = "29840822-5b84-11d0-bd3b-00a0c911ce86"
_CLSID_VIDEO_INPUT = "860bb310-5d01-11d0-bd3b-00a0c911ce86"
_IID_PROPERTY_BAG = "55272a00-42cb-11ce-8135-00aa004bb851"
_VT_BSTR = 8
# Device paths that belong to software, not to a camera on a bus.
_SOFTWARE_PREFIXES = ("\\\\?\\root#", "\\\\?\\sw#", "\\\\?\\swd#vcamdevapi")
# Stands in for a camera whose properties could not be read, so later indexes stay
# aligned. Compare by identity: a filter cannot produce this object by naming itself.
UNREADABLE: Tuple[str, str] = ("<unreadable>", "")


class _Variant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("value", ctypes.c_void_p), ("extra", ctypes.c_void_p)]


def is_hardware_path(path: str) -> bool:
    lowered = path.lower()
    return lowered.startswith("\\\\?\\") and not lowered.startswith(_SOFTWARE_PREFIXES)


def _guid(text: str):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _call(obj, slot: int, argtypes: tuple, *args) -> int:
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    method = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[slot])
    return method(obj, *args)


def _release(obj) -> None:
    if obj:
        _call(obj, 2, ())


def _read(bag, name: str, oleaut32) -> str:
    value = _Variant()
    pointer = ctypes.POINTER(_Variant)
    try:
        if _call(bag, 3, (wintypes.LPCWSTR, pointer, ctypes.c_void_p),
                 name, ctypes.byref(value), None) != 0:
            return ""
        if value.vt != _VT_BSTR or not value.value:
            return ""
        return ctypes.wstring_at(value.value)
    finally:
        oleaut32.VariantClear(ctypes.byref(value))


def _display_name(moniker, ole32) -> str:
    """The system's own name for a moniker; unlike DevicePath, a filter cannot set it."""
    context, text = ctypes.c_void_p(), ctypes.c_void_p()
    if ole32.CreateBindCtx(0, ctypes.byref(context)) != 0:
        return ""
    try:
        # IMoniker::GetDisplayName is vtable slot 20.
        if _call(moniker, 20, (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                 context, None, ctypes.byref(text)) != 0 or not text.value:
            return ""
        return ctypes.wstring_at(text.value)
    finally:
        if text.value:
            ole32.CoTaskMemFree(text)
        _release(context)


def media_foundation_indexes_are_safe() -> bool:
    """Media Foundation numbers cameras differently from DirectShow, so open through
    it only when DirectShow sees at least one camera and no Plug and Play camera is software."""
    devices = directshow_cameras()
    return bool(devices) and all(device is not UNREADABLE and (not device[1] or is_hardware_path(device[1]))
                                 for device in devices)


def directshow_cameras() -> Optional[List[Tuple[str, str]]]:
    """[(friendly name, device path or "")], or None when the list is unavailable."""
    try:
        ole32 = ctypes.WinDLL("ole32")
        oleaut32 = ctypes.WinDLL("oleaut32")
        ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, wintypes.DWORD)
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = (
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = ()
        ole32.CoUninitialize.restype = None
        ole32.CreateBindCtx.argtypes = (wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
        ole32.CreateBindCtx.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
        ole32.CoTaskMemFree.restype = None
        oleaut32.VariantClear.argtypes = (ctypes.POINTER(_Variant),)
        oleaut32.VariantClear.restype = ctypes.c_long
        initialised = ole32.CoInitializeEx(None, 2) in (0, 1)
    except (AttributeError, OSError):
        return None
    dev_enum, monikers = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if ole32.CoCreateInstance(_guid(_CLSID_DEV_ENUM), None, 1,
                                  _guid(_IID_CREATE_DEV_ENUM), ctypes.byref(dev_enum)) != 0:
            return None
        out = ctypes.POINTER(ctypes.c_void_p)
        hr = _call(dev_enum, 3, (ctypes.c_void_p, out, wintypes.DWORD),
                   _guid(_CLSID_VIDEO_INPUT), ctypes.byref(monikers), 0)
        if hr == 1:  # S_FALSE: the category is empty
            return []
        if hr != 0:
            return None
        found: List[Tuple[str, str]] = []
        while True:
            moniker, fetched = ctypes.c_void_p(), wintypes.ULONG(0)
            hr = _call(monikers, 3, (wintypes.ULONG, out, ctypes.POINTER(wintypes.ULONG)),
                       1, ctypes.byref(moniker), ctypes.byref(fetched))
            if hr != 0 or not moniker:
                return found
            bag = ctypes.c_void_p()
            try:
                # IMoniker::BindToStorage is vtable slot 9.
                if _call(moniker, 9, (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, out),
                         None, None, _guid(_IID_PROPERTY_BAG), ctypes.byref(bag)) != 0:
                    found.append(UNREADABLE)
                    continue
                plug_and_play = _display_name(moniker, ole32).startswith("@device:pnp:")
                found.append((_read(bag, "FriendlyName", oleaut32),
                              _read(bag, "DevicePath", oleaut32) if plug_and_play else ""))
            finally:
                _release(bag)
                _release(moniker)
    except (OSError, ValueError):
        log.debug("DirectShow enumeration failed", exc_info=True)
        return None
    finally:
        _release(monikers)
        _release(dev_enum)
        if initialised:
            ole32.CoUninitialize()
