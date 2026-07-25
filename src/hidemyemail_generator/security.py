import base64
import ctypes
import json
import os
import tempfile
from ctypes import wintypes
from pathlib import Path
from typing import Union


PathValue = Union[str, Path]
_DPAPI_PREFIX = "dpapi:"
_DPAPI_DESCRIPTION = "Hide My Email local credential"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _input_blob(value: bytes):
    buffer = ctypes.create_string_buffer(value)
    blob = _DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    return buffer, blob


def _crypt32():
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    library.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    library.CryptProtectData.restype = wintypes.BOOL
    library.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    library.CryptUnprotectData.restype = wintypes.BOOL
    return library


def _free_local_memory(pointer) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree(pointer)


def protect_local_secret(value: str) -> str:
    if not value or os.name != "nt" or value.startswith(_DPAPI_PREFIX):
        return value

    _, input_blob = _input_blob(value.encode("utf-8"))
    output_blob = _DataBlob()
    if not _crypt32().CryptProtectData(
        ctypes.byref(input_blob),
        _DPAPI_DESCRIPTION,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        _free_local_memory(output_blob.pbData)
    return _DPAPI_PREFIX + base64.b64encode(protected).decode("ascii")


def reveal_local_secret(value: str) -> str:
    if not value.startswith(_DPAPI_PREFIX):
        return value
    if os.name != "nt":
        raise ValueError(
            "A Windows-protected credential cannot be read on this platform"
        )

    try:
        protected = base64.b64decode(value.removeprefix(_DPAPI_PREFIX), validate=True)
    except ValueError as exc:
        raise ValueError("The saved credential is not valid DPAPI data") from exc
    _, input_blob = _input_blob(protected)
    output_blob = _DataBlob()
    if not _crypt32().CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        revealed = ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        _free_local_memory(output_blob.pbData)
    return revealed.decode("utf-8")


def secure_private_file(path: PathValue) -> None:
    try:
        Path(path).chmod(0o600)
    except (OSError, NotImplementedError):
        pass


def secure_private_directory(path: PathValue) -> None:
    try:
        Path(path).chmod(0o700)
    except (OSError, NotImplementedError):
        pass


def write_private_json(path: PathValue, data: object) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        secure_private_file(temporary)
        os.replace(temporary, destination)
        secure_private_file(destination)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
