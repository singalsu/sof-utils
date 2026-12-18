# SPDX-License-Identifier: BSD-3-Clause
"""Command execution on the measured device, locally or over SSH."""

from __future__ import annotations

import shlex
import subprocess
from typing import List, Optional, Sequence


class TargetError(RuntimeError):
    """Raised when a command on the target fails."""


class Target:
    """Runs commands locally or on ``ssh`` host, e.g. root@dut."""

    def __init__(self, ssh: Optional[str] = None, timeout: float = 30.0):
        self.ssh = ssh
        self.timeout = timeout

    @property
    def name(self) -> str:
        """Human readable target name."""
        return self.ssh or "local"

    def argv(self, cmd: Sequence[str]) -> List[str]:
        """Return the argv that runs ``cmd`` on the target."""
        if self.ssh:
            return ["ssh", "-o", "BatchMode=yes", self.ssh, shlex.join(cmd)]
        return list(cmd)

    def run(self, cmd: Sequence[str], check: bool = True, input_bytes: Optional[bytes] = None,
            timeout: Optional[float] = None) -> subprocess.CompletedProcess:
        """Run ``cmd`` and return the completed process with bytes output."""
        try:
            p = subprocess.run(self.argv(cmd), input=input_bytes, capture_output=True,
                               timeout=timeout or self.timeout, check=False)
        except FileNotFoundError as e:
            raise TargetError(f"{cmd[0]}: command not found") from e
        except subprocess.TimeoutExpired as e:
            raise TargetError(f"Timeout: {shlex.join(cmd)}") from e
        if check and p.returncode != 0:
            err = p.stderr.decode(errors="replace").strip()
            raise TargetError(f"Command failed ({p.returncode}): {shlex.join(cmd)}\n{err}")
        return p

    def text(self, cmd: Sequence[str], check: bool = True) -> str:
        """Run ``cmd`` and return stdout and stderr as text."""
        p = self.run(cmd, check=check)
        return (p.stdout + p.stderr).decode(errors="replace")

    def popen(self, cmd: Sequence[str], stdin=None) -> subprocess.Popen:
        """Start ``cmd`` with stdout and stderr pipes."""
        return subprocess.Popen(self.argv(cmd), stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)

    def read_file(self, path: str) -> str:
        """Return a text file of the target, empty if it cannot be read."""
        p = self.run(["cat", path], check=False)
        return p.stdout.decode(errors="replace") if p.returncode == 0 else ""

    def read_file_if_exists(self, path: str) -> str:
        """Return a text file of the target, empty if it does not exist.
        Unlike :meth:`read_file`, raise :class:`TargetError` if the file
        exists but cannot be read or if the target cannot be reached, so a
        caller can tell a missing file from a failed read."""
        # Only cat's ENOENT error is a missing file. A "test -e" would also
        # be false for a file in a directory that cannot be searched. SSH
        # fails with 255, also if its own messages say "No such file".
        p = self.run(["env", "LC_ALL=C", "cat", "--", path], check=False)
        if p.returncode == 0:
            return p.stdout.decode(errors="replace")
        err = p.stderr.decode(errors="replace").strip()
        if p.returncode == 1 and "No such file or directory" in err:
            return ""
        raise TargetError(f"Cannot read {path} ({p.returncode}): {err}")

    def write_file(self, path: str, data: bytes) -> None:
        """Write ``data`` to ``path`` on the target."""
        self.run(["sh", "-c", f"cat > {shlex.quote(path)}"], input_bytes=data)

    def write_temp_file(self, data: bytes) -> str:
        """Write ``data`` to a new unique temporary file on the target, created
        with mktemp so that it is not shared with other users or runs.
        Returns its path, remove it with :meth:`remove`."""
        # No suffix after the X characters, BusyBox mktemp does not allow it
        path = self.run(["mktemp", "/tmp/sof-eq-XXXXXXXX"]).stdout.decode().strip()
        if not path.startswith("/tmp/sof-eq-"):
            raise TargetError(f"mktemp returned an unexpected path: {path!r}")
        try:
            self.write_file(path, data)
        except TargetError:
            self.remove(path)
            raise
        return path

    def remove(self, path: str) -> None:
        """Remove ``path`` on the target, errors ignored."""
        self.run(["rm", "-f", path], check=False)
