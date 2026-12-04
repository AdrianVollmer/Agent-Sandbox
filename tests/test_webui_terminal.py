import asyncio

from agent_sandbox.webui.terminal import PtyProcess


async def _read_until(pty: PtyProcess, needle: bytes, timeout: float = 5) -> bytes:
    seen = b""
    async with asyncio.timeout(timeout):
        while needle not in seen:
            chunk = await pty.read()
            assert chunk, f"EOF before {needle!r}, got {seen!r}"
            seen += chunk
    return seen


async def test_pty_runs_command_with_terminal_size_and_input() -> None:
    pty = await PtyProcess.spawn(["sh", "-c", "stty size; read line; echo got:$line"], rows=24, cols=80)
    try:
        await _read_until(pty, b"24 80")
        pty.write(b"hello\n")
        await _read_until(pty, b"got:hello")
        async with asyncio.timeout(5):
            while await pty.read():
                pass
    finally:
        await pty.close()


async def test_pty_resize_signals_the_process() -> None:
    script = 'trap "stty size" WINCH; echo ready; while :; do sleep 0.05; done'
    pty = await PtyProcess.spawn(["sh", "-c", script], rows=24, cols=80)
    try:
        await _read_until(pty, b"ready")
        pty.resize(rows=30, cols=100)
        await _read_until(pty, b"30 100")
    finally:
        await pty.close()


async def test_close_terminates_the_process() -> None:
    pty = await PtyProcess.spawn(["sleep", "30"], rows=24, cols=80)
    await pty.close()
    assert pty.returncode is not None
