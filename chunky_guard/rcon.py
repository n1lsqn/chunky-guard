"""Source RCON client (pure Python TCP and CLI adapter) for Minecraft."""

from __future__ import annotations

import socket
import struct
import subprocess
from dataclasses import dataclass
from typing import Protocol

from .config import RconConfig, resolve_rcon_password

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0


class RconError(RuntimeError):
    """Base error for RCON connectivity, auth, or command failures."""


class RconConnectionError(RconError):
    """Raised when RCON endpoint is unreachable or times out."""


class RconAuthError(RconError):
    """Raised when RCON authentication fails."""


class CommandRunner(Protocol):
    """Protocol for sending Minecraft console commands."""

    def execute(self, command: str) -> str:
        """Execute a single server command and return its text response."""


def _pack_packet(req_id: int, pkt_type: int, payload: str) -> bytes:
    body = payload.encode("utf-8") + b"\x00\x00"
    length = 4 + 4 + len(body)
    return struct.pack("<iii", length, req_id, pkt_type) + body


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise RconConnectionError("RCON socket closed unexpectedly.")
        chunks.extend(chunk)
    return bytes(chunks)


def _read_packet(sock: socket.socket) -> tuple[int, int, str]:
    raw_len = _recv_exact(sock, 4)
    (length,) = struct.unpack("<i", raw_len)
    if length < 10 or length > 65536:
        raise RconConnectionError(f"Invalid RCON packet length: {length}")
    payload = _recv_exact(sock, length)
    req_id, pkt_type = struct.unpack("<ii", payload[:8])
    body = payload[8:-2].decode("utf-8", errors="replace")
    return req_id, pkt_type, body


@dataclass
class TcpRconClient:
    """Zero-dependency Source RCON client over TCP."""

    host: str
    port: int
    password: str
    timeout_seconds: float = 5.0

    def execute(self, command: str) -> str:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout_seconds) as sock:
                sock.settimeout(self.timeout_seconds)
                auth_id = 1
                sock.sendall(_pack_packet(auth_id, SERVERDATA_AUTH, self.password))

                # Some servers send an empty RESPONSE_VALUE before AUTH_RESPONSE.
                resp_id, resp_type, _ = _read_packet(sock)
                if resp_type == SERVERDATA_RESPONSE_VALUE:
                    resp_id, resp_type, _ = _read_packet(sock)
                if resp_type != SERVERDATA_AUTH_RESPONSE or resp_id == -1:
                    raise RconAuthError("RCON authentication rejected.")

                cmd_id = 2
                sock.sendall(_pack_packet(cmd_id, SERVERDATA_EXECCOMMAND, command))
                _, _, body = _read_packet(sock)
                return body.strip()
        except RconError:
            raise
        except TimeoutError as exc:
            raise RconConnectionError(f"RCON timeout connecting/reading {self.host}:{self.port}") from exc
        except OSError as exc:
            raise RconConnectionError(f"RCON connection error to {self.host}:{self.port}: {exc}") from exc


@dataclass
class CliRconClient:
    """Adapter invoking external rcon-cli or mcrcon binary."""

    mode: str
    cli_command: list[str]
    host: str
    port: int
    password: str
    timeout_seconds: float = 5.0

    def execute(self, command: str) -> str:
        if self.mode == "mcrcon":
            cmd = [
                *self.cli_command,
                "-H",
                self.host,
                "-P",
                str(self.port),
                "-p",
                self.password,
                command,
            ]
        else:
            cmd = [*self.cli_command, command]

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RconConnectionError(f"RCON CLI timed out after {self.timeout_seconds}s") from exc
        except OSError as exc:
            raise RconConnectionError(f"Failed to execute RCON CLI: {exc}") from exc

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            if "auth" in err.lower() or "password" in err.lower():
                raise RconAuthError(f"RCON CLI auth error: {err}")
            raise RconConnectionError(f"RCON CLI failed (rc={proc.returncode}): {err}")
        return proc.stdout.strip()


def create_rcon_client(config: RconConfig) -> CommandRunner:
    """Instantiate configured RCON client with resolved credentials."""
    password = resolve_rcon_password(config)
    if config.mode == "tcp":
        return TcpRconClient(
            host=config.host,
            port=config.port,
            password=password,
            timeout_seconds=config.timeout_seconds,
        )
    return CliRconClient(
        mode=config.mode,
        cli_command=config.cli_command,
        host=config.host,
        port=config.port,
        password=password,
        timeout_seconds=config.timeout_seconds,
    )
