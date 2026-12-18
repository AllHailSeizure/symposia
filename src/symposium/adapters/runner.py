"""Subprocess helper used by the CLI adapters."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from symposium.adapters.base import BackendError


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
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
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
