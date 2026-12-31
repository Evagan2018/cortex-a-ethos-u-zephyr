"""Manual DK-E8 APSS deployment. Only the program subcommand can access a probe."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

BOARD = "ensemble_e8_dk/ae822fa0e5597ls0/apss"
SKU = "AE822FA0E5597LS0"
ARTIFACT = "alif-e8-dk-apss-dynamic"
APP = Path(__file__).resolve().parents[2] / "alif-e8-apss-mpipe"
SITE = Path("/opt/alif-e8-ci")
INPUTS = SITE / "inputs"
FILES = {"build-info.json", "zephyr/.config", "zephyr/zephyr.bin",
         "zephyr/zephyr.elf", "zephyr/zephyr.dts", "zephyr/zephyr.map"}
BL32 = "232e9c2a1a4238139b59fd372068572161461a3f340e87c3f5a2282d2689165f"
BOOT = "6256e87abaf8c3105da8d57ca27e0b6850b8a12f18f2b4e5a4462e405cc65b6f"
DEVICE = "1deb4ea8d5979dbd2a9ef2878a79af5cde5fec7ecdd62891bdc6d1f63ec279c3"
STUB = "ca501ba266c65bd233f0103bc10adc1547d1b54d2e838fbffc87934a0349a0a3"


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def repository():
    """Use the dispatching repository, never an owner supplied by the build."""
    name = os.environ.get("GITHUB_REPOSITORY", "")
    require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", name)
            and name.split("/")[1] not in (".", ".."), "Invalid GITHUB_REPOSITORY")
    return name


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_text())


def summary(text):
    print(text, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        print(text, file=output)


def api(route, limit=1024 * 1024):
    # curl does not forward Authorization to the cross-host storage redirect.
    command = ["curl", "-q", "-fsSL", "--proto", "=https", "--max-time", "120",
               "--max-filesize", str(limit), "--retry", "2", "-H", "@-",
               f"https://api.github.com/repos/{repository()}/actions/{route}"]
    auth = f"Authorization: Bearer {os.environ['GH_TOKEN']}\n"
    return subprocess.run(command, input=auth.encode(), stdout=subprocess.PIPE,
                          check=True).stdout


def check_run(run, build):
    repo = repository()
    require(str(run["id"]) == build and run["repository"]["full_name"] == repo
            and (run.get("head_repository") or {}).get("full_name") == repo
            and run["path"] == ".github/workflows/alif-e8-zephyr.yml"
            and run["head_branch"] == "main" and run["event"] in ("push", "workflow_dispatch")
            and run["status"] == "completed" and run["conclusion"] == "success",
            "Require a successful main build from the Phase 3F workflow.")


def unpack(data, dest):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        require(len(names) == 7 and set(names) == FILES | {"SHA256SUMS"},
                "Unexpected artifact file list")
        (dest / "zephyr").mkdir(parents=True)
        for item in archive.infolist():
            require(0 < item.file_size <= 64 * 1024 * 1024, "Invalid file size")
            # Never extract paths, executable permissions or links from the ZIP.
            (dest / item.filename).write_bytes(archive.read(item))


def validate(dest, run):
    sums = (dest / "SHA256SUMS").read_text().splitlines()
    expected = {sha((dest / f).read_bytes()) + "  " + f for f in FILES}
    require(len(sums) == len(expected) and set(sums) == expected, "File checksum mismatch")
    info = read(dest / "build-info.json")
    required = dict(repository=repository(), commit=run["head_sha"], run_id=str(run["id"]),
                    run_attempt=str(run["run_attempt"]), ref="refs/heads/main", board=BOARD,
                    cpu="Cortex-A32", variant="dynamic", flash_base="0x80100000")
    require(required.items() <= info.items(), "Artifact provenance or target mismatch")
    cfg = (dest / "zephyr/.config").read_text().splitlines()
    for setting in (f'CONFIG_BOARD_TARGET="{BOARD}"', "CONFIG_CPU_CORTEX_A32=y",
                    "CONFIG_FLASH_BASE_ADDRESS=0x80100000", "CONFIG_FACE_DYNAMIC=y"):
        require(setting in cfg, f"Expected {setting}")
    raw = (dest / "zephyr/zephyr.bin").read_bytes()
    elf = (dest / "zephyr/zephyr.elf").read_bytes()
    entry = struct.unpack_from("<I", elf, 24)[0]
    require(elf[:6] == b"\x7fELF\x01\x01" and struct.unpack_from("<H", elf, 18)[0] == 40
            and 0x80100000 <= entry < 0x80100000 + len(raw) <= 0x80580000
            and struct.unpack_from("<I", raw, 32)[0] == entry, "ELF or APSS vector mismatch")


def download(root, build):
    run = json.loads(api(f"runs/{build}"))
    check_run(run, build)
    listing = json.loads(api(f"runs/{build}/artifacts?name={ARTIFACT}"))
    require(listing["total_count"] == 1, "Expected exactly one APSS artifact")
    item, = listing["artifacts"]
    require(item["name"] == ARTIFACT and not item["expired"], "Missing or expired artifact")
    data = api(f"artifacts/{item['id']}/zip", 64 * 1024 * 1024)
    require("sha256:" + sha(data) == item["digest"], "GitHub ZIP digest mismatch")
    # A newly provisioned runner may have no packages directory yet.
    root.mkdir(mode=0o700, parents=True)
    unpack(data, root / "build")
    validate(root / "build", run)
    source = {k: run[k] for k in ("id", "head_sha", "run_attempt")}
    source.update(artifact_id=item["id"], digest=item["digest"])
    (root / "source.json").write_text(json.dumps(source, indent=2))
    summary(f"Build [{build}](https://github.com/{repository()}/actions/runs/{build}) "
            f"at `{run['head_sha']}`, artifact {item['id']}. ZIP and six file hashes verified.")


def prepare_toolkit(work):
    base = SITE / "setools"
    require((base / "version.txt").read_text().strip() == "1.112.00", "Unexpected SETOOLS")
    for name, digest in [("bl32_e8.bin", BL32), ("bl32-z.json", BOOT),
                         ("app-device-config.json",
                          "7f524e72ebc39db7a0dac7daa97e249a3bedae01d5729d5e04a6e6ffd9844b3d")]:
        require(sha((INPUTS / name).read_bytes()) == digest, f"Wrong local input: {name}")
    for name in ("version.txt", "app-gen-toc"):
        shutil.copyfile(base / name, work / name)
    (work / "app-gen-toc").chmod(0o700)
    shutil.copytree(base / "utils", work / "utils",
                    ignore=shutil.ignore_patterns("key", "__pycache__"))
    (work / "utils/key").symlink_to(base / "utils/key", target_is_directory=True)
    (work / "alif").symlink_to(base / "alif", target_is_directory=True)
    (work / "bin").mkdir()
    (work / "cert").mkdir()
    for index, digest in enumerate((
        "6d0882cde16214b149f39b94e74a0e3dfe1ca2093e988448cf35747c9caf21b1",
        "3a3953d5ac1a165bf51def1df102f95ba2b68338e63b2433e918a13998635055"
    ), 1):
        name = f"OEMSBKey{index}.crt"
        cert = (base / "cert" / name).read_bytes()
        require(sha(cert) == digest, "Unexpected toolkit certificate")
        (work / "cert" / name).write_bytes(cert)
    # Change only the private working copy. No auto-detection or serial access.
    db = work / "utils/global-cfg.db"
    settings = read(db)
    require(SKU in settings["DEVICE"]["Part#"], "Expected the DK-E8 LS0 toolkit profile")
    settings["DEVICE"]["Revision"] = "A0"
    db.write_text(json.dumps(settings, indent=4))
    (work / "build/config").mkdir(parents=True)
    # The Python SETOOLS certificate generator opens build/logs/SBContent.log.
    (work / "build/logs").mkdir()
    shutil.copyfile(INPUTS / "app-device-config.json", work / "build/config/app-device-config.json")
    (work / "build/images").mkdir()
    for name in ("m55_stub_hp.bin", "m55_stub_he.bin"):
        stub = (base / "build/images" / name).read_bytes()
        require(sha(stub) == STUB, f"Unexpected {name}")
        (work / "build/images" / name).write_bytes(stub)


def verify(build):
    package = build / "jlink-package"
    manifest = read(package / "manifest.json")
    require(manifest["boot_config_sha256"] == BOOT
            and manifest["elf_sha256"] == sha((build / "zephyr/zephyr.elf").read_bytes())
            and read(package / "boot-config.json") == read(INPUTS / "bl32-z.json"),
            "Boot recipe or ELF mismatch")
    log = (package / "generate.log").read_text()
    require(any(SKU in line and "Rev: A0" in line for line in log.splitlines()),
            "Wrong SETOOLS device revision")
    raw = (build / "zephyr/zephyr.bin").read_bytes()
    require((package / "zephyr.bin").read_bytes() == raw + bytes(-len(raw) % 16)
            and sha((package / "bl32.bin").read_bytes()) == BL32, "Staged image mismatch")
    text = (package / "app-package-map.txt").read_text().replace("\0", "")
    start = int(re.search(r"APP Package Start Address:\s*(0x[\da-fA-F]+)", text)[1], 16)
    toc = (package / "AppTocPackage.bin").read_bytes()
    crc, table, base, size = struct.unpack("<4I", toc[-16:])
    require(start == base and size == len(toc) and start + size == 0x80580000
            and start <= table < 0x80580000 - 16
            and zlib.crc32(toc[table - start:-16]) == crc, "ATOC bounds or CRC mismatch")
    require(re.findall(r"entry for (\w+)", text) ==
            ["DEVICE", "BOOTLOAD", "A32_APP", "HP_APP", "HE_APP"], "Unexpected ATOC entries")
    for name, digest in (("app-device-config.bin", DEVICE), ("m55_stub_hp.bin", STUB),
                         ("m55_stub_he.bin", STUB)):
        row, = [line.split() for line in text.splitlines() if line.endswith(name)]
        offset, length = int(row[0], 16) - start, int(row[2])
        require(0 <= offset < offset + length <= table - start
                and sha(toc[offset:offset + length]) == digest, f"Wrong embedded {name}")
    images = [("bl32.bin", 0x80002000), ("zephyr.bin", 0x80100000), ("AppTocPackage.bin", start)]
    end = 0x80000000
    for image, (name, address) in zip(manifest["images"], images, strict=True):
        blob = (package / name).read_bytes()
        require(address >= end and address % 16 == 0 and len(blob) % 16 == 0
                and image == dict(file=name, address=hex(address), size=len(blob), sha256=sha(blob)),
                f"Wrong manifest, alignment or overlap: {name}")
        end = address + len(blob)
    return images


def package(root):
    build = root / "build"
    with tempfile.TemporaryDirectory(prefix="setools-") as tmp:
        work = Path(tmp)
        prepare_toolkit(work)
        env = dict(os.environ, BUILD_DIR=str(build), BUILD_PYTHON=sys.executable,
                   ALIF_SECURITY_TOOLKIT=str(work), ALIF_BL32=str(INPUTS / "bl32_e8.bin"),
                   ALIF_BOOT_CONFIG=str(INPUTS / "bl32-z.json"))
        subprocess.run(["sh", "scripts/prepare_boot.sh"], cwd=APP, env=env, check=True)
    images = verify(build)
    output = build / "jlink-package"
    lines = ["### LS0 A0 package verified offline", "", "| Image | MRAM | Bytes | SHA-256 |",
             "|---|---|---:|---|"]
    for name, addr in images:
        blob = (output / name).read_bytes()
        lines.append(f"| {name} | `{addr:#010x}` | {len(blob)} | `{sha(blob)}` |")
    lines.extend(["", f"Local output: `{output}`. No probe access in this step."])
    summary("\n".join(lines))


def programmer(serial, device, script, output):
    exe = SITE / "JLink/JLinkExe"
    cmd = [str(exe), "-NoGui", "1", "-ExitOnError", "1", "-SelectEmuBySN", serial,
           "-device", SKU + "_" + device, "-if", "SWD", "-speed", "1000",
           "-CommandFile", script]
    with (output / (script + ".log")).open("w") as log:
        subprocess.run(cmd, cwd=output, stdout=log, stderr=subprocess.STDOUT,
                       timeout=300, check=True)
    return (output / (script + ".log")).read_text(errors="replace")


def program(build):
    import e8_verify

    images = verify(build)
    serial = (INPUTS / "probe-serial").read_text().strip()
    require(re.fullmatch(r"[1-9][0-9]{8,11}", serial), "Invalid configured serial")
    matches = []
    for dev in Path("/sys/bus/usb/devices").glob("*/idVendor"):
        sn = dev.parent / "serial"
        if dev.read_text().strip() == "1366" and sn.exists():
            if sn.read_text().strip().lstrip("0") == serial:
                matches.append(dev.parent)
    require(len(matches) == 1, "Expected exactly one matching DK-E8 probe. No writes attempted.")
    output = build / "jlink-package"
    # Use only checked filenames and addresses. Never execute a downloaded command file.
    commands = ["connect", "h"]
    for name, addr in images:
        commands += [f'loadbin "{name}", 0x{addr:08X}', f'verifybin "{name}", 0x{addr:08X}']
    (output / "program.jlink").write_text("\n".join(commands + ["g", "IsHalted", "q", ""]))
    reset = (APP / "debug/reset-pin.jlink").read_text()
    require(reset.splitlines() == ["connect", "ClrRESET", "Sleep 100", "SetRESET", "q"],
            "Unexpected reset commands")
    (output / "reset.jlink").write_text(reset)

    def reset_board():
        log = programmer(serial, "A32_0", "reset.jlink", output)
        if "Script processing completed." not in log or "SetRESET" not in log:
            raise RuntimeError("Check reset log")

    with e8_verify.open_uart(serial) as uart:
        log = programmer(serial, "M55_HP", "program.jlink", output)
        require(log.count("Verify successful.") == 3 and "Script processing completed." in log,
                "Incomplete readback. Inspect the private J-Link log before any further action.")
        summary("Three image readbacks passed. Starting reset and runtime checks.")
        e8_verify.run(uart, reset_board, output, summary)


def main():
    os.umask(0o077)
    command, = sys.argv[1:]
    build = os.environ["BUILD_RUN"]
    mode = os.environ["MODE"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    job = os.environ["GITHUB_RUN_ID"]
    require(all(re.fullmatch(r"[1-9][0-9]{0,18}", n) for n in (build, job, attempt)),
            "Expected decimal GitHub run identifiers")
    expected_workflow = f"{repository()}/.github/workflows/alif-e8-deploy.yml@refs/heads/main"
    require(os.environ["GITHUB_REF"] == "refs/heads/main"
            and os.environ.get("GITHUB_WORKFLOW_REF") == expected_workflow
            and os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch", "Manual main runs only")
    require(mode in ("package", "program"), "Unknown mode")
    if mode == "program":
        require(attempt == "1" and os.environ["CONFIRMATION"] == f"PROGRAM {build}",
                "Programming needs a new dispatch and exact PROGRAM <build run ID> confirmation")
    root = Path.home() / "packages" / f"{job}-{attempt}"
    if command == "download":
        download(root, build)
        return
    source = read(root / "source.json")
    require(str(source["id"]) == build, "Wrong build run")
    validate(root / "build", source)
    if command == "package":
        package(root)
    elif command == "program" and mode == "program":
        program(root / "build")
    else:
        raise SystemExit("Programming is disabled")


if __name__ == "__main__":
    main()
