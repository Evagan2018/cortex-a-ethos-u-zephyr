"""DK-E8 post-flash checks. Importing this module never opens a device."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "alif-e8-apss-mpipe/scripts"))
import usb_video as video  # reuse the application's E8VP protocol, including CRC checks

FRAMES = 10
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
FATAL = re.compile(r"ZEPHYR FATAL ERROR|HARD FAULT|ASSERTION FAIL|Kernel panic|"
                   r"mpipe mode cleanup failed|mpipe start failed", re.I)
SAMPLE = (r"mpipe: cap=(\d+) infer=(\d+) .*?U85 completions=(\d+) err=(-?\d+)\b")


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def port_for(ports, serial):
    matches = [port.device for port in ports if port.vid == 0x1366
               and (port.serial_number or "").lstrip("0") == serial]
    check(len(matches) == 1, "Expected exactly one UART belonging to the selected J-Link")
    return matches[0]


def open_uart(probe):
    """Check dependencies and acquire the correct UART before changing MRAM."""
    import serial
    from serial.tools import list_ports
    import usb.backend.libusb1
    check(usb.backend.libusb1.get_backend() is not None, "libusb unavailable")
    port = port_for(list_ports.comports(), probe)
    return serial.Serial(port, 115200, timeout=0.2, write_timeout=2, exclusive=True)


class Console:
    def __init__(self, uart, log):
        self.uart = uart
        self.log = log
        self.pending = ""
        self.seen_handoff = False

    def wait(self, pattern, label, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if "\n" not in self.pending:
                data = self.uart.read(512)
                if not data:
                    continue
                self.log.write(data)
                self.log.flush()
                self.pending += data.decode("ascii", "replace")
                check(len(self.pending) < 65536, "Invalid UART stream. Check SW4 and 115200 baud")
                continue
            raw, self.pending = self.pending.split("\n", 1)
            line = ANSI.sub("", raw).replace("\r", "")
            check(not FATAL.search(line), "Fatal firmware error on UART2")
            if "Entry point address =" in line:
                check(not self.seen_handoff, "Unexpected second boot")
                self.seen_handoff = True
            match = re.search(pattern, line)
            if match:
                return match
        raise TimeoutError(f"UART2 timeout waiting for {label}")

    def command(self, command):
        self.uart.write((command + "\r").encode("ascii"))

    def mode(self, name):
        self.command("face mode " + name)
        result = self.wait(rf"mpipe mode {name} result=(-?\d+)\b", name + " result", 25)
        check(int(result[1]) == 0, name + " mode rejected")
        self.command("face status")
        state = self.wait(r"mode=([\w-]+) streaming=(\d+) error=(-?\d+)\b", "face status")
        check(state.groups() == (name, "0" if name == "off" else "1", "0"),
              name + " status mismatch")

    def counters(self):
        cap, infer, u85, error = map(int, self.wait(SAMPLE, "mpipe counters").groups())
        check(error == 0, "Nonzero mpipe error")
        return cap, infer, u85


@contextmanager
def camera():
    import usb.core
    args = SimpleNamespace(vid=0x2FE3, pid=9, serial=None, libusb=None, timeout=6)
    deadline = time.monotonic() + 15
    while True:
        devices = list(usb.core.find(find_all=True, idVendor=args.vid, idProduct=args.pid))
        check(len(devices) <= 1, "Ambiguous USB video bridges")
        if devices:
            try:
                dev, bridge = video.open_device(args)
                break
            except usb.core.USBError as exc:
                # The device may appear before udev has granted group access.
                if exc.errno not in (13, 19):
                    raise
        check(time.monotonic() < deadline, "No accessible E8 video bridge. Check native USB")
        time.sleep(0.25)
    try:
        yield bridge
    finally:
        video.close_device(dev)


def capture(bridge):
    check(bridge.hello() & video.CAP_CAMERA, "USB bridge lacks the live camera capability")
    payload = bytes(range(256)) * 32
    _, echo = bridge.exchange(video.Header(video.ECHO, 1, length=len(payload)),
                              payload, video.ECHO_REPLY)
    check(echo == payload, "Loopback data mismatch")
    distinct = set()
    for seq in range(1, FRAMES + 1):
        _, panel = bridge.panel(video.Header(video.CAPTURE, seq))
        # src/face/image.h: the 416x416 camera view starts at (32, 192).
        # Status text outside this region can change even on a frozen picture.
        view = hashlib.sha256()
        for y in range(192, 192 + 416):
            offset = (480 * y + 32) * 2
            view.update(panel[offset:offset + 416 * 2])
        distinct.add(view.digest())
    bridge.exchange(video.Header(video.EOS, FRAMES), expected=video.ACK)
    check(len(distinct) >= 2, "All camera regions are identical")
    return len(distinct)


def verify_runtime(console, report, connect):
    report["stage"] = "BL32 and APSS boot"
    console.wait(r"Entry point address = 0x80100000\b", "BL32 handoff at 0x80100000", 20)
    console.wait(r"Booting Zephyr OS build", "Zephyr boot")
    console.wait(r"Alif E8 APSS mpipe face demo .*U85-256", "APSS banner")
    report["boot"] = "PASS"

    report["stage"] = "U85 fixture"
    fixture = console.wait(r"face fixture: faces=(\d+) IoU=(\d+\.\d+) "
                           r"U85 completions=(\d+) (PASS|FAIL)\b", "face fixture")
    faces, iou, jobs = int(fixture[1]), float(fixture[2]), int(fixture[3])
    report.update(faces=faces, iou=iou, fixture_completions=jobs)
    check(fixture[4] == "PASS" and faces > 0 and 0.5 <= iou <= 1 and jobs > 0,
          "U85 reference inference failed")
    report["fixture"] = "PASS"

    report["stage"] = "camera route"
    console.wait("mpipe runtime modes:", "dynamic mode controller")
    # The initial LCD request occupies the controller mailbox until it finishes.
    console.wait(r"mpipe mode lcd result=-?\d+\b", "initial LCD request", 25)
    try:
        console.mode("usb-camera")
        report["stage"] = "USB camera"
        before = console.counters()
        with connect() as bridge:
            report["distinct_views"] = capture(bridge)
        report["frames"] = FRAMES
        report["camera"] = "PASS"
        report["stage"] = "live inference"
        # A sample may have been printed midway through capture. Read past it.
        console.command("face status")
        console.wait(r"mode=usb-camera streaming=1 error=0\b", "final streaming state")
        after = console.counters()
        delta = [end - start for start, end in zip(before, after)]
        report.update(captured_delta=delta[0], inferred_delta=delta[1], u85_delta=delta[2])
        check(min(delta) >= FRAMES, "Capture, inference or U85 counter did not advance enough")
        report["live"] = "PASS"
        report["stage"] = "stop camera"
    finally:
        # Release the native USB interface before switching routes.
        report["off"] = "FAIL"
        console.mode("off")
        report["off"] = "PASS"


def run(uart, reset, output, summary, connect=camera):
    report = dict(stage="pin reset", result="FAIL")
    try:
        with (output / "uart2.log").open("wb") as log:
            uart.reset_input_buffer()
            reset()
            verify_runtime(Console(uart, log), report, connect)
        report.update(stage="complete", result="PASS")
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        (output / "verification.json").write_text(json.dumps(report, indent=2) + "\n")
        lines = ["### Phase 3H: " + report["result"], "", "Last stage: " + report["stage"],
                 "", "| Check | Result |", "|---|---|"]
        for key, name in (("boot", "BL32 / Zephyr APSS"), ("fixture", "U85 fixture"),
                          ("camera", "USB camera"), ("live", "Live inference"), ("off", "Off")):
            lines.append(f"| {name} | {report.get(key, 'Not confirmed')} |")
        if "iou" in report:
            lines.append(f"\nFixture IoU: {report['iou']:.3f}, completions: {report['fixture_completions']}.")
        if "frames" in report:
            lines.append(f"\n{FRAMES} CRC-checked frames, {report['distinct_views']} distinct camera views.")
        if "u85_delta" in report:
            lines.append(f"\nCounter increases: capture {report['captured_delta']}, "
                         f"inference {report['inferred_delta']}, U85 {report['u85_delta']}.")
        summary("\n".join(lines))
