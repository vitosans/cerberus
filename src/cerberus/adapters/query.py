"""Asking a tool what is left, and reading the numbers in its answer.

Error reasons are written here and in the adapters: a tool's own output is
never passed on, as it could hold anything.
"""

import math
import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime
from pathlib import Path
from typing import IO

USAGE_TIMEOUT = 30.0
_DRAIN_WAIT = 1.0
_CHUNK = 65536
_END_CHECK = 0.05  # seconds between looks at whether a program has ended


class UsageError(Exception):
    """Why the limits could not be read, in words safe to show."""


def state_folder() -> Path:
    """Cerberus's own private folder, made if it is missing. Raises OSError."""
    folder = Path.home() / ".local" / "state" / "cerberus"
    created = not folder.exists()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created:
        folder.chmod(0o700)
    return folder


def usage_folder() -> Path:
    """An empty folder of Cerberus's own to run the tools in."""
    try:
        folder = state_folder() / "usage-cwd"
        created = not folder.exists()
        folder.mkdir(mode=0o700, exist_ok=True)
        if created:
            folder.chmod(0o700)
    except OSError:
        raise UsageError("cannot make the folder to run in") from None
    return folder


def _empty(folder: Path) -> None:
    """Raises OSError, also if the folder is a link: that is not Cerberus's own."""
    if folder.is_symlink():
        raise OSError("the folder is a link")
    with os.scandir(folder) as entries:
        for entry in list(entries):
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)


@contextmanager
def emptied_usage_folder() -> Iterator[Path]:
    """The folder that the tools run in, without what one left there, before and
    after. Raises UsageError if it cannot be emptied before."""
    folder = usage_folder()
    try:
        _empty(folder)
    except OSError:
        raise UsageError("cannot empty the folder to run in") from None
    try:
        yield folder
    finally:
        with suppress(OSError):  # the next one tries again
            _empty(folder)


def signal_group(process: subprocess.Popen) -> None:
    """Kill the process and everything in its group, unless it was reaped."""
    if process.returncode is not None:
        return  # reaped, so its number may be someone else's by now
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # already ended, which macOS reports as not permitted


