"""OS-backed encrypted secret storage and log/error secret redaction."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
from pathlib import Path
from typing import Protocol

SECRET_FIELDS: tuple[str, ...] = (
    "tmdb_api_key",
    "gemini_api_key",
    "ollama_api_key",
)

_QUERY_KEY_RE = re.compile(r"([?&](?:api_key|key)=)([^&\s'\"]+)", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)([^\s'\"]+)", re.IGNORECASE)
_GOOG_HEADER_RE = re.compile(r"(x-goog-api-key['\":\s=]+)([^\s'\",}]+)", re.IGNORECASE)


def mask_secret_hint(value: str) -> str:
    """Return a non-sensitive masked display hint for a configured secret."""
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) >= 8:
        return f"••••{clean[-4:]}"
    return "••••"


def redact_secrets(text: str) -> str:
    """Scrub API keys and bearer tokens from URLs, logs, and exception messages."""
    if not text:
        return ""
    out = _QUERY_KEY_RE.sub(r"\1[REDACTED]", text)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _GOOG_HEADER_RE.sub(r"\1[REDACTED]", out)
    return out


class SecretStore(Protocol):
    backend_name: str

    def get(self, name: str) -> str: ...
    def set(self, name: str, value: str) -> None: ...
    def delete(self, name: str) -> None: ...


class DictSecretStore:
    """In-memory secret store fallback (for non-Windows platforms or unit tests)."""

    backend_name = "In-memory / environment"

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._data: dict[str, str] = {
            k: v.strip() for k, v in (initial or {}).items() if v and v.strip()
        }

    def get(self, name: str) -> str:
        return self._data.get(name, "")

    def set(self, name: str, value: str) -> None:
        clean = (value or "").strip()
        if not clean:
            self.delete(name)
        else:
            self._data[name] = clean

    def delete(self, name: str) -> None:
        self._data.pop(name, None)


if os.name == "nt":
    from ctypes import wintypes

    _CRED_TYPE_GENERIC = 1
    _CRED_PERSIST_LOCAL_MACHINE = 2
    _ERROR_NOT_FOUND = 1168
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _cred_write_w = _advapi32.CredWriteW
    _cred_write_w.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    _cred_write_w.restype = wintypes.BOOL

    _cred_read_w = _advapi32.CredReadW
    _cred_read_w.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    _cred_read_w.restype = wintypes.BOOL

    _cred_delete_w = _advapi32.CredDeleteW
    _cred_delete_w.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _cred_delete_w.restype = wintypes.BOOL

    _cred_free = _advapi32.CredFree
    _cred_free.argtypes = [ctypes.c_void_p]
    _cred_free.restype = None

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _crypt_protect_data = _crypt32.CryptProtectData
    _crypt_protect_data.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt_protect_data.restype = wintypes.BOOL

    _crypt_unprotect_data = _crypt32.CryptUnprotectData
    _crypt_unprotect_data.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt_unprotect_data.restype = wintypes.BOOL

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _local_free = _kernel32.LocalFree
    _local_free.argtypes = [ctypes.c_void_p]
    _local_free.restype = ctypes.c_void_p


class WindowsCredentialStore:
    """Stores secrets in Windows Credential Manager (DPAPI-encrypted per-user vault)."""

    backend_name = "Windows Credential Manager (DPAPI encrypted)"

    def __init__(self, target_prefix: str = "MKVAutomation") -> None:
        self.target_prefix = target_prefix

    def _target(self, name: str) -> str:
        return f"{self.target_prefix}:{name}"

    def get(self, name: str) -> str:
        if os.name != "nt":
            return ""
        pcred = ctypes.POINTER(_CREDENTIALW)()
        ok = _cred_read_w(self._target(name), _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_NOT_FOUND:
                return ""
            raise ctypes.WinError(err)
        try:
            cred = pcred.contents
            if not cred.CredentialBlobSize or not cred.CredentialBlob:
                return ""
            raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return raw.decode("utf-8", errors="replace").strip()
        finally:
            _cred_free(pcred)

    def set(self, name: str, value: str) -> None:
        if os.name != "nt":
            return
        clean = (value or "").strip()
        if not clean:
            self.delete(name)
            return
        data = clean.encode("utf-8")
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        cred = _CREDENTIALW()
        cred.Flags = 0
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = self._target(name)
        cred.Comment = "MKVAutomation API Key"
        cred.CredentialBlobSize = len(data)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = name
        if not _cred_write_w(ctypes.byref(cred), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def delete(self, name: str) -> None:
        if os.name != "nt":
            return
        if not _cred_delete_w(self._target(name), _CRED_TYPE_GENERIC, 0):
            err = ctypes.get_last_error()
            if err != _ERROR_NOT_FOUND:
                raise ctypes.WinError(err)


class DpapiFileSecretStore:
    """Stores secrets in a Windows DPAPI-encrypted blob file tied to the current Windows user."""

    backend_name = "Windows DPAPI encrypted vault"

    def __init__(self, vault_path: Path) -> None:
        self.vault_path = vault_path

    def _protect(self, plaintext: bytes) -> bytes:
        buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
        blob_in = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        blob_out = _DATA_BLOB()
        if not _crypt_protect_data(
            ctypes.byref(blob_in),
            "MKVAutomationSecrets",
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                _local_free(blob_out.pbData)

    def _unprotect(self, ciphertext: bytes) -> bytes:
        buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
        blob_in = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
        blob_out = _DATA_BLOB()
        if not _crypt_unprotect_data(
            ctypes.byref(blob_in),
            None,
            None,
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(blob_out),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                _local_free(blob_out.pbData)

    def _read_all(self) -> dict[str, str]:
        if os.name != "nt" or not self.vault_path.is_file():
            return {}
        try:
            raw_b64 = self.vault_path.read_text(encoding="utf-8").strip()
            if not raw_b64:
                return {}
            cipher = base64.b64decode(raw_b64)
            plain = self._unprotect(cipher)
            data = json.loads(plain.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_all(self, data: dict[str, str]) -> None:
        if os.name != "nt":
            return
        if not data:
            if self.vault_path.exists():
                self.vault_path.unlink()
            return
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        plain = json.dumps(data).encode("utf-8")
        cipher = self._protect(plain)
        self.vault_path.write_text(base64.b64encode(cipher).decode("ascii"), encoding="utf-8")

    def get(self, name: str) -> str:
        return str(self._read_all().get(name, "") or "").strip()

    def set(self, name: str, value: str) -> None:
        clean = (value or "").strip()
        if not clean:
            self.delete(name)
            return
        data = self._read_all()
        data[name] = clean
        self._write_all(data)

    def delete(self, name: str) -> None:
        data = self._read_all()
        if name in data:
            del data[name]
            self._write_all(data)
