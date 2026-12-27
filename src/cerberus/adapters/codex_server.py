"""Asking Codex itself who is signed in and what is left, through its app server.

The answers hold an email address and more. Only what is in Answer leaves this
module, and error reasons are written here.
"""

import json
import os
import selectors
import subprocess
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from cerberus.adapters.base import parse_record, text_value
from cerberus.adapters.query import UsageError, signal_group, started
from cerberus.models import Account

_ARGV = ("codex", "app-server")
# May be sent to OpenAI, so it does not say what is asking.
_CLIENT = {"clientInfo": {"name": "local-cli", "version": "0"}}
_MOST_READ = 1 << 20  # bytes, in one conversation
_CHUNK = 1 << 16
_CLOSE_WAIT = 0.5
_NOT_UNDERSTOOD = "could not read codex's answer"


class ServerError(Exception):
    """Why Codex gave no answer, in words safe to show."""


@dataclass(frozen=True)
class Answer:
    signed_in: bool
    account_id: str | None
    rate_limits: dict | None


def _wait_readable(fd: int, timeout: float) -> bool:
    """Wait until fd is readable or timeout expires, without select's FD cap."""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return bool(selector.select(timeout))


class _Conversation:
    """One request at a time, with a deadline and a size limit for all of them."""

    def __init__(self, process: subprocess.Popen, deadline: float):
        self._process = process
        self._deadline = deadline
        self._lines: deque[bytes] = deque()
        self._partial = b""
        self._size = 0

    def send(self, message: dict) -> None:
        data = memoryview(json.dumps(message).encode() + b"\n")
        try:
            while data:
                written = self._process.stdin.write(data)
                if not written:
                    raise ServerError("codex ended without an answer")
                data = data[written:]
        except OSError:
            raise ServerError("codex ended without an answer") from None

    def request(self, number: int, method: str, params: dict) -> dict:
        """The result. Notifications and answers to anything else are ignored."""
        self.send({"id": number, "method": method, "params": params})
        while True:
            message = parse_record(self._line())
            if message is None:
                raise ServerError(_NOT_UNDERSTOOD)
            found = message.get("id")
            # A message with a method is Codex's own, whatever its id.
            if type(found) is int and found == number and "method" not in message:
                break
        if message.get("error") is not None:
            raise ServerError("codex reported an error")
        result = message.get("result")
        if not isinstance(result, dict):
            raise ServerError(_NOT_UNDERSTOOD)
        return result

    def _line(self) -> bytes:
        while not self._lines:
            *whole, self._partial = (self._partial + self._read()).split(b"\n")
            self._lines.extend(whole)
        return self._lines.popleft()

    def _read(self) -> bytes:
        try:
            output = self._process.stdout.fileno()
            left = self._deadline - time.monotonic()
            if left <= 0 or not _wait_readable(output, left):
                raise ServerError("timed out")
            chunk = os.read(output, _CHUNK)
        except (OSError, ValueError):
            raise ServerError("codex ended without an answer") from None
        if not chunk:
            raise ServerError("codex ended without an answer")
        self._size += len(chunk)
        if self._size > _MOST_READ:
            raise ServerError("codex's answer is too long")
        return chunk


def _end(process: subprocess.Popen) -> None:
    """Let the server end by itself for a moment, then kill its whole group.

    Its output closing is how its end is noticed: waiting for the process would
    free its number, and then its group could no longer be killed safely.
    """
    try:
        try:
            process.stdin.close()
            output = process.stdout.fileno()
            deadline = time.monotonic() + _CLOSE_WAIT
            while (left := deadline - time.monotonic()) > 0:
                if _wait_readable(output, left) and not os.read(output, _CHUNK):
                    break
        except (OSError, ValueError):
            pass
    finally:
        signal_group(process)


def _converse(conversation: _Conversation) -> Answer:
    conversation.request(1, "initialize", _CLIENT)
    conversation.send({"method": "initialized"})
    result = conversation.request(2, "account/read", {"refreshToken": False})
    if "account" not in result:
        raise ServerError(_NOT_UNDERSTOOD)
    person = result["account"]
    if person is None:
        return Answer(False, None, None)
    if not isinstance(person, dict):
        raise ServerError(_NOT_UNDERSTOOD)
    if person.get("type") != "chatgpt":
        return Answer(True, None, None)  # such as an API key, which names nobody
    result = conversation.request(3, "account/rateLimits/read", {})
    limits = result.get("rateLimits")
    return Answer(
        True,
        text_value(result.get("accountId")),
        limits if isinstance(limits, dict) else None,
    )


def _check_env(account: Account, env: Mapping[str, str]) -> None:
    """Asking in another account's folder would name the wrong person."""
    folder = env.get("CODEX_HOME", str(Path.home() / ".codex"))
    if folder != str(account.home):
        raise ServerError("the environment is not this account's")


def ask(account: Account, env: Mapping[str, str], timeout: float = 15) -> Answer:
    """Who is signed in to the account, whose environment env is, and its limits.

    Raises ServerError if Codex does not say.
    """
    _check_env(account, env)
    deadline = time.monotonic() + timeout
    pipes = {
        "stdin": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,  # nobody reads it, so it could fill up
        "bufsize": 0,
    }
    try:
        with started(_ARGV, env, **pipes) as process:
            try:
                return _converse(_Conversation(process, deadline))
            finally:
                _end(process)
    except UsageError as error:
        raise ServerError(str(error)) from None
