"""Running a command in a pseudo-terminal, for the web UI's shell."""

import asyncio
import contextlib
import fcntl
import logging
import os
import pty
import signal
import struct
import termios
from collections.abc import Sequence
from typing import Self

log = logging.getLogger(__name__)

_READ_SIZE = 65536
_CLOSE_TIMEOUT = 3.0


def _set_size(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PtyProcess:
    """A child process whose stdin, stdout and stderr are one pseudo-terminal.

    The child is not given the terminal as its controlling terminal, so the
    kernel does not deliver SIGWINCH on resize; `resize` sends it instead.
    The container engines' exec commands read the new size from stdin then.
    """

    def __init__(self, process: asyncio.subprocess.Process, master: int) -> None:
        """Wrap a started `process` and the `master` end of its terminal, see `spawn`."""
        self._process = process
        self._master = master
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._closed = False
        asyncio.get_running_loop().add_reader(master, self._on_readable)

    @classmethod
    async def spawn(cls, argv: Sequence[str], *, rows: int, cols: int) -> Self:
        """Start `argv` on a new terminal of the given size."""
        master, slave = pty.openpty()
        try:
            _set_size(master, rows, cols)
            os.set_blocking(master, False)
            process = await asyncio.create_subprocess_exec(
                *argv, stdin=slave, stdout=slave, stderr=slave, start_new_session=True
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        log.debug("Started %s (pid %d) on a %dx%d terminal", argv[0], process.pid, cols, rows)
        return cls(process, master)

    @property
    def returncode(self) -> int | None:
        """Return the exit code once the process has ended."""
        return self._process.returncode

    async def wait(self) -> int:
        """Wait for the process to exit and return its exit code."""
        return await self._process.wait()

    def _on_readable(self) -> None:
        try:
            data = os.read(self._master, _READ_SIZE)
        except BlockingIOError:
            return
        except OSError:
            data = b""  # EIO: every process holding the terminal has exited
        if not data:
            asyncio.get_running_loop().remove_reader(self._master)
        self._chunks.put_nowait(data)

    async def read(self) -> bytes:
        """Return the next output, or b"" once the process has closed the terminal."""
        return await self._chunks.get()

    def write(self, data: bytes) -> None:
        """Send input to the process."""
        view = memoryview(data)
        while view:
            try:
                view = view[os.write(self._master, view) :]
            except BlockingIOError:
                # Keystrokes are small, the terminal buffer drains quickly
                os.set_blocking(self._master, True)
                try:
                    view = view[os.write(self._master, view) :]
                finally:
                    os.set_blocking(self._master, False)

    def resize(self, *, rows: int, cols: int) -> None:
        """Change the terminal size and tell the process."""
        _set_size(self._master, rows, cols)
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.send_signal(signal.SIGWINCH)

    async def close(self) -> None:
        """Hang up, wait briefly for the process to exit, then kill it."""
        if self._closed:
            return
        self._closed = True
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.send_signal(signal.SIGHUP)
            try:
                await asyncio.wait_for(self._process.wait(), _CLOSE_TIMEOUT)
            except TimeoutError:
                log.warning("Shell process %d ignored SIGHUP, killing it", self._process.pid)
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
                await self._process.wait()
        asyncio.get_running_loop().remove_reader(self._master)
        os.close(self._master)
        log.debug("Shell process %d exited with %s", self._process.pid, self._process.returncode)
