"""Unattended USB flow around quick_mode.py: USB TXT -> SD -> radio -> SD -> USB.

Runs as a service on each Pi. The USB stick decides the role:
  * exactly one root-level .txt on the stick -> TX that file;
  * no root-level .txt -> RX, saved on the SD first, then copied to <stick>/received/.
The radio code is not touched: this wrapper only stages files and starts
quick_mode.py. Radio saves go to the SD because os.link (atomic no-overwrite save)
does not work on FAT32/exFAT. Standard library only; no hardware access at import.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import cstp24

REPO = Path(__file__).resolve().parent
MOUNT = Path(os.environ.get("PT_MOUNT", "/mnt/pt-usb"))
STATE = Path(os.environ.get("PT_STATE", "/var/lib/pt-radio"))
# Staging cap for the stick copy; the radio layer enforces the stricter
# protocol cap (1 MiB for legacy PT/1, 64 MiB for CSTP-24 in-memory staging).
MAX_STAGED_BYTES = 64 * 1024 * 1024
ALLOWED_FS = ("vfat", "exfat", "ext2", "ext3", "ext4")
RECEIVED_DIR = "received"
LED_HOLD = 10.0


def log(message):
    print("[usb-autorun] {}".format(message), file=sys.stderr, flush=True)


class FlowError(Exception):
    pass


def run(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True)


# ---- USB device discovery -------------------------------------------------

def usb_candidates(lsblk):
    """Mountable filesystems on USB disks from `lsblk -J`; SD (mmcblk) is never listed."""
    found = []
    for disk in lsblk.get("blockdevices", []):
        if disk.get("type") != "disk" or disk.get("tran") != "usb":
            continue
        parts = [c for c in disk.get("children") or [] if c.get("type") == "part"]
        for node in (parts or [disk]):
            if node.get("fstype"):
                found.append({"path": node["path"], "fstype": node["fstype"],
                              "mountpoint": node.get("mountpoint"),
                              "label": node.get("label")})
    return found


def find_usb():
    out = run("lsblk", "-J", "--tree", "-o", "PATH,TYPE,TRAN,FSTYPE,MOUNTPOINT,LABEL").stdout
    found = usb_candidates(json.loads(out))
    if not found:
        return None
    if len(found) > 1:
        raise FlowError("more than one USB filesystem present; use one stick with one partition")
    if found[0]["fstype"] not in ALLOWED_FS:
        raise FlowError("unsupported USB filesystem: {}".format(found[0]["fstype"]))
    return found[0]


def mount_usb(device, writable=False):
    if device["mountpoint"] not in (None, "", str(MOUNT)):
        raise FlowError("USB already mounted at {}; unmount it first".format(device["mountpoint"]))
    MOUNT.mkdir(parents=True, exist_ok=True)
    if device["mountpoint"] != str(MOUNT):
        run("mount", "-t", device["fstype"], "-o", "ro,nosuid,nodev,noexec",
            device["path"], str(MOUNT))
    if writable:
        remount_rw()


def remount_rw():
    run("mount", "-o", "remount,rw,sync", str(MOUNT))


def unmount_usb():
    run("sync", check=False)
    result = run("umount", str(MOUNT), check=False)
    if result.returncode != 0:
        raise FlowError("umount failed: {}".format(result.stderr.strip()))


# ---- file helpers ----------------------------------------------------------

def root_txt_files(directory):
    return sorted(p for p in Path(directory).iterdir()
                  if p.is_file() and p.suffix.lower() == ".txt"
                  and not p.name.startswith("."))


def same_bytes(a, b):
    a, b = Path(a), Path(b)
    return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()


def fsync_dir(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def copy_new_verified(source, destination):
    """Copy to a hidden temp name, fsync, compare, then rename. Never overwrites."""
    source, destination = Path(source), Path(destination)
    if os.path.lexists(destination):
        raise FileExistsError(str(destination))
    temp = destination.with_name(".pt-" + destination.name + ".partial")
    try:
        with source.open("rb") as src, temp.open("xb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        if not same_bytes(source, temp):
            raise FlowError("copy verification failed (bytes differ)")
        if os.path.lexists(destination):
            raise FileExistsError(str(destination))
        os.rename(temp, destination)
        fsync_dir(destination.parent)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)
    if not same_bytes(source, destination):
        raise FlowError("final verification failed (bytes differ)")


def stage_tx(usb_file, stage_dir):
    """Copy the stick's TXT to the SD, verified. The stage dir is cleared first."""
    stage_dir = Path(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    for old in stage_dir.iterdir():
        if old.is_file():
            old.unlink()
    if usb_file.stat().st_size > MAX_STAGED_BYTES:
        raise FlowError("TXT exceeds 64 MiB staging limit")
    target = stage_dir / "tx.txt"
    copy_new_verified(usb_file, target)
    return target


def verified_prefix_bytes(part):
    """Verified continuous prefix length of a .cstp-part file, from its
    checkpoint. Chunks commit in order only after CRC verification, so the
    prefix up to next_chunk_index * 4096 (clamped to the actual size, which
    drops an uncheckpointed crash tail) is certified-correct content. None
    when the checkpoint is missing or corrupt: unverifiable bytes never
    leave the SD."""
    state = part.with_name(part.name[:-len(".cstp-part")] + ".cstp-state")
    try:
        parsed = cstp24.parse_state(state.read_bytes())
    except OSError:
        return None
    if parsed is None:
        return None
    verified = min(parsed[2] * cstp24.CHUNK_BYTES, part.stat().st_size)
    return verified if verified > 0 else None


def export_partials(device, rx_dir):
    """Copy the verified prefix of every interrupted transfer to the stick as
    <stick>/received/<name>.partial.txt, so a stopped run still scores its
    correct continuous prefix. Same guard as deliver_pending: RX sticks only,
    nothing is ever overwritten, and the .cstp-part stays for a later resume.
    Best effort: problems are logged, never raised. Returns the total verified
    bytes exported (0 when there was nothing to export or it failed)."""
    exported = 0
    try:
        rx_dir = Path(rx_dir)
        parts = [p for p in sorted(rx_dir.glob("*.cstp-part"))
                 if verified_prefix_bytes(p) is not None]
        if not parts:
            return 0
        mount_usb(device)
        if root_txt_files(MOUNT):
            unmount_usb()
            raise FlowError("stick has a root .txt; not delivering partials to a TX stick")
        remount_rw()
        try:
            for part in parts:
                verified = verified_prefix_bytes(part)
                staging = part.with_name(part.name + ".export-tmp")
                with part.open("rb") as source, staging.open("wb") as target:
                    target.write(source.read(verified))
                try:
                    stem = part.name[:-len(".cstp-part")]
                    if stem.endswith(".txt"):
                        stem = stem[:-len(".txt")]
                    target = save_to_usb(staging, MOUNT,
                                         name="{}.partial.txt".format(stem))
                    exported += verified
                    log("verified prefix on USB: {}/{} ({} bytes)".format(
                        RECEIVED_DIR, target.name, verified))
                finally:
                    staging.unlink(missing_ok=True)
        finally:
            unmount_usb()
    except Exception as error:
        log("partial export skipped: {}".format(error))
    return exported


def next_rx_path(rx_dir):
    rx_dir = Path(rx_dir)
    rx_dir.mkdir(parents=True, exist_ok=True)
    number = 1
    while any((rx_dir / "rx_{:04d}{}".format(number, ext)).exists()
              for ext in (".txt", ".delivered")):
        number += 1
    return rx_dir / "rx_{:04d}.txt".format(number)


def save_to_usb(received, usb_root, name=None):
    """Copy a received file into <usb>/received/. Identical content already there
    counts as done; a different file never gets overwritten. Returns the USB path."""
    out = Path(usb_root) / RECEIVED_DIR
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise FlowError("'{}' on the stick is a symlink or not a directory".format(RECEIVED_DIR))
    out.mkdir(exist_ok=True)
    for existing in sorted(out.glob("*.txt")):
        if (not existing.name.startswith(".") and existing.is_file()
                and not existing.is_symlink() and same_bytes(received, existing)):
            return existing
    if name is not None:
        target = out / name
        number = 2
        while os.path.lexists(target):
            target = out / "{}_{}.txt".format(name[:-len(".txt")], number)
            number += 1
    else:
        number = 1
        while os.path.lexists(out / "rx_{:04d}.txt".format(number)):
            number += 1
        target = out / "rx_{:04d}.txt".format(number)
    copy_new_verified(received, target)
    return target


# ---- radio + LED -----------------------------------------------------------

PA_LEVELS = ("min", "low", "high", "max")


def pt_pa():
    """PT_PA from the env file; unset or empty keeps the reviewed MIN profile."""
    pa = os.environ.get("PT_PA", "").strip().lower()
    if not pa:
        return "min"
    if pa not in PA_LEVELS:
        raise FlowError("PT_PA must be one of {}; got {!r}".format("/".join(PA_LEVELS), pa))
    return pa


def config():
    rate = os.environ.get("PT_RATE", "")
    if rate not in ("250k", "2m"):
        raise FlowError("PT_RATE must be 250k or 2m (set in the env file)")
    if os.environ.get("PT_HARDWARE_CHECKED") != "yes":
        raise FlowError("PT_HARDWARE_CHECKED=yes is the owner's attestation; not set")
    pt_pa()  # validate early: a bad PT_PA refuses the round like a bad PT_RATE
    extra = os.environ.get("PT_EXTRA_ARGS", "--batch").split()
    return rate, extra


def radio_command(role, path, rate, extra):
    python = os.environ.get("PT_PYTHON", sys.executable)
    return [python, str(REPO / "quick_mode.py"), role, str(path),
            "--rate", rate, "--hardware-checked", "--auto-finish",
            "--pa", pt_pa(), *extra]


def run_radio(role, path, rate, extra):
    command = radio_command(role, path, rate, extra)
    log("starting " + " ".join(command[2:]))
    return subprocess.run(command, cwd=REPO).returncode


def show(color, seconds=LED_HOLD):
    """Best-effort final LED state through the existing ButtonLed. Never raises."""
    try:
        import quick_mode
        with quick_mode.ButtonLed("usb", interactive_led=False) as led:
            led.color(color)
            time.sleep(seconds)
    except BaseException as error:
        log("LED unavailable: {}".format(error))


GREEN, RED = (0, 1, 0), (1, 0, 0)
MAGENTA = (1, 0, 1)  # partial result on the stick (operator stop)


# ---- one cycle -------------------------------------------------------------

def pending_files(rx_dir):
    """Received on the SD but not yet verified on a stick."""
    rx_dir = Path(rx_dir)
    return sorted(rx_dir.glob("rx_*.txt")) if rx_dir.is_dir() else []


def deliver_pending(device, rx_dir):
    """Copy every pending SD file to the stick. The stick must be an RX stick
    (no root .txt): a TX stick or a swapped-in TX stick never receives files."""
    mount_usb(device)
    if root_txt_files(MOUNT):
        unmount_usb()
        raise FlowError("stick has a root .txt; not delivering received files to a TX stick")
    remount_rw()
    for received in pending_files(rx_dir):
        target = save_to_usb(received, MOUNT)
        log("verified on USB: {}/{}".format(RECEIVED_DIR, target.name))
        received.rename(received.with_suffix(".delivered"))
    unmount_usb()


def cycle(device):
    """Returns True on a fully completed cycle. Raises FlowError on a failure."""
    rate, extra = config()
    rx_dir = STATE / "rx"
    mount_usb(device)
    files = root_txt_files(MOUNT)
    if len(files) > 1:
        raise FlowError("more than one .txt on the stick root: {}".format(
            ", ".join(f.name for f in files)))
    if nm_flag_present(MOUNT):
        return nm_cycle(device, files)
    if files:
        log("role TX: {}".format(files[0].name))
        staged = stage_tx(files[0], STATE / "tx")
        unmount_usb()
        if run_radio("tx", staged, rate, extra) != 0:
            raise FlowError("TX not confirmed (quick_mode exit non-zero)")
        return True
    log("role RX: no .txt on the stick root")
    unmount_usb()
    if pending_files(rx_dir):
        log("delivering earlier received file(s) first; no radio this round")
        deliver_pending(device, rx_dir)
        export_partials(device, rx_dir)
        return True
    received = next_rx_path(rx_dir)
    code = run_radio("rx", received, rate, extra)
    if code == 2:  # Operator stop: the verified prefix is the partial result.
        log("RX stopped by operator; exporting verified prefix")
        exported = export_partials(device, rx_dir)
        return "partial" if exported > 0 else "stopped-empty"
    if code != 0 or not received.exists():
        # An interrupted run still leaves its verified prefix in .cstp-part;
        # put it on the stick before reporting the failure.
        export_partials(device, rx_dir)
        raise FlowError("RX failed; verified partial prefix (if any) is on the stick")
    device = find_usb()
    if device is None:
        raise FlowError("USB removed before delivery; file kept on SD and delivered on next stick")
    deliver_pending(device, rx_dir)
    return True


# ---- Network Mode (NMP-1) --------------------------------------------------

def nm_flag_present(root):
    """Local import keeps the Quick Mode path free of nm_mode at module load."""
    import nm_mode
    return nm_mode.flag_present(root)


def nm_cycle(device, files):
    """One Network Mode round: the stick carries nm.flag. GO is automatic; the
    button (BCM20) sends STOP. TX stages to the SD like Quick Mode; RX writes to
    the SD and reaches the stick only when complete (upstream saves nothing on
    an incomplete STOP). PT_RATE is validated by config() but unused here."""
    import nm_mode
    rx_dir = STATE / "rx"
    if files:
        log("NM role TX: {}".format(files[0].name))
        if files[0].stat().st_size > nm_mode.MAX_FILE:
            raise FlowError("NM accepts at most {} bytes; {} is larger and would "
                            "be silently truncated".format(nm_mode.MAX_FILE, files[0].name))
        staged = stage_tx(files[0], STATE / "tx")
        unmount_usb()
        if nm_mode.run(nm_mode.build_command(input_path=staged)) != 0:
            raise FlowError("NM TX ended with an error (see the service log)")
        return True
    log("NM role RX: no .txt on the stick root")
    unmount_usb()
    if pending_files(rx_dir):
        log("delivering earlier received file(s) first; no radio this round")
        deliver_pending(device, rx_dir)
        return True
    output = next_rx_path(rx_dir)
    result = nm_mode.run(nm_mode.build_command(output_path=output))
    # Upstream writes the output only on a complete STOP, so existence alone
    # marks completion; an empty file is valid in NMP-1 (one empty chunk).
    complete = output.exists()
    if not complete:
        output.unlink(missing_ok=True)
        if result != 0:
            raise FlowError("NM RX ended with an error (see the service log)")
        raise FlowError("NM STOP before the file completed; nothing saved "
                        "(upstream keeps only complete files)")
    device = find_usb()
    if device is None:
        raise FlowError("USB removed before delivery; file kept on SD and delivered on next stick")
    deliver_pending(device, rx_dir)
    return True


def wait_removed():
    while find_usb() is not None:
        time.sleep(1)


def step():
    """One main-loop iteration. No GPIO (LED) is touched until config is valid."""
    try:
        config()
    except FlowError as error:
        log("CONFIG ERROR: {}".format(error))
        time.sleep(10)
        return
    try:
        device = find_usb()
    except FlowError as error:
        log("ERROR: {}".format(error))
        show(RED, 3)
        time.sleep(3)
        return
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        log("ERROR reading devices: {}".format(error))
        time.sleep(3)
        return
    if device is None:
        time.sleep(1)
        return
    time.sleep(1)  # let the stick settle
    try:
        outcome = cycle(device)
        if outcome == "partial":
            show(MAGENTA)
            log("partial result on the stick; remove the stick to arm the next round")
        elif outcome == "stopped-empty":
            log("stopped before any verified data; nothing to score")
            show(RED, 3)
        else:
            show(GREEN)
            log("done; remove the stick to arm the next round")
        wait_removed()
    except (FlowError, OSError, subprocess.CalledProcessError) as error:
        log("ERROR: {}".format(error))
        try:
            unmount_usb()
        except Exception:
            pass
        show(RED)
        time.sleep(2)


def main():
    log("waiting for USB stick")
    while True:
        step()


if __name__ == "__main__":
    sys.exit(main())
