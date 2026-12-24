"""Windows: use a C++ runtime new enough for chromadb, onnxruntime and torch.

Their wheels need msvcp140.dll 14.40+ (Visual Studio 2022 17.10) but do not ship
it. With the older copy found in System32 on many PCs, onnxruntime may fail to
import and the first Chroma write kills the process with an access violation.

Windows resolves an already loaded DLL by its base name, so loading the copy from
the ``msvc-runtime`` dependency first makes every later extension module use it.
"""
from __future__ import annotations

import ctypes
import sys
from functools import lru_cache
from pathlib import Path

MIN_VERSION = (14, 40)
_DLL = "msvcp140.dll"


def preload() -> None:
    """Load the environment's own msvcp140.dll, if any. No-op outside Windows."""
    if sys.platform != "win32":
        return
    for folder in (Path(sys.prefix) / "Scripts", Path(sys.prefix)):
        dll = folder / _DLL
        if dll.is_file():
            try:
                ctypes.WinDLL(str(dll))
                return
            except OSError:
                continue


def runtime_version() -> tuple[int, int] | None:
    """Version of the msvcp140.dll this process uses, or None if unknown."""
    if sys.platform != "win32":
        return None
    try:
        handle = ctypes.WinDLL(_DLL)._handle
        path = ctypes.create_unicode_buffer(32768)
        ctypes.WinDLL("kernel32").GetModuleFileNameW(ctypes.c_void_p(handle), path, len(path))
        api = ctypes.WinDLL("version")
        size = api.GetFileVersionInfoSizeW(path, None)
        info = ctypes.create_string_buffer(size)
        if not size or not api.GetFileVersionInfoW(path, 0, size, info):
            return None
        fixed, length = ctypes.c_void_p(), ctypes.c_uint()
        if not api.VerQueryValueW(info, "\\", ctypes.byref(fixed), ctypes.byref(length)):
            return None
        # VS_FIXEDFILEINFO.dwFileVersionMS is the third DWORD.
        version = ctypes.cast(fixed, ctypes.POINTER(ctypes.c_uint32))[2]
        return version >> 16, version & 0xFFFF
    except OSError:
        return None


@lru_cache(maxsize=1)
def require() -> None:
    """Raise a readable error where native code would otherwise crash the process."""
    version = runtime_version()
    if version is not None and version < MIN_VERSION:
        raise RuntimeError(
            f"{_DLL} {version[0]}.{version[1]} is too old for chromadb (needs "
            f"{MIN_VERSION[0]}.{MIN_VERSION[1]}+). Run `pip install msvc-runtime` in this "
            "environment, or install the latest Visual C++ x64 Redistributable."
        )


preload()
