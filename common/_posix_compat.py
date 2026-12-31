"""Cross-platform compatibility shim for POSIX-only pwd/grp modules.

On Linux/POSIX platforms the standard library modules are imported untouched.
On Windows (e.g. local unit-test runs), lightweight compatible modules are
registered into ``sys.modules`` only when missing so ``mock.patch("pwd.getpwall")``
and similar hooks work identically across platforms.
"""

from collections import namedtuple
import sys
import types

try:
    import pwd as _pwd  # type: ignore
except ImportError:
    _PasswdBase = namedtuple(
        "_PasswdBase",
        ["pw_name", "pw_passwd", "pw_uid", "pw_gid", "pw_gecos", "pw_dir", "pw_shell"],
    )

    class struct_passwd(_PasswdBase):
        def __new__(cls, sequence):
            return super().__new__(cls, *sequence)

    def _missing_pwd_all():
        return []

    def _missing_pwd_nam(name):
        raise KeyError(name)

    def _missing_pwd_uid(uid):
        raise KeyError(uid)

    _pwd = types.ModuleType("pwd")
    _pwd.struct_passwd = struct_passwd
    _pwd.getpwall = _missing_pwd_all
    _pwd.getpwnam = _missing_pwd_nam
    _pwd.getpwuid = _missing_pwd_uid
    sys.modules.setdefault("pwd", _pwd)

try:
    import grp as _grp  # type: ignore
except ImportError:
    _GroupBase = namedtuple(
        "_GroupBase",
        ["gr_name", "gr_passwd", "gr_gid", "gr_mem"],
    )

    class struct_group(_GroupBase):
        def __new__(cls, sequence):
            return super().__new__(cls, *sequence)

    def _missing_grp_all():
        return []

    def _missing_grp_nam(name):
        raise KeyError(name)

    def _missing_grp_gid(gid):
        raise KeyError(gid)

    _grp = types.ModuleType("grp")
    _grp.struct_group = struct_group
    _grp.getgrall = _missing_grp_all
    _grp.getgrnam = _missing_grp_nam
    _grp.getgrgid = _missing_grp_gid
    sys.modules.setdefault("grp", _grp)

pwd = _pwd
grp = _grp
