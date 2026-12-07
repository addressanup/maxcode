"""Credential profiles and secret stores for provider sign-in.

Profiles live in the per-user configuration directory, not the state
directory, so every state directory shares them. Secret values are only ever
written to a store or held in memory for a request: never logged, never in
process arguments, never in the profile index. See
docs/artifacts/changes/credential-storage-design.md.
"""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from harness_state import InvalidSnapshot, NotFound, StateError
from .sandbox import config_directory

INDEX_NAME = "credential-profiles.json"
PROVIDERS = ("openai", "anthropic", "gemini", "openrouter", "ollama")
ENVIRONMENT_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": "OLLAMA_HOST",
}
STORES = ("keychain", "secret-service", "file")
SERVICE = "maxcode"
SECRET_TOOL = "secret-tool"
TOOL_TIMEOUT_SECONDS = 10
MAX_SECRET_BYTES = 4096

_REQUIRED_ITEM_KEYS = {"kind"}


class CredentialError(StateError):
    code = "credential_error"


class CredentialUnavailable(CredentialError):
    code = "credential_unavailable"


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path, 0o700)
        if path.stat().st_uid != os.geteuid():
            raise CredentialError("Credential directory is not owned by this user")


def _write_private_json(path, document):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(document, sort_keys=True))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _read_private_json(path):
    """Read a credentials JSON file, refusing anything writable by others."""
    try:
        information = path.lstat()
    except OSError as exc:
        raise CredentialError("Credential file cannot be read") from exc
    if sys.platform != "win32":
        if information.st_uid != os.geteuid() or information.st_mode & 0o777 != 0o600:
            raise CredentialError("Credential file must be owned by this user and mode 0600")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CredentialError("Credential file is not readable JSON") from exc
    if type(document) is not dict:
        raise CredentialError("Credential file is not a JSON object")
    return document


# --- stores -----------------------------------------------------------------


class FileStore:
    """The documented protected file store: 0600 JSON under the config dir."""

    kind = "file"

    def __init__(self, root=None):
        try:
            base = Path(root) if root else config_directory()
        except RuntimeError as exc:
            raise CredentialUnavailable(
                "No per-user config directory exists here") from exc
        self.root = base / "credentials"

    def _path(self, profile_id):
        return self.root / (profile_id + ".json")

    def available(self):
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            return False, "credential_directory_unavailable"
        return True, None

    def put(self, profile_id, item):
        _write_private_json(self._path(profile_id), item)

    def get(self, profile_id):
        path = self._path(profile_id)
        if not path.exists():
            raise NotFound("Unknown credential profile")
        item = _read_private_json(path)
        if not _REQUIRED_ITEM_KEYS <= set(item):
            raise CredentialError("Credential item is missing required fields")
        return item

    def exists(self, profile_id):
        try:
            self.get(profile_id)
            return True
        except (NotFound, CredentialError):
            return False

    def remove(self, profile_id):
        try:
            self._path(profile_id).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CredentialError("Credential file could not be removed") from exc


def _secret_tool(arguments, *, secret=None, run=subprocess.run):
    command = [SECRET_TOOL, *arguments]
    options = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "close_fds": True,
               "timeout": TOOL_TIMEOUT_SECONDS, "check": False}
    if secret is None:
        options["stdin"] = subprocess.DEVNULL
    else:
        options["input"] = secret.encode("utf-8")
    try:
        return run(command, **options)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CredentialUnavailable("The Secret Service tool did not answer") from exc


