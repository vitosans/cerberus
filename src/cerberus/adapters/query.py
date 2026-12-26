"""Asking a tool what is left, and reading the numbers in its answer.

Error reasons are written here and in the adapters: a tool's own output is
never passed on, as it could hold anything.
"""

import math
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

USAGE_TIMEOUT = 30.0
_DRAIN_WAIT = 1.0


class UsageError(Exception):
    """Why the limits could not be read, in words safe to show."""


def usage_folder() -> Path:
    """An empty folder of Cerberus's own to run the tools in."""
    state = Path.home() / ".local" / "state" / "cerberus"
    folder = state / "usage-cwd"
    try:
        for private in (state, folder):
            private.mkdir(mode=0o700, parents=True, exist_ok=True)
            private.chmod(0o700)
    except OSError:
        raise UsageError("cannot make the folder to run in") from None
    return folder


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        process.communicate(timeout=_DRAIN_WAIT)
    except subprocess.TimeoutExpired:
        # Something that left the group still holds the output open.
        process.kill()


def run_tool(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> bytes:
    """What the program printed, if it exited with 0 in time."""
    name, folder = argv[0], usage_folder()
    child_env = {k: v for k, v in env.items() if k != "OLDPWD"}
    try:
        process = subprocess.Popen(
            list(argv),
            env={**child_env, "PWD": str(folder)},
            cwd=folder,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            process_group=0,
        )
    except FileNotFoundError:
        raise UsageError(f"{name} is not installed or not on PATH") from None
    except OSError:
        raise UsageError(f"cannot start {name}") from None
    with process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            raise UsageError("timed out") from None
        except BaseException:
            _kill_group(process)
            raise
    if process.returncode != 0:
        raise UsageError(f"{name} exited with status {process.returncode}")
    return output


def number(value: object) -> float | None:
    """The value if it is a finite number, which true and false are not."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def percent(value: float) -> float:
    return min(100, max(0, value))


def reset_text(epoch: float) -> str | None:
    """The time in local words, or None if it is no time."""
    try:
        time = datetime.fromtimestamp(epoch).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    return f"{time:%b} {time.day}, {time:%H:%M}"
