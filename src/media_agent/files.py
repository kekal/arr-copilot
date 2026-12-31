"""A new name for a file that never writes over another one."""

import ctypes
import errno
import os
from pathlib import Path

_libc = ctypes.CDLL(None, use_errno=True)
AT_FDCWD, RENAME_NOREPLACE = -100, 1


def rename(old: str | Path, new: str | Path) -> None:
    """os.rename silently replaces the file that has the new name. This one raises FileExistsError."""
    if hasattr(_libc, "renameat2"):
        if _libc.renameat2(AT_FDCWD, os.fsencode(old), AT_FDCWD, os.fsencode(new), RENAME_NOREPLACE) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.EINVAL, errno.ENOSYS):
            raise OSError(code, os.strerror(code), str(new))
    # The file system cannot do it in one step, so there is a moment between the look and the change.
    if os.path.lexists(new):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(new))
    os.rename(old, new)