class SecretServiceStore:
    """libsecret Secret Service through secret-tool; the secret rides stdin."""

    kind = "secret-service"

    def __init__(self, root=None, run=subprocess.run):
        self._run = run

    def _attributes(self, profile_id):
        return ["application", SERVICE, "profile", profile_id]

    def available(self, run=None):
        if not os.access(SECRET_TOOL, os.X_OK) and not _which(SECRET_TOOL):
            return False, "credential_tool_unavailable"
        try:
            result = _secret_tool(["lookup", *self._attributes("__probe__")], run=run or self._run)
        except CredentialUnavailable:
            return False, "credential_tool_unavailable"
        if result.returncode not in (0, 1):
            return False, "credential_store_unavailable"
        return True, None

    def put(self, profile_id, item):
        result = _secret_tool(
            ["store", "--label=%s credential %s" % (SERVICE, profile_id), *self._attributes(profile_id)],
            secret=json.dumps(item, sort_keys=True), run=self._run)
        if result.returncode != 0:
            raise CredentialUnavailable("The Secret Service refused the credential")

    def get(self, profile_id):
        result = _secret_tool(["lookup", *self._attributes(profile_id)], run=self._run)
        if result.returncode == 1:
            raise NotFound("Unknown credential profile")
        if result.returncode != 0:
            raise CredentialUnavailable("The Secret Service did not return the credential")
        try:
            item = json.loads(result.stdout.decode("utf-8"))
        except ValueError as exc:
            raise CredentialError("The stored credential is not valid JSON") from exc
        return item

    def exists(self, profile_id):
        try:
            self.get(profile_id)
            return True
        except (NotFound, CredentialError):
            return False

    def remove(self, profile_id):
        result = _secret_tool(["clear", *self._attributes(profile_id)], run=self._run)
        if result.returncode not in (0, 1):
            raise CredentialUnavailable("The Secret Service did not remove the credential")


def _which(tool):
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if os.access(os.path.join(directory, tool), os.X_OK):
            return True
    return False


class _KeychainCallbacksKey(ctypes.Structure):
    _fields_ = [("version", ctypes.c_long), ("retain", ctypes.c_void_p), ("release", ctypes.c_void_p),
                ("copy_description", ctypes.c_void_p), ("equal", ctypes.c_void_p), ("hash", ctypes.c_void_p)]


class _KeychainCallbacksValue(ctypes.Structure):
    _fields_ = [("version", ctypes.c_long), ("retain", ctypes.c_void_p), ("release", ctypes.c_void_p),
                ("copy_description", ctypes.c_void_p), ("equal", ctypes.c_void_p)]


