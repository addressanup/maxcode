"""Bounded, non-following physical tree observations for cleanup plans."""

import hashlib
import ctypes
import os
import stat
import sys
import time
from functools import lru_cache
from typing import Any

from harness_state import Conflict
from harness_state.validation import canonical_json
from .git_workspace import _b64

ENTRY_LIMIT = 10000
FILE_LIMIT = 32 * 1024 * 1024
BYTE_LIMIT = 128 * 1024 * 1024
SCAN_SECONDS = 30
DEPTH_LIMIT = 64


@lru_cache(maxsize=1)
def _mac_xattrs():
    # macOS exposes xattrs in libc but not Python's os module. The native
    # no-follow size query avoids allocating or reading attribute values.
    library = ctypes.CDLL(None, use_errno=True)
    listing, get = library.listxattr, library.getxattr
    listing.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int)
    get.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                   ctypes.c_uint32, ctypes.c_int)
    listing.restype = get.restype = ctypes.c_ssize_t
    return listing, get


def _xattrs(path):
    def checked(size):
        if size < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(path))
        if size > 65536:
            raise Conflict("Extended attribute observation exceeded its byte bound")
        return size

    if sys.platform == "darwin":
        listing, get = _mac_xattrs()
        raw = os.fsencode(path)
        size = checked(listing(raw, None, 0, 0x1))  # XATTR_NOFOLLOW
        if not size:
            return None
        names = ctypes.create_string_buffer(size)
        if checked(listing(raw, names, size, 0x1)) != size:
            raise Conflict("Extended attributes changed during observation")
        # The pinned Mac host attaches this to fresh entries automatically.
        # Bind its value; all user attributes/resource forks still block.
        if set(names.raw.split(b"\0")) - {b"", b"com.apple.provenance"}:
            raise Conflict("Extended attributes require retention")
        size = checked(get(raw, b"com.apple.provenance", None, 0, 0, 0x1))
        value = ctypes.create_string_buffer(size)
        if checked(get(raw, b"com.apple.provenance", value, size, 0, 0x1)) != size:
            raise Conflict("Extended attributes changed during observation")
        return hashlib.sha256(value.raw).hexdigest()
    if os.listxattr(path, follow_symlinks=False):
        raise Conflict("Extended attributes require retention")
    return None


def _identity(info):
    # Exclude access time: reading evidence must not invalidate a plan.
    return [str(value) for value in (info.st_dev, info.st_ino, info.st_mode,
                                     info.st_size, info.st_mtime_ns, info.st_ctime_ns)]


def observe_tree(root, *, exclude=()):
    """Return a digest and path kinds, reject symlinks as traversal and other devices.

    This detects ordinary changes; it is not an immutable filesystem snapshot.
    Callers keep external writers quiescent under the trusted-host contract.
    """
    start = time.monotonic()
    device = root.lstat().st_dev
    entries: list[list[Any]] = []
    paths = {}
    total = 0

    def budget():
        if len(entries) >= ENTRY_LIMIT or time.monotonic() - start > SCAN_SECONDS:
            raise Conflict("Cleanup content scan exceeded its entry or time bound")

    def visit(path):
        nonlocal total
        budget()
        before = path.lstat()
        if before.st_dev != device:
            raise Conflict("Cleanup cannot inspect a nested filesystem")
        relative = path.relative_to(root)
        if len(relative.parts) > DEPTH_LIMIT:
            raise Conflict("Cleanup content scan exceeded its directory depth bound")
        name = os.fsencode(str(relative))
        if name in exclude:
            return
        attributes = _xattrs(path)
        if stat.S_ISDIR(before.st_mode):
            paths[name] = "directory"
            # Entry names bind directory contents. Ignore directory timestamps
            # so removing the runtime's excluded lock leaves the payload stable.
            entries.append([_b64(name), _identity(before)[:3], None, attributes])
            with os.scandir(path) as children:
                for child in children:
                    visit(path / child.name)
        elif stat.S_ISLNK(before.st_mode):
            paths[name] = "symlink"
            entries.append([_b64(name), _identity(before), _b64(os.fsencode(os.readlink(path))), attributes])
        elif stat.S_ISREG(before.st_mode):
            if before.st_nlink != 1 or before.st_size > FILE_LIMIT:
                raise Conflict("Cleanup cannot inspect hard-linked or oversized files")
            digest = hashlib.sha256()
            # O_NONBLOCK prevents a raced special file from hanging this read.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if _identity(os.fstat(stream.fileno())) != _identity(before):
                    raise Conflict("Cleanup content changed while opening a file")
                size = 0
                while True:
                    budget()
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    total += len(chunk)
                    if size > FILE_LIMIT or total > BYTE_LIMIT:
                        raise Conflict("Cleanup content scan exceeded its byte bound")
                    digest.update(chunk)
                if _identity(os.fstat(stream.fileno())) != _identity(before):
                    raise Conflict("Cleanup content changed while reading a file")
            paths[name] = "file"
            entries.append([_b64(name), _identity(before), digest.hexdigest(), attributes])
        else:
            raise Conflict("Cleanup cannot inspect a special file")
        if _identity(path.lstat()) != _identity(before):
            raise Conflict("Cleanup content changed while scanning")

    visit(root)
    entries.sort(key=lambda item: item[0])
    return {"sha256": hashlib.sha256(canonical_json(entries).encode()).hexdigest(),
            "entries": len(entries), "bytes": total}, paths
