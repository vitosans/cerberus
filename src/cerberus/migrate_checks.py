"""Whether Claude is running, which nothing may be moved under."""

import os
import subprocess
import sys
from pathlib import Path

from cerberus.adapters.claude import running
from cerberus.migrate_files import MigrationError
from cerberus.models import Account

_PROC = Path("/proc")
_NAME = "claude"
_PS_TIMEOUT = 10
_RUNTIMES = {b"node", b"bun", b"deno"}


def _is_zombie(folder: Path) -> bool:
    try:
        stat = (folder / "stat").read_bytes()
    except OSError:
        return False
    fields = stat.rpartition(b")")[2].split()
    return bool(fields and fields[0] in (b"Z", b"X"))


def _is_claude_argv(argv: list[bytes]) -> bool:
    if not argv:
        return False
    program = argv[0]
    base = os.path.basename(program)
    if base == _NAME.encode() or b"/claude/versions/" in program:
        return True
    if base in _RUNTIMES and len(argv) > 1:
        script = argv[1]
        return os.path.basename(script) == _NAME.encode() or b"claude-code/" in script
    return False


def _named_claude(folder: Path) -> bool:
    """Whether the process was started, or calls itself, claude."""
    if _is_zombie(folder):
        return False
    if (folder / "comm").read_bytes().strip() == _NAME.encode():
        return True
    argv = [arg for arg in (folder / "cmdline").read_bytes().split(b"\0") if arg]
    return _is_claude_argv(argv)


def _from_proc() -> list[int]:
    found = []
    for folder in _PROC.iterdir():
        if not folder.name.isdecimal():
            continue
        try:
            if folder.stat().st_uid == os.getuid() and _named_claude(folder):
                found.append(int(folder.name))
        except (FileNotFoundError, ProcessLookupError):
            continue  # ended meanwhile
    return found


def _from_ps() -> list[int]:
    listing = subprocess.run(
        ["ps", "-U", str(os.getuid()), "-o", "pid=", "-o", "args="],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=_PS_TIMEOUT,
        check=True,
    ).stdout
    rows = [line.split(None, 1) for line in listing.splitlines() if line.strip()]
    return [
        int(row[0])
        for row in rows
        if len(row) == 2
        and _is_claude_argv(
            [part.encode("utf-8", "replace") for part in row[1].split()]
        )
    ]


def claude_processes() -> list[int]:
    """This user's processes named claude, whatever account they are on."""
    try:
        linux = sys.platform.startswith("linux")
        return sorted(_from_proc() if linux else _from_ps())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise MigrationError(f"cannot tell whether Claude is running: {error}") from (
            error
        )


def refuse_while_claude_runs(*accounts: Account) -> None:
    found = set(claude_processes())
    for account in accounts:
        try:
            found |= set(running(account))
        except OSError as error:
            raise MigrationError(
                f"cannot tell whether Claude is running on {account.name}: {error}"
            ) from error
    if found:
        listed = ", ".join(map(str, sorted(found)))
        raise MigrationError(
            f"Claude is running (process IDs: {listed}). Close every Claude "
            "session, including the background service, and try again."
        )
