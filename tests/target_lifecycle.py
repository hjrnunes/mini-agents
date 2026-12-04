"""Start and stop processes from tests, each in a session of its own."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class Process:
    """One started command, in a session of its own like a run's service."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        log: Path | None = None,
    ) -> None:
        output = log.open("wb") if log is not None else subprocess.DEVNULL
        try:
            self.popen = subprocess.Popen(
                list(command),
                cwd=ROOT,
                env={**os.environ, **(env or {})},
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            if log is not None:
                output.close()  # type: ignore[union-attr]

    @property
    def pid(self) -> int:
        return self.popen.pid

    def wait_serving(self, port: int, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.popen.poll() is None, (
                f"exited with {self.popen.returncode} before serving :{port}"
            )
            if listening(port):
                return
            time.sleep(0.2)
        self.kill()
        raise AssertionError(f"nothing listened on :{port} within {timeout:.0f}s")

    def group(self) -> list[int]:
        """Return the pids of the process group the command started."""
        result = subprocess.run(
            ["pgrep", "-g", str(self.pid)], capture_output=True, text=True, check=False
        )
        return [int(pid) for pid in result.stdout.split()]

    def stop(self, timeout: float = 30.0) -> int:
        """Send SIGTERM and wait; the process must exit on it."""
        if self.popen.poll() is None:
            self.popen.send_signal(signal.SIGTERM)
        try:
            code = self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            raise AssertionError(f"pid {self.pid} ignored SIGTERM for {timeout:.0f}s")
        return code

    def kill(self) -> None:
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.popen.wait()

    def group_is_gone(self, timeout: float = 15.0) -> bool:
        """Whether no process of the command's group is left."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.killpg(self.pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        return False


def start_target(domain: str, *, log: Path | None = None) -> tuple[Process, int]:
    """Start a domain's MCP server over SSE on a free loopback port."""
    port = free_port()
    command = [
        sys.executable, "-m", "mini_agents", "--domain", domain,
        "--host", "127.0.0.1", "--port", str(port), "--transport", "sse",
    ]
    process = Process(command, log=log)
    process.wait_serving(port, timeout=60)
    return process, port


def start_gateway(
    *,
    domain: str,
    mcp_url: str,
    model: str,
    model_url: str,
    model_key: str,
    log: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    extra_args: Sequence[str] = (),
) -> tuple[Process, int]:
    """Start the gateway for one tool server, with the model profile filled in."""
    port = free_port()
    command = [
        sys.executable, "-m", "mini_agents.kernel.gateway",
        "--connector", domain, "--mcp-url", mcp_url, "--port", str(port),
        *extra_args,
    ]
    environment = {
        "OPENAI_BASE_URL": model_url,
        "OPENAI_API_KEY": model_key,
        "MODEL_ID": model,
        **(extra_env or {}),
    }
    process = Process(command, env=environment, log=log)
    process.wait_serving(port, timeout=180)
    return process, port
