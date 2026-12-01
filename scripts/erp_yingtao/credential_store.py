"""樱桃云密码的本地保存：只交给系统凭据库，不写明文。

- Windows：DPAPI（crypt32!CryptProtectData，Win7 可用），只有同一 Windows 用户能解开；密文存数据目录的 credentials.json。
- macOS：登录钥匙串（Security.framework 的 SecKeychain*GenericPassword），密码不经过命令行参数。
- 其它系统：不保存，过期后需要在主程序里重新登录。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from pathlib import Path

SERVICE = "yingtao-connector"


class CredentialStore:
    """key 一般是「账号:品牌id」。对外方法失败时静默降级（返回 False / None），不抛异常；
    子类实现 _save / _load / _delete。"""

    available = False

    def save(self, key: str | None, password: str) -> bool:
        if not key or not password:
            return False
        try:
            return bool(self._save(key, password))
        except Exception as e:  # 凭据库出错只影响「记住密码」，不能让登录失败
            _log(f"保存密码失败：{type(e).__name__}")
            return False

    def load(self, key: str | None) -> str | None:
        if not key:
            return None
        try:
            return self._load(key)
        except Exception as e:
            _log(f"读取保存的密码失败：{type(e).__name__}")
            return None

    def delete(self, key: str | None) -> None:
        if not key:
            return
        try:
            self._delete(key)
        except Exception as e:
            _log(f"删除保存的密码失败：{type(e).__name__}")

    def _save(self, key: str, password: str) -> bool:
        return False

    def _load(self, key: str) -> str | None:
        return None

    def _delete(self, key: str) -> None:
        pass


def _log(msg: str) -> None:
    print(f"[yingtao-connector] {msg}", file=sys.stderr, flush=True)


class MemoryCredentialStore(CredentialStore):
    """单测用"""

    available = True

    def __init__(self) -> None:
        self.items: dict[str, str] = {}

    def _save(self, key: str, password: str) -> bool:
        self.items[key] = password
        return True

    def _load(self, key: str) -> str | None:
        return self.items.get(key)

    def _delete(self, key: str) -> None:
        self.items.pop(key, None)


class DpapiCredentialStore(CredentialStore):
    available = True
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def __init__(self, data_dir: Path) -> None:
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self._blob = Blob
        self._crypt32 = ctypes.windll.crypt32
        self._kernel32 = ctypes.windll.kernel32
        blob_p = ctypes.POINTER(Blob)
        rest = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_p]
        protect = self._crypt32.CryptProtectData
        protect.argtypes = [blob_p, wintypes.LPCWSTR] + rest      # szDataDescr
        protect.restype = wintypes.BOOL
        unprotect = self._crypt32.CryptUnprotectData
        unprotect.argtypes = [blob_p, ctypes.c_void_p] + rest     # ppszDataDescr（不要）
        unprotect.restype = wintypes.BOOL
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p
        self.path = data_dir / "credentials.json"

    def _transform(self, data: bytes, protect: bool) -> bytes | None:
        buf = ctypes.create_string_buffer(data, len(data))
        src = self._blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = self._blob()
        if protect:
            ok = self._crypt32.CryptProtectData(ctypes.byref(src), SERVICE, None, None, None,
                                                self._CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(dst))
        else:
            ok = self._crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None,
                                                  self._CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(dst))
        if not ok:
            return None
        try:
            return ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            self._kernel32.LocalFree(ctypes.cast(dst.pbData, ctypes.c_void_p))

    def _read(self) -> dict[str, str]:
        try:
            items = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return items if isinstance(items, dict) else {}

    def _write(self, items: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items), encoding="utf-8")
        os.replace(tmp, self.path)

    def _save(self, key: str, password: str) -> bool:
        cipher = self._transform(password.encode("utf-8"), protect=True)
        if cipher is None:
            return False
        items = self._read()
        items[key] = base64.b64encode(cipher).decode("ascii")
        self._write(items)
        return True

    def _load(self, key: str) -> str | None:
        cipher = self._read().get(key)
        if not cipher:
            return None
        plain = self._transform(base64.b64decode(cipher), protect=False)
        return plain.decode("utf-8") if plain is not None else None

    def _delete(self, key: str) -> None:
        items = self._read()
        if items.pop(key, None) is not None:
            self._write(items)


class KeychainCredentialStore(CredentialStore):
    available = True
    _ERR_ITEM_NOT_FOUND = -25300

    def __init__(self, service: str = SERVICE) -> None:
        self.service = service.encode("utf-8")
        self._sec = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Security.framework/Security")
        self._cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self._sec.SecKeychainFindGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
        self._sec.SecKeychainAddGenericPassword.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_char_p, ctypes.c_void_p]
        self._sec.SecKeychainItemModifyAttributesAndData.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p]
        self._sec.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._sec.SecKeychainItemDelete.argtypes = [ctypes.c_void_p]
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]

    def _find(self, account: bytes, want_data: bool) -> tuple[int, bytes | None, ctypes.c_void_p]:
        length = ctypes.c_uint32()
        data = ctypes.c_void_p()
        item = ctypes.c_void_p()
        status = self._sec.SecKeychainFindGenericPassword(
            None, len(self.service), self.service, len(account), account,
            ctypes.byref(length) if want_data else None, ctypes.byref(data) if want_data else None,
            ctypes.byref(item))
        value = None
        if status == 0 and want_data and data.value:
            value = ctypes.string_at(data.value, length.value)
            self._sec.SecKeychainItemFreeContent(None, data)
        return status, value, item

    def _save(self, key: str, password: str) -> bool:
        account, secret = key.encode("utf-8"), password.encode("utf-8")
        status, _, item = self._find(account, False)
        if status == 0:
            status = self._sec.SecKeychainItemModifyAttributesAndData(item, None, len(secret), secret)
            self._cf.CFRelease(item)
        elif status == self._ERR_ITEM_NOT_FOUND:
            status = self._sec.SecKeychainAddGenericPassword(
                None, len(self.service), self.service, len(account), account, len(secret), secret, None)
        return status == 0

    def _load(self, key: str) -> str | None:
        status, value, item = self._find(key.encode("utf-8"), True)
        if item.value:
            self._cf.CFRelease(item)
        return value.decode("utf-8") if status == 0 and value is not None else None

    def _delete(self, key: str) -> None:
        status, _, item = self._find(key.encode("utf-8"), False)
        if status == 0 and item.value:
            self._sec.SecKeychainItemDelete(item)
            self._cf.CFRelease(item)


def default_store(data_dir: Path) -> CredentialStore:
    try:
        if os.name == "nt":
            return DpapiCredentialStore(data_dir)
        if sys.platform == "darwin":
            return KeychainCredentialStore()
    except (OSError, AttributeError) as e:
        print(f"[yingtao-connector] 系统凭据库不可用，不保存密码：{type(e).__name__}", file=sys.stderr, flush=True)
    return CredentialStore()
