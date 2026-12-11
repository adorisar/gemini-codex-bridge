"""Descriptor-relative staging and installation of complete Drive files."""

import ctypes
import errno
import hashlib
import os
import sys
import unicodedata
from contextlib import ExitStack, contextmanager, suppress

from .domain import Fault, digest, require
from .produced_files import fingerprint
from .workspace_paths import open_at, opened, parts

MIB = 1024 * 1024
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO_TYPES = {".mp4", ".mov"}
LIMITS = {
    **dict.fromkeys(IMAGE_TYPES, 20 * MIB),
    **dict.fromkeys(VIDEO_TYPES, 100 * MIB),
    ".gif": 30 * MIB,
    ".pdf": 20 * MIB,
    ".md": MIB,
}
AUTO_BYTES = 250 * MIB
MANUAL_BYTES = 512 * MIB
MAX_FILES = 20
INDEX_BYTES = 128 * 1024


def safe_stem(name, max_bytes=90):
    normalized = unicodedata.normalize("NFC", name)
    cleaned = "".join(
        char if char.isalnum() or char in "-_" else "-" for char in normalized
    )
    return cleaned.encode()[:max_bytes].decode(errors="ignore").strip("-_") or "file"


def valid_media(extension, head, size):
    signatures = {
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".pdf": (b"%PDF-",),
    }
    if extension in signatures:
        return head.startswith(signatures[extension])
    if extension == ".webp":
        return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    if extension in VIDEO_TYPES:
        length = int.from_bytes(head[:4], "big")
        return (
            len(head) >= 8
            and head[4:8]
            in (
                {b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"}
                if extension == ".mov"
                else {b"ftyp", b"moov", b"mdat", b"free"}
            )
            and (
                length == 0
                or 8 <= length <= size
                or (
                    length == 1
                    and len(head) >= 16
                    and 16 <= int.from_bytes(head[8:16], "big") <= size
                )
            )
        )
    try:
        content = head.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return extension == ".md" and "\x00" not in content


def check_media(fd, extension, size):
    header = os.pread(fd, size if extension == ".md" else 32, 0)
    require(valid_media(extension, header, size), "file_type", "文件内容与扩展名不符")


@contextmanager
def directory_at(root, path, *, create=False):
    fd = root
    with ExitStack() as stack:
        for name in parts(path):
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=fd)
            fd = stack.enter_context(open_at(fd, name, directory=True))
        yield fd


def destination_id(directory, fd):
    info = os.fstat(fd)
    require(
        info.st_uid == os.getuid(),
        "drive_unavailable",
        "请用网盘挂载的当前 Mac 用户运行",
    )
    return digest([str(directory), info.st_dev, info.st_ino])


@contextmanager
def drive_root(directory, *, expected=None):
    with opened(directory, "", "", directory=True) as fd:
        identity = destination_id(directory, fd)
        require(
            expected is None or identity == expected,
            "destination_changed",
            "发布目录已替换，须由本机所有者重新核对",
        )
        yield fd


def copy_bytes(source, output, size):
    sha = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = os.read(source, min(MIB, remaining))
        require(chunk, "source_changed", "文件在读取期间变动")
        sha.update(chunk)
        if output is not None:
            output.write(chunk)
        remaining -= len(chunk)
    require(not os.read(source, 1), "source_changed", "文件在读取期间变大")
    return sha.hexdigest()


def read_index(parent, name):
    try:
        with open_at(parent, name) as fd:
            info = os.fstat(fd)
            require(
                info.st_size <= INDEX_BYTES,
                "destination_conflict",
                "Drive 清单已被替换",
            )
            with os.fdopen(os.dup(fd), "rb") as source:
                data = source.read(INDEX_BYTES + 1)
            require(
                len(data) == info.st_size
                and fingerprint(os.fstat(fd)) == fingerprint(info),
                "destination_conflict",
                "Drive 清单在读取期间变动",
            )
            return data
    except FileNotFoundError:
        return None
    except Fault as exc:
        raise Fault("destination_conflict", "Drive 清单不是可读的普通文件") from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Fault("destination_conflict", "Drive 清单路径包含链接") from exc
        raise


def verify_object(parent, name, size, sha, known=None):
    try:
        with open_at(parent, name) as fd:
            info = fingerprint(os.fstat(fd))
            require(
                info[2] == size, "destination_conflict", "Drive 中存在同名异内容文件"
            )
            if info != known:
                require(
                    copy_bytes(fd, None, size) == sha
                    and fingerprint(os.fstat(fd)) == info,
                    "destination_conflict",
                    "Drive 文件校验失败",
                )
            return info
    except FileNotFoundError:
        return None
    except Fault as exc:
        raise Fault(
            "destination_conflict", "Drive 文件与记录不符，请在本机核对"
        ) from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Fault("destination_conflict", "Drive 文件路径包含链接") from exc
        raise


@contextmanager
def staged(parent, name, write):
    # Names are reserved per publication and can survive a killed publisher.
    with suppress(FileNotFoundError):
        with open_at(parent, name) as old:
            require(
                os.fstat(old).st_uid == os.getuid(),
                "stage_unavailable",
                "暂存文件不可用",
            )
        os.unlink(name, dir_fd=parent)
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        mode=0o600,
        dir_fd=parent,
    )
    try:
        with os.fdopen(fd, "wb") as output:
            result = write(output)
            output.flush()
            os.fsync(output.fileno())
        yield result
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent)


def rename_exclusive(source, src_fd, name, dst_fd):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        operation, flags = "renameatx_np", 0x00000004  # RENAME_EXCL
    else:
        operation, flags = "renameat2", 1  # RENAME_NOREPLACE
    rename = getattr(libc, operation, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "Exclusive rename unavailable")
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(source), dst_fd, os.fsencode(name), flags):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def install_file(
    src_fd, source, dst_fd, name, mirror, fallback, authorize, *, replace=False
):
    def move(fd):
        authorize()
        with open_at(fd, source):
            if replace:
                os.replace(source, name, src_dir_fd=fd, dst_dir_fd=dst_fd)
            else:
                rename_exclusive(source, fd, name, dst_fd)

    try:
        move(src_fd)
        return
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EPERM):
            raise
        require(
            fallback, "stage_unavailable", "请设置同一 Drive 账号下未共享的暂存目录"
        )
    with drive_root(fallback) as staging_fd, drive_root(mirror) as shared_fd:
        shared, private = os.fstat(shared_fd), os.fstat(staging_fd)
        require(
            (shared.st_dev, shared.st_ino) != (private.st_dev, private.st_ino),
            "destination_conflict",
            "暂存目录必须位于共享目录之外",
        )
        authorize()
        with open_at(src_fd, source) as original:
            size = os.fstat(original).st_size
            with staged(
                staging_fd, source, lambda out: copy_bytes(original, out, size)
            ):
                move(staging_fd)