class KeychainStore:
    """macOS Keychain through ctypes Security framework calls.

    Secrets never appear in process arguments, so the `security` command is
    intentionally unused; its manual recommends a prompt over `-w`.
    """

    kind = "keychain"
    _OSSTATUS_NAMES = {-25300: "item_not_found", -128: "user_canceled",
                       -25293: "authentication_failed", -25291: "keychain_unavailable"}

    def __init__(self, root=None):
        if sys.platform != "darwin":
            raise CredentialUnavailable("The Keychain exists only on macOS")
        self._security: ctypes.CDLL = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        self._cf: ctypes.CDLL = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self._cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self._cf.CFDataCreate.restype = ctypes.c_void_p
        self._cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
        self._cf.CFDataGetLength.restype = ctypes.c_long
        self._cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        self._cf.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_char)
        self._cf.CFDictionaryCreate.restype = ctypes.c_void_p
        self._cf.CFRelease.argtypes = [ctypes.c_void_p]
        self._security.SecItemAdd.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self._security.SecItemCopyMatching.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self._security.SecItemDelete.argtypes = [ctypes.c_void_p]

    def _string(self, value):
        return self._cf.CFStringCreateWithCString(None, value.encode("utf-8"), 0x08000100)

    def _data(self, value):
        return self._cf.CFDataCreate(None, value, len(value))

    def _constant(self, name, framework="security"):
        library = self._security if framework == "security" else self._cf
        return ctypes.c_void_p.in_dll(library, name)

    def _dictionary(self, pairs):
        keys = (ctypes.c_void_p * len(pairs))()
        values = (ctypes.c_void_p * len(pairs))()
        for index, (key, value) in enumerate(pairs):
            keys[index] = key
            values[index] = value
        key_callbacks = _KeychainCallbacksKey.in_dll(self._cf, "kCFTypeDictionaryKeyCallBacks")
        value_callbacks = _KeychainCallbacksValue.in_dll(self._cf, "kCFTypeDictionaryValueCallBacks")
        return self._cf.CFDictionaryCreate(None, keys, values, len(pairs),
                                           ctypes.byref(key_callbacks), ctypes.byref(value_callbacks))

    def _base(self, profile_id, keep):
        service = self._string(SERVICE)
        account = self._string(profile_id)
        keep.extend((service, account))
        return [(self._constant("kSecClass").value, self._constant("kSecClassGenericPassword").value),
                (self._constant("kSecAttrService").value, service),
                (self._constant("kSecAttrAccount").value, account)]

    def _raise(self, status, action):
        if status == -25300:
            raise NotFound("Unknown credential profile")
        name = self._OSSTATUS_NAMES.get(status, "osstatus_%d" % status)
        raise CredentialUnavailable("The Keychain could not %s the credential (%s)" % (action, name))

    def _release(self, keep):
        for reference in keep:
            if reference:
                self._cf.CFRelease(reference)

    def available(self):
        return True, None

    def put(self, profile_id, item):
        keep: list = []
        try:
            base = self._base(profile_id, keep)
            delete = self._dictionary(base)
            self._security.SecItemDelete(delete)
            self._cf.CFRelease(delete)
            secret = json.dumps(item, sort_keys=True).encode("utf-8")
            data = self._data(secret)
            keep.append(data)
            query = self._dictionary(base + [(self._constant("kSecValueData").value, data)])
            keep.append(query)
            status = self._security.SecItemAdd(query, None)
            if status != 0:
                self._raise(status, "store")
        finally:
            self._release(keep)

    def get(self, profile_id):
        keep: list = []
        result = ctypes.c_void_p()
        try:
            base = self._base(profile_id, keep)
            query = self._dictionary(
                base + [(self._constant("kSecReturnData").value,
                         self._constant("kCFBooleanTrue", "core_foundation").value),
                        (self._constant("kSecMatchLimit").value, self._constant("kSecMatchLimitOne").value)])
            keep.append(query)
            status = self._security.SecItemCopyMatching(query, ctypes.byref(result))
            if status != 0:
                self._raise(status, "read")
            length = self._cf.CFDataGetLength(result)
            raw = ctypes.string_at(self._cf.CFDataGetBytePtr(result), length)
        finally:
            self._release(keep + [result.value] if result.value else keep)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise CredentialError("The stored credential is not valid JSON") from exc

    def exists(self, profile_id):
        """Check whether the item exists via attributes only (never reads secret or triggers GUI prompts)."""
        keep: list = []
        result = ctypes.c_void_p()
        try:
            base = self._base(profile_id, keep)
            query = self._dictionary(
                base + [(self._constant("kSecReturnAttributes").value,
                         self._constant("kCFBooleanTrue", "core_foundation").value),
                        (self._constant("kSecMatchLimit").value, self._constant("kSecMatchLimitOne").value)])
            keep.append(query)
            status = self._security.SecItemCopyMatching(query, ctypes.byref(result))
        finally:
            self._release(keep + [result.value] if result.value else keep)
        return status == 0

    def remove(self, profile_id):
        keep: list = []
        try:
            query = self._dictionary(self._base(profile_id, keep))
            keep.append(query)
            status = self._security.SecItemDelete(query)
            if status not in (0, -25300):
                self._raise(status, "remove")
        finally:
            self._release(keep)


# --- profile index -----------------------------------------------------------


def _index_path(root=None):
    try:
        return (Path(root) / INDEX_NAME) if root else config_directory() / INDEX_NAME
    except RuntimeError as exc:
        # A host without a resolvable home reports unavailable stores,
        # never a crash — callers that need the index get a clear error.
        raise CredentialUnavailable("No per-user config directory exists here") from exc


def _load_index(root=None):
    path = _index_path(root)
    if not path.exists():
        return {"schema_version": 1, "profiles": {}}
    document = _read_private_json(path)
    if document.get("schema_version") != 1 or type(document.get("profiles")) is not dict:
        raise CredentialError("Credential profile index is not a supported document")
    return document


def _save_index(document, root=None):
    path = _index_path(root)
    _private_directory(path.parent)
    _write_private_json(path, document)


