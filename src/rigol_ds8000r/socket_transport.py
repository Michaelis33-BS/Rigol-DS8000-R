"""Minimal SCPI-over-TCP transport, without VISA or third-party dependencies.

Creator: Jeff Michaelis

SCPI is the instrument command language. A raw TCP connection is one way to
carry those commands; VISA/VXI-11 is another. Rigol instruments commonly serve
raw SCPI on TCP port 5555, but firmware and instrument configuration vary.

This session presents the small PyVISA-compatible surface required by driver.py
(.write(), .query(), .query_binary_values(), .close(), and timeout settings).
Using that surface allows all the high-level DS8000-R methods to work unchanged.

All operations are request/response and are serialized by the parent driver's
RLock. A timeout invalidates the connection rather than risking the next query
receiving a delayed response from the previous query.
"""
import select
import socket
import struct
import time

from .exceptions import ConnectionError, ProtocolError, ValidationError


class RawSCPISocket:
    """Direct, newline-terminated SCPI command session over a TCP socket.

    Parameters
    ----------
    host : str
        IP address or DNS hostname of the Rigol scope.
    port : int
        Raw SCPI service port (usually 5555 on Rigol instruments).
    timeout : int
        Query timeout in milliseconds, matching the main driver's API.
    connect_timeout : float
        Shorter timeout in seconds used *only* to establish a TCP connection.
    text_idle_timeout : float
        Some Rigol firmware responses omit a terminal newline. In that case,
        return text after this many seconds of receive silence. If a response
        legitimately pauses mid-response for longer, increase this value.
    """

    def __init__(self, host, port=5555, timeout=10000, connect_timeout=2.0,
                 text_idle_timeout=0.15):
        self.host = str(host)
        self.port = int(port)
        self.timeout = int(timeout)
        self.connect_timeout = float(connect_timeout)
        self.text_idle_timeout = float(text_idle_timeout)
        self.write_termination = "\n"
        self.read_termination = "\n"
        self._socket = None
        self._pending = bytearray()

        if not self.host or not (1 <= self.port <= 65535):
            raise ValidationError("Provide a hostname and TCP port from 1..65535")
        if self.timeout <= 0 or self.connect_timeout <= 0 or self.text_idle_timeout <= 0:
            raise ValidationError("All timeout values must be positive")
        try:
            self._socket = socket.create_connection((self.host, self.port), self.connect_timeout)
            self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            raise ConnectionError("Cannot open raw SCPI TCP {}:{}: {}".format(
                self.host, self.port, exc)) from exc

    def _require(self):
        if self._socket is None:
            raise ConnectionError("Raw SCPI socket is closed; reconnect the instrument")
        return self._socket

    def close(self):
        """Discard any buffered response and release the network socket."""
        sock, self._socket = self._socket, None
        self._pending.clear()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def _wait(self, deadline, idle=None):
        """Wait for bytes, bounding both overall query time and optional idle."""
        left = deadline - time.monotonic()
        if left <= 0:
            self.close()
            raise ConnectionError("Timed out waiting for SCPI response")
        try:
            ready, _, _ = select.select([self._require()], [], [],
                                        min(left, idle) if idle is not None else left)
        except OSError as exc:
            self.close()
            raise ConnectionError("SCPI socket read failed: {}".format(exc)) from exc
        return bool(ready)

    def _get_bytes(self, deadline):
        """Get data once, while keeping surplus bytes for the next framing step."""
        if self._pending:
            data = bytes(self._pending)
            self._pending.clear()
            return data
        if not self._wait(deadline):
            self.close()
            raise ConnectionError("Timed out waiting for SCPI response")
        try:
            data = self._require().recv(65536)
        except OSError as exc:
            self.close()
            raise ConnectionError("SCPI socket read failed: {}".format(exc)) from exc
        if not data:
            self.close()
            raise ConnectionError("SCPI server closed the connection")
        return data

    def _exact(self, count, deadline):
        """Receive *exactly* count bytes (including split or coalesced TCP packets)."""
        output = bytearray()
        while len(output) < count:
            block = self._get_bytes(deadline)
            remaining = count - len(output)
            output.extend(block[:remaining])
            if len(block) > remaining:
                self._pending.extend(block[remaining:])
        return bytes(output)

    def write(self, command):
        """Send a single SCPI instruction, adding one newline terminator."""
        if not isinstance(command, str) or not command.strip():
            raise ValidationError("SCPI command must be a nonempty string")
        if any(x in command for x in ("\n", "\r", ";")):
            raise ValidationError("Only one SCPI command can be sent at a time")
        message = (command.strip() + self.write_termination).encode("ascii")
        try:
            self._require().sendall(message)
        except (OSError, UnicodeError) as exc:
            self.close()
            raise ConnectionError("SCPI socket write failed: {}".format(exc)) from exc
        return len(message)

    def query(self, command):
        """Send a text query; read until LF or a short response-quiet period.

        A quiet period is needed for firmware that terminates a VISA response by
        an EOI indication rather than an ASCII newline, even on a raw socket.
        A maximum total timeout still applies while waiting for the first byte.
        """
        self.write(command)
        deadline = time.monotonic() + self.timeout / 1000.0
        data = bytearray()
        while True:
            # Check for a complete line already buffered by the last recv.
            position = data.find(b"\n")
            if position >= 0:
                # Preserve bytes after the newline for the next operation.
                if len(data) > position + 1:
                    self._pending[:0] = data[position + 1:]
                data = data[:position]
                break
            if data and not self._pending and not self._wait(deadline, self.text_idle_timeout):
                # A response without LF is complete by the configured quiet-time
                # heuristic. A forthcoming command should be sent only after it.
                break
            try:
                block = self._get_bytes(deadline)
            except ConnectionError:
                raise
            data.extend(block)
            if len(data) > 4 * 1024 * 1024:
                self.close()
                raise ProtocolError("Text query exceeded 4 MiB; use query_block for binary")
        if data.startswith(b"#"):
            raise ProtocolError("Binary response sent to query(); use query_block()")
        try:
            return bytes(data).rstrip(b"\r\x00").decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise ProtocolError("Nontext response to SCPI query") from exc

    def _discard_trailing_newlines(self):
        """Consume only an already-arrived CR/LF after an IEEE binary block.

        This prevents newline bytes left by the device from becoming the prefix
        of the next text query. No instrument command may be sent concurrently.
        """
        deadline = time.monotonic() + 0.08
        while time.monotonic() < deadline:
            if not self._pending and not self._wait(deadline, 0.02):
                return
            if not self._pending:
                # Reading from an already-ready socket cannot block here.
                self._pending.extend(self._get_bytes(deadline))
            if not self._pending or self._pending[0] not in (10, 13):
                return
            del self._pending[0]

    def query_binary_values(self, command, datatype="B", is_big_endian=False,
                            container=list, header_fmt="ieee", expect_termination=True):
        """Read an IEEE-488.2 #<N><length><payload> block.

        Return a container of unsigned bytes (datatype B) or 16-bit integers
        (datatype H), matching the arguments used by the existing scope API.
        This reads the exact length from the header, not a guessed TCP packet.
        """
        if header_fmt != "ieee" or datatype not in ("B", "H"):
            raise ValidationError("Raw TCP supports IEEE binary blocks and datatype B or H")
        self.write(command)
        deadline = time.monotonic() + self.timeout / 1000.0
        prefix = self._exact(2, deadline)
        if prefix[0:1] != b"#" or prefix[1:2] not in b"123456789":
            self.close()
            raise ProtocolError("Expected definite-length SCPI block header, got {!r}".format(prefix))
        width = int(chr(prefix[1]))
        ascii_count = self._exact(width, deadline)
        try:
            byte_count = int(ascii_count.decode("ascii"))
        except (UnicodeError, ValueError) as exc:
            self.close()
            raise ProtocolError("Invalid SCPI binary block length") from exc
        if byte_count < 0 or byte_count > 1_000_000_000:
            self.close()
            raise ProtocolError("Implausible binary payload length {}".format(byte_count))
        payload = self._exact(byte_count, deadline)
        if expect_termination:
            self._discard_trailing_newlines()
        if datatype == "B":
            values = list(payload)
        else:
            if byte_count % 2:
                raise ProtocolError("Odd byte count for 16-bit waveform samples")
            endian = ">" if is_big_endian else "<"
            values = [value[0] for value in struct.iter_unpack(endian + "H", payload)]
        return container(values)
