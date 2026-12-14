"""Daemon lifecycle management — download, start, health check, stop."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import logging
import os
import platform
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

import grpc
import httpx

from agentanycast._generated.agentanycast.v1 import node_service_pb2, node_service_pb2_grpc
from agentanycast.exceptions import DaemonConnectionError, DaemonNotFoundError, DaemonStartError

logger = logging.getLogger(__name__)

# GitHub release URL pattern
_RELEASE_URL = (
    "https://github.com/agentanycast/agentanycast-node/releases/download/"
    "v{version}/agentanycastd-{os}-{arch}"
)

_PLATFORM_MAP = {
    ("Darwin", "arm64"): ("darwin", "arm64"),
    ("Darwin", "x86_64"): ("darwin", "amd64"),
    ("Linux", "x86_64"): ("linux", "amd64"),
    ("Linux", "aarch64"): ("linux", "arm64"),
    ("Windows", "AMD64"): ("windows", "amd64"),
}

_DEFAULT_BASE = Path.home() / ".agentanycast"

# Daemon binary version — independent of the SDK package version.
# Update this when a new agentanycast-node release is published.
_DEFAULT_DAEMON_VERSION = "0.7.2"


# Pinned from the node release's checksums.txt and GitHub asset digests.
_RELEASE_SHA256 = {
    ("0.7.2", "darwin", "amd64"): (
        "6966dc390898b9bb4a2d760ab6c1e2c1c69ec923755ce75d313214812ff902ac"
    ),
    ("0.7.2", "darwin", "arm64"): (
        "b01f5ea2b302a762b42d78773859ba36b3e7a500ed08111442a3fe32f69cf9e0"
    ),
    ("0.7.2", "linux", "amd64"): "c6fb41049f2b25b9f109b07073fd90f87a44e0e85b932c5646c37f4b2cd2df82",
    ("0.7.2", "linux", "arm64"): "8ffc9122dd4d5ade67a08f4a47415c9c15c518407a7417548dec8d485d38ac00",
}


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as binary:
        for chunk in iter(lambda: binary.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _detect_platform() -> tuple[str, str]:
    """Detect OS and architecture, mapped to Go naming conventions."""
    system = platform.system()
    machine = platform.machine()
    key = (system, machine)
    if key not in _PLATFORM_MAP:
        raise DaemonNotFoundError(
            f"Unsupported platform: {system}/{machine}.\n"
            "\n"
            "Supported: macOS (arm64/x86_64), Linux (x86_64/aarch64), Windows (AMD64).\n"
            "\n"
            "To build from source:\n"
            "  git clone https://github.com/agentanycast/agentanycast-node\n"
            "  cd agentanycast-node && make build\n"
            "  export PATH=$PWD/bin:$PATH"
        )
    return _PLATFORM_MAP[key]


class DaemonManager:
    """Manages the agentanycastd daemon process lifecycle.

    Responsibilities:
    - Locate or download the daemon binary
    - Start the daemon subprocess
    - Health check via gRPC
    - Stop daemon on exit
    """

    def __init__(
        self,
        daemon_bin: str | Path | None = None,
        daemon_version: str | None = None,
        key_path: str | Path | None = None,
        grpc_listen: str | None = None,
        relay: str | None = None,
        log_level: str = "info",
        home: str | Path | None = None,
        transport: str | None = None,
        namespace: str | None = None,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        # Resolve base directory — allows multiple instances with isolated state.
        self._base = Path(home) if home else _DEFAULT_BASE
        self._bin_dir = self._base / "bin"
        self._log_dir = self._base / "logs"

        self._daemon_bin = Path(daemon_bin) if daemon_bin else None
        self._daemon_version = daemon_version or _DEFAULT_DAEMON_VERSION
        self._key_path = str(key_path) if key_path else str(self._base / "key")
        self._grpc_listen = grpc_listen or f"unix://{self._base / 'daemon.sock'}"
        self._relay = relay
        self._log_level = log_level
        self._transport = transport
        self._namespace = namespace
        self._store_path = str(self._base / "data")
        self._process: subprocess.Popen[bytes] | None = None
        self._managed = False  # True if we started the daemon
        self._status_callback = status_callback

    def _emit(self, msg: str) -> None:
        """Send a status message to the callback (if set)."""
        if self._status_callback:
            self._status_callback(msg)

    @property
    def grpc_address(self) -> str:
        """The gRPC address the daemon is listening on."""
        return self._grpc_listen

    @property
    def sock_path(self) -> Path:
        """The UDS path (if using unix://)."""
        if self._grpc_listen.startswith("unix://"):
            return Path(self._grpc_listen[7:])
        return self._base / "daemon.sock"

    def _find_binary(self) -> Path:
        """Find the daemon binary, checking explicit path, PATH, and default location."""
        if self._daemon_bin and self._daemon_bin.exists():
            return self._daemon_bin

        # Check PATH
        found = shutil.which("agentanycastd")
        if found:
            return Path(found)

        # Check default install location
        default_bin = self._bin_dir / "agentanycastd"
        if default_bin.exists():
            return default_bin

        cached, expected = self._release_binary()
        if cached.is_file() and _file_digest(cached) == expected:
            return cached

        raise DaemonNotFoundError(
            "agentanycastd binary not found.\n"
            "\n"
            "The SDK downloads it automatically on first use. If that failed:\n"
            "  1. Check your internet connection\n"
            "  2. Manual download: https://github.com/agentanycast/agentanycast-node/releases\n"
            f"  3. Place the binary in {self._bin_dir}/ or on your PATH\n"
            "  4. Or build from source: https://github.com/agentanycast/agentanycast-node#building"
        )

    def _release_binary(self) -> tuple[Path, str]:
        system, arch = _detect_platform()
        expected = _RELEASE_SHA256.get((self._daemon_version, system, arch))
        if expected is None:
            raise DaemonNotFoundError(
                f"No pinned download for daemon v{self._daemon_version} ({system}/{arch}). "
                "Supply a verified local binary via daemon_bin or PATH."
            )
        name = f"agentanycastd-{self._daemon_version}-{system}-{arch}"
        return self._bin_dir / name, expected

    async def download_binary(self) -> Path:
        """Publish only a complete, digest-verified binary to the managed cache."""
        dest, expected = self._release_binary()
        os_name, arch = _detect_platform()
        url = _RELEASE_URL.format(version=self._daemon_version, os=os_name, arch=arch)
        self._bin_dir.mkdir(parents=True, exist_ok=True)
        self._emit(f"Downloading daemon (v{self._daemon_version})...")
        with TemporaryDirectory(dir=self._bin_dir) as staging:
            temporary = Path(staging) / dest.name
            try:
                await self._stream_release(url, temporary)
            except httpx.HTTPError as exc:
                raise DaemonNotFoundError(
                    f"Failed to download daemon from {url}: {type(exc).__name__}"
                ) from exc
            if _file_digest(temporary) != expected:
                raise DaemonNotFoundError(f"Daemon SHA-256 mismatch for {dest.name}")
            temporary.chmod(0o755)
            temporary.replace(dest)
        self._emit("Daemon binary ready.")
        logger.info("Daemon binary downloaded to %s", dest)
        return dest

    async def _stream_release(self, url: str, temporary: Path) -> None:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                total = int(response.headers.get("content-length", 0))
                last_milestone = 0
                with temporary.open("wb") as output:
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        output.write(chunk)
                        if total:
                            milestone = output.tell() * 4 // total * 25
                            if last_milestone < milestone < 100:
                                self._emit(f"Downloading daemon... {milestone}%")
                                last_milestone = milestone

    async def ensure_binary(self) -> Path:
        """Ensure the daemon binary is available, downloading if needed."""
        try:
            return self._find_binary()
        except DaemonNotFoundError:
            return await self.download_binary()

    def _is_daemon_running(self) -> bool:
        """Check if a daemon is already running by testing the UDS."""
        sock = self.sock_path
        return sock.exists()

    async def start(self) -> None:
        """Start the daemon process if not already running."""
        if self._is_daemon_running():
            logger.info("Daemon already running at %s", self._grpc_listen)
            self._emit("Daemon already running.")
            return

        binary = await self.ensure_binary()
        self._emit("Starting daemon...")

        # Prepare log directory
        self._log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self._log_dir / "daemon.log"

        # Build command
        cmd = [
            str(binary),
            f"--key={self._key_path}",
            f"--grpc-listen={self._grpc_listen}",
            f"--log-level={self._log_level}",
        ]

        if self._relay:
            cmd.append(f"--bootstrap-peers={self._relay}")

        if self._transport:
            cmd.append(f"--transport={self._transport}")

        if self._namespace:
            cmd.append(f"--namespace={self._namespace}")

        logger.info("Starting daemon: %s", " ".join(cmd))

        env = {**os.environ, "AGENTANYCAST_STORE_PATH": self._store_path}

        with open(log_file, "a") as lf:
            self._process = subprocess.Popen(
                cmd,
                stdout=lf,
                stderr=lf,
                env=env,
                start_new_session=True,
            )

        self._managed = True

        # Register cleanup
        atexit.register(self.stop_sync)

        # Wait for daemon to be ready (health check)
        await self._wait_ready(timeout=10.0)
        self._emit("Daemon ready.")

    def _read_recent_logs(self, max_lines: int = 20) -> str:
        """Read the last N lines of daemon.log for error diagnostics."""
        log_file = self._log_dir / "daemon.log"
        if not log_file.exists():
            return ""
        try:
            lines = log_file.read_text().splitlines()
            tail = lines[-max_lines:]
            return "\n".join(tail)
        except OSError:
            return ""

    async def _wait_ready(self, timeout: float) -> None:
        """Poll until the daemon's UDS appears and responds to gRPC calls."""
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            if self._process and self._process.poll() is not None:
                logs = self._read_recent_logs()
                msg = (
                    f"Daemon exited with code {self._process.returncode}.\n"
                    f"\n"
                    f"Common causes:\n"
                    f"  - Port conflict: another daemon may be running"
                    f" (check: ps aux | grep agentanycastd)\n"
                    f"  - Corrupted binary: delete {self._bin_dir}/agentanycastd"
                    f" and restart\n"
                    f"\n"
                    f"Logs: {self._log_dir / 'daemon.log'}"
                )
                if logs:
                    msg += f"\n\nRecent logs:\n{logs}"
                raise DaemonStartError(msg)

            if self.sock_path.exists():
                # Socket exists — verify gRPC server is actually ready.
                if await self._grpc_health_check():
                    logger.info("Daemon ready at %s", self._grpc_listen)
                    return

            await asyncio.sleep(0.1)

        logs = self._read_recent_logs()
        msg = (
            f"Daemon did not become ready within {timeout}s.\n"
            f"\n"
            f"Troubleshooting:\n"
            f"  - Check logs: cat {self._log_dir / 'daemon.log'}\n"
            f"  - Kill stale daemon: pkill agentanycastd\n"
            f"  - Remove stale socket: rm -f {self.sock_path}\n"
            f"  - Try verbose mode: agentanycast --verbose demo"
        )
        if logs:
            msg += f"\n\nRecent logs:\n{logs}"
        raise DaemonConnectionError(msg)

    async def _grpc_health_check(self) -> bool:
        """Attempt a single gRPC GetNodeInfo call to verify daemon readiness."""
        try:
            channel = grpc.aio.insecure_channel(self._grpc_listen)
            try:
                stub = node_service_pb2_grpc.NodeServiceStub(channel)
                await stub.GetNodeInfo(
                    node_service_pb2.GetNodeInfoRequest(),
                    timeout=2,
                )
                return True
            except grpc.aio.AioRpcError:
                return False
            finally:
                await channel.close()
        except Exception:
            return False

    def stop_sync(self) -> None:
        """Synchronously stop the daemon (for atexit)."""
        if self._process and self._managed:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                self._process.kill()
            finally:
                self._process = None
                # Clean up stale socket
                if self.sock_path.exists():
                    self.sock_path.unlink(missing_ok=True)

    async def stop(self) -> None:
        """Stop the daemon process."""
        self.stop_sync()