def _store(kind, root=None, *, run=subprocess.run):
    if kind == "file":
        return FileStore(root=root)
    if kind == "keychain":
        return KeychainStore()
    if kind == "secret-service":
        return SecretServiceStore(run=run)
    raise InvalidSnapshot("Unknown credential store")


def _choose_store(kind, root=None):
    if kind != "auto":
        store = _store(kind, root=root)
        available, reason = store.available()
        if not available:
            raise CredentialUnavailable("The %s store is unavailable here: %s" % (kind, reason))
        return kind, store
    # auto: the OS store for this platform; no usable OS store refuses —
    # the file store is an explicit choice, never a silent fallback.
    candidate = "keychain" if sys.platform == "darwin" else "secret-service"
    try:
        store = _store(candidate, root=root)
    except CredentialUnavailable:
        raise CredentialUnavailable(
            "No OS credential store works here; pass --store file to keep the key in a protected file")
    available, reason = store.available()
    if not available:
        raise CredentialUnavailable(
            "No OS credential store works here (%s); pass --store file to keep the key in a protected file"
            % reason)
    return candidate, store


def _validate_key(secret):
    if type(secret) is not str or not secret.strip():
        raise InvalidSnapshot("The API key is empty")
    key = secret.strip()
    if len(key.encode("utf-8")) > MAX_SECRET_BYTES or any(character.isspace() for character in key):
        raise InvalidSnapshot("The API key is not a single secret value")
    return key


def add_key(provider, secret, *, label=None, store="auto", root=None, run=subprocess.run):
    """Store one API key as a new profile and return its public description."""
    if provider not in PROVIDERS:
        raise InvalidSnapshot("Provider must be one of: %s" % ", ".join(PROVIDERS))
    key = _validate_key(secret)
    kind, target = _choose_store(store, root=root)
    profile_id = "cred-" + str(uuid.uuid4())
    item = {"kind": "api_key", "secret": key}
    target.put(profile_id, item)
    now = _now()
    profile = {"id": profile_id, "provider": provider, "mode": "api_key", "store": kind,
               "label": label or None, "display": "…" + key[-4:], "created_at": now, "updated_at": now}
    document = _load_index(root)
    document["profiles"][profile_id] = profile
    try:
        _save_index(document, root)
    except BaseException:
        target.remove(profile_id)
        raise
    return profile


def add_local(provider="ollama", *, base_url=None, label=None, store="file", root=None):
    """Store a local OpenAI-compatible model endpoint (Ollama, MLX, LM Studio)."""
    if provider != "ollama":
        raise InvalidSnapshot("Local endpoints currently use provider 'ollama'")
    cleaned_url = None
    if base_url is not None:
        if type(base_url) is not str or not base_url.strip():
            raise InvalidSnapshot("Local base URL must be a non-empty http(s) URL")
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url.startswith(("http://", "https://")):
            raise InvalidSnapshot("Local base URL must start with http:// or https://")
    kind, target = _choose_store(store, root=root)
    profile_id = "cred-" + str(uuid.uuid4())
    item = {"kind": "local", "secret": "ollama"}
    if cleaned_url is not None:
        item["base_url"] = cleaned_url
    target.put(profile_id, item)
    now = _now()
    profile = {"id": profile_id, "provider": provider, "mode": "local", "store": kind,
               "label": label or None, "display": cleaned_url or "local",
               "created_at": now, "updated_at": now}
    document = _load_index(root)
    document["profiles"][profile_id] = profile
    try:
        _save_index(document, root)
    except BaseException:
        target.remove(profile_id)
        raise
    return profile


def ensure_local_profile(*, base_url=None, root=None):
    """Reuse an available local Ollama/MLX profile (matching base_url) or create one."""
    cleaned = base_url.strip().rstrip("/") if isinstance(base_url, str) and base_url.strip() else None
    wanted_display = cleaned or "local"
    current = status(root=root)
    for profile in current.get("profiles") or []:
        if (profile.get("provider") == "ollama"
                and profile.get("mode") == "local"
                and profile.get("available")
                and (profile.get("display") or "local") == wanted_display):
            return profile
    return add_local("ollama", base_url=cleaned, label="local", store="file", root=root)


