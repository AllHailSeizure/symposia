"""Subprocess helper used by the CLI adapters."""

from __future__ import annotations

import asyncio
import errno
from dataclasses import dataclass

from symposia.adapters.base import BackendError


class CommandLineLimitError(BackendError):
    """OS refused process creation due to an argument/command-line length limit."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class SubprocessRunner:
    """Run a command and capture both streams. Nothing is written to our stdout."""

    async def run(
        self,
        args: list[str],
        *,
        cwd: str,
        stdin: str | None,
        timeout: float,
    ) -> CommandResult:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=cwd,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            # POSIX E2BIG and Windows ERROR_FILENAME_EXCED_RANGE (206) are
            # launch failures, not session failures. Avoid a guessed portable
            # threshold: the actual OS decides whether argv can be launched.
            if exc.errno == errno.E2BIG or getattr(exc, "winerror", None) == 206:
                raise CommandLineLimitError(
                    "OS refused CLI launch: command line or path is too long; prompt was not sent. "
                    "Use a backend with verified stdin prompt input (for example Codex), "
                    "or explicitly reduce the supplied context."
                ) from None
            raise
        payload = stdin.encode("utf-8") if stdin is not None else None
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise BackendError(f"Command timed out after {timeout}s: {args[0]}") from None
        return CommandResult(
            returncode=proc.returncode if proc.returncode is not None else 1,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )
