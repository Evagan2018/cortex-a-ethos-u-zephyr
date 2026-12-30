"""Offline tests. No probing, device discovery, serial ports or real USB endpoints."""
import contextlib
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

import e8_verify as verify
from e8_verify import video

BOOT = (b"INFO: Entry point address = 0x80100000\r\n"
        b"*** Booting Zephyr OS build v4.5.0 ***\n"
        b"Alif E8 APSS mpipe face demo | Zephyr 4.5 + ExecuTorch + U85-256\n"
        b"face fixture: faces=1 IoU=1.000 U85 completions=1 PASS\n"
        b"mpipe runtime modes: face mode lcd|usb-camera|sds|off\n"
        b"DSI PKT Error. irq_st1 - 0x2\nmpipe mode lcd result=0\n")


class Serial:
    def __init__(self):
        self.data = BOOT  # stale data that must be discarded before reset
        self.commands = []
        self.status = b"mode=usb-camera streaming=1 error=0"
        self.samples = [10, 20]
        self.off = False

    def reset_input_buffer(self):
        self.data = b""

    def read(self, size):
        block, self.data = self.data[:17], self.data[17:]
        return block

    def write(self, data):
        self.commands.append(data)
        if data == b"face mode usb-camera\r":
            self.data += b"Requested usb-camera\nmpipe mode usb-camera result=0\n"
        elif data == b"face mode off\r":
            self.off = True
            self.data += b"mpipe mode off result=0\n"
        elif data == b"face status\r" and self.off:
            self.data += b"mode=off streaming=0 error=0\n"
        elif data == b"face status\r":
            self.data += b"\x1b[32muart:~$\x1b[0m " + self.status + b"\n"
            n = self.samples.pop(0)
            self.data += (f"mpipe: cap={n} infer={n} lcd=0 faces=0 cpu=2/1000 "
                          f"U85 completions={n+1} err=0\n").encode()
        else:
            raise AssertionError("Unexpected shell command")


class Device:
    """Respond at the wire level so the real Bridge validates every header and CRC."""
    def __init__(self, fault):
        self.fault = fault
        self.pending = b""
        self.echo_left = 0
        self.echo = bytearray()
        self.end = False

    def reply(self, h, payload=b""):
        h.length = len(payload)
        h.crc = zlib.crc32(payload)
        if self.fault == "crc" and h.kind == video.RESULT:
            h.crc ^= 1
        self.pending = h.encode() + payload

    def write(self, endpoint, data, timeout):
        if self.echo_left:
            self.echo.extend(data)
            self.echo_left -= len(data)
            if self.echo_left == 0:
                if self.fault == "echo":
                    self.echo[0] ^= 1
                self.reply(video.Header(video.ECHO_REPLY, 1), self.echo)
            return len(data)
        _, _, kind, seq, _, _, _, length, _, _ = video.HEADER.unpack(data)
        if kind == video.HELLO:
            caps = 0 if self.fault == "caps" else 1
            self.reply(video.Header(video.CAPS, 0, 640, 480, 1280, flags=caps),
                       struct.pack("<4I", 480, 800, 1, 4096))
        elif kind == video.ECHO:
            self.echo_left = length
        elif kind == video.CAPTURE:
            pixel = 0 if self.fault == "frozen" else seq
            frame = bytes([pixel]) * (480 * 800 * 2)
            if self.fault == "text-only":
                frame = bytes(660 * 480 * 2) + frame[660 * 480 * 2:]
            self.reply(video.Header(video.RESULT, seq + int(self.fault == "seq"),
                                    481 if self.fault == "shape" else 480, 800, 960), frame)
        elif kind == video.EOS:
            self.end = True
            self.reply(video.Header(video.ACK, seq))
        else:
            raise AssertionError("Unexpected message")
        return len(data)

    def read(self, endpoint, size, timeout):
        block, self.pending = self.pending[:size], self.pending[size:]
        return block


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.uart = Serial()
        self.summary = []
        self.closed = False

    def execute(self, boot=BOOT, fault=None):
        def reset():
            self.assertEqual(self.uart.data, b"")
            self.uart.data = boot

        @contextlib.contextmanager
        def connect():
            self.dev = Device(fault)
            try:
                yield video.Bridge(self.dev)
            finally:
                self.closed = True

        verify.run(self.uart, reset, self.root, self.summary.append, connect)

    def report(self):
        return json.loads((self.root / "verification.json").read_text())

    def test_success_and_cleanup(self):
        self.execute()
        record = self.report()
        self.assertEqual(record["result"], "PASS")
        self.assertEqual(record["u85_delta"], 10)
        self.assertEqual(record["distinct_views"], 10)
        self.assertTrue(self.uart.off and self.dev.end and self.closed)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"uart2.log", "verification.json"})
        self.assertIn("10 CRC-checked frames", self.summary[0])

    def test_no_stale_boot(self):
        with patch.object(verify.time, "monotonic", side_effect=[0, 21]):
            with self.assertRaises(TimeoutError):
                self.execute(boot=b"")
        self.assertEqual(self.report()["result"], "FAIL")
        self.assertFalse(self.uart.commands)

    def test_wrong_core_and_address(self):
        for token in (b"APSS", b"0x80100000"):
            with patch.object(verify.time, "monotonic", side_effect=[n/100 for n in range(5000)]):
                with self.assertRaises(TimeoutError):
                    self.execute(boot=BOOT.replace(token, b"other"))
        self.assertFalse(self.uart.commands)

    def test_fixture(self):
        for old, new in [(b"PASS", b"FAIL"), (b"faces=1", b"faces=0"),
                         (b"1.000", b"0.499"), (b"completions=1", b"completions=0")]:
            with self.assertRaisesRegex(RuntimeError, "reference inference"):
                self.execute(boot=BOOT.replace(old, new))
        self.assertFalse(self.uart.commands)

    def test_fault(self):
        with self.assertRaisesRegex(RuntimeError, "Fatal firmware"):
            self.execute(boot=b"ZEPHYR FATAL ERROR\n")

    def test_bad_stream_state(self):
        self.uart.status = b"mode=usb-camera streaming=0 error=-5"
        with self.assertRaisesRegex(RuntimeError, "status mismatch"):
            self.execute()
        self.assertTrue(self.uart.off)

    def test_no_progress(self):
        self.uart.samples = [10, 10]
        with self.assertRaisesRegex(RuntimeError, "counter"):
            self.execute()
        self.assertTrue(self.uart.off and self.closed)

    def test_usb_failures(self):
        for fault, reason in [("caps", "capability"), ("crc", "CRC"), ("seq", "sequence"),
                              ("shape", "geometry"), ("echo", "Loopback"), ("frozen", "identical"),
                              ("text-only", "identical")]:
            with self.subTest(fault=fault):
                self.uart = Serial()
                self.closed = False
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.execute(fault=fault)
                self.assertTrue(self.uart.off and self.closed)
                self.assertEqual(self.report()["result"], "FAIL")

    def test_port_selection(self):
        dk = SimpleNamespace(vid=0x1366, serial_number="001234", device="selected")
        other = SimpleNamespace(vid=0x1366, serial_number="005678", device="other")
        self.assertEqual(verify.port_for([dk, other], "1234"), "selected")
        for ports in ([other], [dk, dk]):
            with self.assertRaises(RuntimeError):
                verify.port_for(ports, "1234")


if __name__ == "__main__":
    unittest.main()
