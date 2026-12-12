"""Loopback acceptance tests for the direct SCPI-over-TCP implementation.

Creator: Jeff Michaelis

These tests use a local TCP server rather than instrument hardware.  They
verify actual network framing, packet splits, no-newline replies and binary
blocks independently of PyVISA and Rigol firmware availability.
"""
import socketserver
import struct
import threading

import pytest

from rigol_ds8000r import RigolDS8000R
from rigol_ds8000r.socket_transport import RawSCPISocket
from rigol_ds8000r.driver import _lan_target
from rigol_ds8000r.exceptions import ConnectionError, ValidationError


class _SCPIHandler(socketserver.StreamRequestHandler):
    def handle(self):
        for raw in self.rfile:
            text = raw.decode("ascii").strip().upper()
            if text == "*IDN?":
                # Intentionally omit LF to reproduce the Rigol response observed
                # on the user's PyVISA backend. Driver must not hang forever.
                self.request.sendall(b"RIGOL TECHNOLOGIES,DS8034-R,SERIAL,00.02.00")
            elif text == "*OPC?":
                self.request.sendall(b"1\n")
            elif text == ":ACQUIRE:SRATE?":
                self.request.sendall(b"5.000000E+9\n")
            elif text == ":WAVEFORM:DATA?":
                # Intentionally split the IEEE block header and payload across
                # TCP writes to confirm driver does not assume recv == record.
                self.request.sendall(b"#")
                self.request.sendall(b"14")
                self.request.sendall(bytes([1, 2, 3, 4]) + b"\n")
            elif text == ":WAVEFORM:WORD?":
                self.request.sendall(b"#18" + struct.pack("<4H", 3, 50, 500, 1024) + b"\n")
            elif text == ":SYSTEM:ERROR?":
                self.request.sendall(b'0,"No error"\n')
            elif text.startswith(":CHANNEL1:DISPLAY"):
                self.request.sendall(b"1\n" if text.endswith("?") else b"")
            elif text == "FAIL_NO_RESPONSE?":
                return
            else:
                if text.endswith("?"):
                    self.request.sendall(b"0\n")


@pytest.fixture
def tcp_scope():
    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
    with Server(("127.0.0.1", 0), _SCPIHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_resource_parsing():
    assert _lan_target("192.168.13.102") == ("192.168.13.102", 5555)
    assert _lan_target("TCPIP::192.168.13.102::INSTR") == ("192.168.13.102", 5555)
    assert _lan_target("TCPIP0::192.168.13.102::5555::SOCKET") == ("192.168.13.102", 5555)
    assert _lan_target("tcp://scope.local:4567") == ("scope.local", 4567)
    assert _lan_target("USB0::0x1AB1::SERIAL::INSTR") is None
    with pytest.raises(ValidationError):
        RigolDS8000R("127.0.0.1", transport="telnet")


def test_raw_tcp_no_newline_and_binary(tcp_scope):
    host, port = tcp_scope
    with RigolDS8000R(host, port=port, transport="socket", timeout=2000) as scope:
        assert scope.transport_name == "socket"
        assert scope.model == "DS8034-R"
        assert scope.query("*OPC?") == "1"
        assert scope.sample_rate() == 5e9
        assert scope.query_block(":WAVeform:DATA?") == bytes([1, 2, 3, 4])
        assert scope.query("*OPC?") == "1"
        assert scope.query_block(":WAVeform:WORD?", word=True) == [3, 50, 500, 1024]
        assert scope.query("*OPC?") == "1"
        assert scope.errors() == []


def test_auto_prefer_socket(tcp_scope):
    host, port = tcp_scope
    with RigolDS8000R("TCPIP0::{}::INSTR".format(host), port=port) as scope:
        assert scope.transport_name == "socket"
        assert scope.idn.startswith("RIGOL TECHNOLOGIES")


def test_raw_requires_valid_connection():
    with pytest.raises(ValidationError):
        RawSCPISocket("localhost", port=0)


def test_socket_timeout_forces_disconnect(tcp_scope):
    host, port = tcp_scope
    with RigolDS8000R(host, port=port, transport="socket", timeout=250) as scope:
        with pytest.raises(ConnectionError):
            scope.query("FAIL_NO_RESPONSE?")
        with pytest.raises(ConnectionError):
            scope.query("*OPC?")


def test_auto_fallback_to_optional_visa(monkeypatch):
    """Socket refusal must preserve a valid, previously working VXI-11 path."""
    import socket
    import sys
    import types
    from rigol_ds8000r.simulator import SimulatedDS8000R

    # Reserve a port that will be released before connect, ensuring no service
    # listens there. Use a real loopback socket for the raw connection attempt.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    fake = SimulatedDS8000R()

    class ResourceManager:
        def __init__(self, backend=None):
            self.backend = backend
        def open_resource(self, resource):
            assert resource == "TCPIP::127.0.0.1::INSTR"
            return fake
        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "pyvisa", types.SimpleNamespace(ResourceManager=ResourceManager))
    with RigolDS8000R("TCPIP::127.0.0.1::INSTR", port=port, transport="auto") as scope:
        assert scope.transport_name == "visa"
        assert "DS8034-R" in scope.idn


def test_cli_socket_smoke(tcp_scope, tmp_path):
    """The installed CLI's arguments must reach the real socket transport."""
    from rigol_ds8000r.verification import main
    host, port = tcp_scope
    rc = main(["--resource", host, "--transport", "socket", "--port", str(port),
               "--mode", "smoke", "--report", str(tmp_path / "tcp-smoke.json")])
    assert rc == 0


def test_bare_ip_fallback_converts_to_visa_resource(monkeypatch):
    """Auto fallback with a bare IP must not hand that IP directly to PyVISA."""
    import socket
    import sys
    import types
    from rigol_ds8000r.simulator import SimulatedDS8000R
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    class ResourceManager:
        def __init__(self, backend=None):
            pass
        def open_resource(self, resource):
            assert resource == "TCPIP0::127.0.0.1::INSTR"
            return SimulatedDS8000R()
        def close(self):
            pass
    monkeypatch.setitem(sys.modules, "pyvisa", types.SimpleNamespace(ResourceManager=ResourceManager))
    with RigolDS8000R("127.0.0.1", port=port) as scope:
        assert scope.transport_name == "visa"
        assert "DS8034-R" in scope.idn
