"""Protocol-level tests for TcpRconClient against an in-process mock RCON server."""

from __future__ import annotations

import socket
import struct
import threading
import unittest

from chunky_guard.rcon import (
    SERVERDATA_AUTH,
    SERVERDATA_AUTH_RESPONSE,
    SERVERDATA_EXECCOMMAND,
    SERVERDATA_RESPONSE_VALUE,
    RconAuthError,
    RconConnectionError,
    TcpRconClient,
)


def _read_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf.extend(chunk)
    return bytes(buf)


def _send_pkt(conn: socket.socket, req_id: int, pkt_type: int, body: str) -> None:
    payload = body.encode("utf-8") + b"\x00\x00"
    conn.sendall(struct.pack("<iii", 8 + len(payload), req_id, pkt_type) + payload)


class TcpRconTests(unittest.TestCase):
    def _start_mock_rcon(self, expected_password: str, delay_response: float = 0.0):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        stop_ev = threading.Event()

        def serve() -> None:
            while not stop_ev.is_set():
                try:
                    srv.settimeout(0.2)
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    try:
                        (length,) = struct.unpack("<i", _read_exact(conn, 4))
                        data = _read_exact(conn, length)
                        req_id, pkt_type = struct.unpack("<ii", data[:8])
                        body = data[8:-2].decode("utf-8")
                        if pkt_type == SERVERDATA_AUTH:
                            if body != expected_password:
                                _send_pkt(conn, -1, SERVERDATA_AUTH_RESPONSE, "")
                                continue
                            _send_pkt(conn, req_id, SERVERDATA_RESPONSE_VALUE, "")
                            _send_pkt(conn, req_id, SERVERDATA_AUTH_RESPONSE, "")

                        (length2,) = struct.unpack("<i", _read_exact(conn, 4))
                        data2 = _read_exact(conn, length2)
                        req_id2, pkt_type2 = struct.unpack("<ii", data2[:8])
                        cmd = data2[8:-2].decode("utf-8")
                        if delay_response > 0:
                            threading.Event().wait(delay_response)
                        if pkt_type2 == SERVERDATA_EXECCOMMAND:
                            _send_pkt(conn, req_id2, SERVERDATA_RESPONSE_VALUE, f"echo:{cmd}")
                    except (EOFError, OSError):
                        pass

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        return srv, port, stop_ev

    def test_auth_and_execute_success(self) -> None:
        srv, port, stop_ev = self._start_mock_rcon("pass123")
        try:
            client = TcpRconClient("127.0.0.1", port, "pass123", timeout_seconds=2.0)
            self.assertEqual(client.execute("list"), "echo:list")
        finally:
            stop_ev.set()
            srv.close()

    def test_auth_failure_raises_rcon_auth_error(self) -> None:
        srv, port, stop_ev = self._start_mock_rcon("pass123")
        try:
            client = TcpRconClient("127.0.0.1", port, "wrong", timeout_seconds=2.0)
            with self.assertRaises(RconAuthError):
                client.execute("list")
        finally:
            stop_ev.set()
            srv.close()

    def test_connection_refused_raises_rcon_connection_error(self) -> None:
        client = TcpRconClient("127.0.0.1", 59999, "pass123", timeout_seconds=0.5)
        with self.assertRaises(RconConnectionError):
            client.execute("list")

    def test_timeout_raises_rcon_connection_error(self) -> None:
        srv, port, stop_ev = self._start_mock_rcon("pass123", delay_response=0.6)
        try:
            client = TcpRconClient("127.0.0.1", port, "pass123", timeout_seconds=0.15)
            with self.assertRaises(RconConnectionError):
                client.execute("list")
        finally:
            stop_ev.set()
            srv.close()


if __name__ == "__main__":
    unittest.main()
