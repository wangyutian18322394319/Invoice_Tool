"""Local preferences with user-scoped Windows DPAPI protection for the key."""
import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def protect(value: bytes, decrypt=False) -> bytes:
    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    func = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not func(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree(target.data)


def load(path: Path) -> dict:
    value = {"base_url": "https://api.deepseek.com", "model": "deepseek-flash",
             "api_key": "", "json_mode": True, "remember": False}
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
        value.update({k: v for k, v in stored.items() if k != "protected_key"})
        if stored.get("protected_key"):
            try:
                value["api_key"] = protect(base64.b64decode(stored["protected_key"]), True).decode("utf-8")
            except OSError:
                value["key_error"] = "保存的密钥无法解密，请重新填写"
    return value


def save(path: Path, value: dict):
    stored = {k: v for k, v in value.items() if k not in ("api_key", "key_error")}
    if value.get("remember") and value.get("api_key"):
        stored["protected_key"] = base64.b64encode(protect(value["api_key"].encode("utf-8"))).decode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