def _public(profile, available):
    public = {key: profile.get(key) for key in
              ("id", "provider", "mode", "store", "label", "display", "created_at")}
    public["available"] = available
    if profile.get("needs_sign_in"):
        public["needs_sign_in"] = True
    if profile.get("client_id"):
        public["client_id"] = profile["client_id"]
    return public


def status(*, root=None, run=subprocess.run):
    """Every profile, store availability and environment sources; no values."""
    try:
        document = _load_index(root)
    except CredentialUnavailable:
        # No config directory at all — honest empty index, stores report
        # themselves unavailable in the loop below.
        document = {"schema_version": 1, "profiles": {}}
    profiles = []
    for profile_id in sorted(document["profiles"]):
        profile = document["profiles"][profile_id]
        try:
            store = _store(profile["store"], root=root, run=run)
            if hasattr(store, "exists"):
                available = bool(store.exists(profile_id))
            else:
                store.get(profile_id)
                available = True
        except (NotFound, CredentialError):
            available = False
        profiles.append(_public(profile, available))
    stores = {}
    for kind in STORES:
        try:
            available, reason = _store(kind, root=root, run=run).available()
        except CredentialUnavailable:
            available, reason = False, "credential_store_unavailable"
        stores[kind] = {"available": available, "reason_code": reason}
    environment = {provider: {"present": bool(os.environ.get(name))}
                   for provider, name in ENVIRONMENT_KEYS.items()}
    return {"profiles": profiles, "stores": stores, "environment": environment}


def add_chatgpt_profile(*, label, display, client_id, item, store="auto", root=None):
    """Store a validated ChatGPT token set as a new chatgpt_plan profile."""
    kind, target = _choose_store(store, root=root)
    profile_id = "cred-" + str(uuid.uuid4())
    target.put(profile_id, item)
    now = _now()
    profile = {"id": profile_id, "provider": "openai", "mode": "chatgpt_plan", "store": kind,
               "label": label or None, "display": display, "client_id": client_id,
               "needs_sign_in": False, "created_at": now, "updated_at": now}
    document = _load_index(root)
    document["profiles"][profile_id] = profile
    try:
        _save_index(document, root)
    except BaseException:
        target.remove(profile_id)
        raise
    return profile


def update_chatgpt_item(profile_id, item, *, root=None):
    """Replace a ChatGPT profile's token set after reauthorization."""
    document = _load_index(root)
    profile = document["profiles"].get(profile_id)
    if profile is None:
        raise NotFound("Unknown credential profile")
    if profile["mode"] != "chatgpt_plan":
        raise InvalidSnapshot("Credential %s is not a ChatGPT plan profile" % profile_id)
    _store(profile["store"], root=root).put(profile_id, item)
    profile["needs_sign_in"] = False
    profile["updated_at"] = _now()
    _save_index(document, root)
    return profile


def remove(profile_id, *, root=None, run=subprocess.run):
    """Remove one profile's stored secret and index entry."""
    document = _load_index(root)
    profile = document["profiles"].get(profile_id)
    if profile is None:
        raise NotFound("Unknown credential profile")
    _store(profile["store"], root=root, run=run).remove(profile_id)
    removed = document["profiles"].pop(profile_id)
    _save_index(document, root)
    return _public(removed, False)


def describe(profile_id, *, root=None):
    """One profile's stored metadata, or NotFound."""
    profile = _load_index(root)["profiles"].get(profile_id)
    if profile is None:
        raise NotFound("Unknown credential profile")
    return dict(profile)


def read_secret(profile_id, *, root=None, run=subprocess.run):
    """The stored secret item, read at dispatch and held only in memory."""
    document = _load_index(root)
    profile = document["profiles"].get(profile_id)
    if profile is None:
        raise NotFound("Unknown credential profile")
    try:
        return _store(profile["store"], root=root, run=run).get(profile_id)
    except (NotFound, CredentialError):
        raise CredentialUnavailable("The credential store could not be read") from None