class Children:
    """The process groups of running tools, so that all can be killed at once."""

    def __init__(self) -> None:
        # Reentrant, as a signal can arrive while the main thread is in kill_all.
        self._lock = threading.RLock()
        self._live: set[subprocess.Popen] = set()
        self._killing = False

    def start(self, spawn: Callable[[], subprocess.Popen]) -> subprocess.Popen:
        """Raises UsageError, having started nothing, once the kill has begun."""
        # Spawning under the lock leaves no moment at which a child is unknown.
        with self._lock:
            if self._killing:
                raise UsageError("timed out")
            process = spawn()
            self._live.add(process)
        return process

    def forget(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._live.discard(process)

    @property
    def killed(self) -> bool:
        """Whether kill_all was called, after which nothing more can start."""
        return self._killing

    def kill_all(self) -> None:
        with self._lock:
            self._killing = True
            live = tuple(self._live)
        for process in live:
            signal_group(process)


_thread = threading.local()


def track_in(children: Children) -> None:
    """Record in children whatever this thread starts from now on."""
    _thread.children = children


@contextmanager
def killed_on_signals(children: Children) -> Iterator[None]:
    """Kill the children before a signal that ends the program has its effect.

    For SIGINT too: the KeyboardInterrupt it raises can surface anywhere, even
    where it is lost. Only the main thread may set handlers. An ignored signal
    stays ignored.
    """
    previous = {}

    def stop(signum: int, _frame: object) -> None:
        # Waits for a tool that another thread is starting, to kill it too.
        children.kill_all()
        signal.signal(signum, previous[signum])
        signal.raise_signal(signum)

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                handler = signal.getsignal(signum)
                if handler not in (signal.SIG_IGN, None):
                    previous[signum] = handler
                    signal.signal(signum, stop)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _kill_group(process: subprocess.Popen) -> None:
    signal_group(process)
    try:
        process.communicate(timeout=_DRAIN_WAIT)
    except subprocess.TimeoutExpired:
        # Something that left the group still holds the output open.
        process.kill()


def _stop_reading(process: subprocess.Popen) -> None:
    """Kill the group without reading the rest of what it prints.

    Something that left the group could print without end.
    """
    signal_group(process)
    process.stdout.close()
    try:
        process.wait(_DRAIN_WAIT)
    except subprocess.TimeoutExpired:
        process.kill()


def _spawn(
    argv: Sequence[str], env: Mapping[str, str], pipes: dict
) -> subprocess.Popen:
    name, folder = argv[0], usage_folder()
    child_env = {k: v for k, v in env.items() if k != "OLDPWD"}
    try:
        return subprocess.Popen(
            list(argv),
            env={**child_env, "PWD": str(folder)},
            cwd=folder,
            stdout=subprocess.PIPE,
            process_group=0,
            **pipes,
        )
    except FileNotFoundError:
        raise UsageError(f"{name} is not installed or not on PATH") from None
    except OSError:
        raise UsageError(f"cannot start {name}") from None


@contextmanager
def started(
    argv: Sequence[str], env: Mapping[str, str], **pipes: int | IO[bytes]
) -> Iterator[subprocess.Popen]:
    """The program in its own group, among the children this thread records in.

    pipes are options for Popen. The caller has to end the program. Where
    nobody records children, a signal that ends Cerberus kills it too.
    """
    shared = getattr(_thread, "children", None)
    children = shared or Children()
    with nullcontext() if shared else killed_on_signals(children):
        process = children.start(lambda: _spawn(argv, env, pipes))
        try:
            yield process
        finally:
            children.forget(process)
            process.__exit__(None, None, None)


def _read_at_most(process: subprocess.Popen, most: int, timeout: float) -> bytes:
    """What the program printed by the time it ended.

    Raises TimeoutExpired if that takes too long, UsageError if it is too much.
    """
    deadline = time.monotonic() + timeout
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not selector.select(left):
                raise subprocess.TimeoutExpired(process.args, timeout)
            chunk = os.read(process.stdout.fileno(), _CHUNK)
            if not chunk:
                break
            output += chunk
            if len(output) > most:
                raise UsageError(f"{process.args[0]} printed too much")
    process.wait(max(0, deadline - time.monotonic()))
    return bytes(output)


def run_tool(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    most_output: int | None = None,
) -> bytes:
    """What the program printed, if it exited with 0 in time.

    It is killed once it has printed more than most_output bytes, if given.
    """
    pipes = {"stdin": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    kill = _kill_group if most_output is None else _stop_reading
    with started(argv, env, **pipes) as process:
        try:
            if most_output is None:
                output, _ = process.communicate(timeout=timeout)
            else:
                output = _read_at_most(process, most_output, timeout)
        except subprocess.TimeoutExpired:
            kill(process)
            raise UsageError("timed out") from None
        except BaseException:
            kill(process)
            raise
    if process.returncode != 0:
        raise UsageError(f"{argv[0]} exited with status {process.returncode}")
    return output


def _has_ended(process: subprocess.Popen) -> bool:
    """Without reaping it where that is possible, as its number stays its own."""
    if not hasattr(os, "waitid"):  # macOS before Python 3.13
        return process.poll() is not None
    options = os.WEXITED | os.WNOWAIT | os.WNOHANG
    return os.waitid(os.P_PID, process.pid, options) is not None


def _kill_rest(process: subprocess.Popen) -> None:
    """Kill what is left of its group, right after it was seen to have ended."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def _read_to_the_end(process: subprocess.Popen, most: int, timeout: float) -> bytes:
    """What the program printed until it ended itself, whatever else still holds
    its output open. The rest of its group is killed then.

    Raises TimeoutExpired if that takes too long, UsageError if it is too much.
    """
    deadline = time.monotonic() + timeout
    output, is_open, has_ended = bytearray(), True, False
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            if not has_ended and _has_ended(process):
                has_ended = True
                _kill_rest(process)
            if not has_ended and time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(process.args, timeout)
            # All that it printed is there by the time it has ended.
            pause = 0 if has_ended else _END_CHECK
            if not is_open:
                time.sleep(pause)
            elif selector.select(pause):
                chunk = os.read(process.stdout.fileno(), _CHUNK)
                output += chunk
                is_open = bool(chunk)
                if len(output) > most:
                    raise UsageError(f"{process.args[0]} printed too much")
                continue
            if has_ended:
                return bytes(output)


def run_on_input(
    argv: Sequence[str],
    env: Mapping[str, str],
    given: IO[bytes],
    timeout: float,
    most_output: int,
) -> bytes:
    """Like run_tool, for a program that reads an open file as its input.

    Nothing that it started in its group outlives it.
    """
    with started(argv, env, stdin=given, stderr=subprocess.DEVNULL) as process:
        try:
            output = _read_to_the_end(process, most_output, timeout)
        except subprocess.TimeoutExpired:
            raise UsageError("timed out") from None
        finally:
            _stop_reading(process)
    if process.returncode != 0:
        raise UsageError(f"{argv[0]} exited with status {process.returncode}")
    return output


def number(value: object) -> float | None:
    """The value if it is a finite number, which true and false are not."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # a whole number too large to be one of ours
        return None


def percent(value: float) -> float:
    return min(100, max(0, value))


def reset_text(epoch: float) -> str | None:
    """The time in local words, or None if it is no time."""
    try:
        time = datetime.fromtimestamp(epoch).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    return f"{time:%b} {time.day} {time:%H:%M}"
