"""Network Mode (NMP-1) on the team PCB, wrapping the implementation in
network_mode/. This module is the team C adaptation layer: our PCB pinout,
the GO/STOP button and the USB flow, all passed to the main.py CLI.
Standard library only; no hardware access at import.

PCB mapping (MTP PCB, definitive): CE = BCM25, CSN = spidev0.0 (BCM8), button
BCM20 = STOP (GO is automatic via --go: inserting the stick starts the mode).
Upstream defaults (CE GPIO22, button GPIO17) are the old team pins, not ours.
"""
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

log = logging.getLogger("nm_mode")

SOURCE = Path(__file__).resolve().parent / "network_mode"
FLAG_NAME = "nm.flag"
# From nmp.py: MAX_CHUNKS * CHUNK_SIZE - HEADER.size. Files larger than this are
# silently truncated by upstream, so the USB flow must reject them instead.
# tests/test_nm_mode.py asserts this stays in sync with network_mode/nmp.py.
MAX_FILE = 858
# Team PCB wiring: CE on BCM25; CSN is the SPIDEV selector 10*bus+CS = 0 (spidev0.0, BCM8).
CE_BCM = 25
CSN = 0
PA_LEVELS = ("min", "low", "high", "max")
BUTTON_POLL = 0.05


class NMError(Exception):
    pass


def flag_present(root):
    """True when the stick root carries an nm.flag file (case-insensitive)."""
    try:
        return any(p.is_file() and p.name.lower() == FLAG_NAME
                   for p in Path(root).iterdir())
    except OSError:
        return False


def check_source(source):
    """The NMP-1 files must all be present."""
    source = Path(source)
    missing = [name for name in ("main.py", "nmp.py", "radio.py")
               if not (source / name).is_file()]
    if missing:
        raise NMError("NM source at {} is missing: {}".format(
            source, ", ".join(missing)))
    return source


def build_command(input_path=None, output_path=None, source=None, pa=None):
    """The upstream main.py invocation for our PCB. Exactly one of the paths is
    usual: --input for a TX node, --output for an RX node (default is only a
    fallback). --go starts immediately; STOP comes from the button or SIGTERM.
    Runs on the repo venv, which needs pyrf24==0.6.0 (deploy/install-nm.sh)."""
    source = check_source(source or SOURCE)
    if output_path is None and input_path is not None:
        # A TX node still has a complete file at STOP (its own source) and
        # upstream would write it to the default received.bin in the repo
        # folder; discard it instead of littering the SD or failing the round.
        output_path = "/dev/null"
    pa = (pa or os.environ.get("NM_PA", "low")).strip().lower()
    if pa not in PA_LEVELS:
        raise NMError("NM_PA must be one of {}; got {!r}".format("/".join(PA_LEVELS), pa))
    python = os.environ.get("PT_PYTHON", sys.executable)
    command = [python, str(source / "main.py"), "--radio", "nrf24",
               "--ce", str(CE_BCM), "--csn", str(CSN), "--pa", pa, "--go"]
    if input_path is not None:
        command += ["--input", str(input_path)]
    if output_path is not None:
        command += ["--output", str(output_path)]
    return command


def _stop_on_button(proc):
    """White LED while NM runs; a BCM20 press sends SIGINT (upstream STOP, which
    saves the file only when complete). Returns when the process exits. Without
    GPIO the process simply runs until it ends or the service stops it."""
    import quick_mode  # pigpio stack; only reachable on the board
    with quick_mode.ButtonLed("nm") as led:
        led.color((1, 1, 1))  # white = press the button to STOP
        pressed_at = None
        while proc.poll() is None:
            if led._call(led.pi.read, led.BUTTON) == 0:
                if pressed_at is None:
                    pressed_at = time.monotonic()
                elif time.monotonic() - pressed_at >= led.DEBOUNCE:
                    log.info("button STOP")
                    proc.send_signal(signal.SIGINT)
                    break
            else:
                pressed_at = None
            time.sleep(BUTTON_POLL)
    proc.wait()
    return proc.returncode


def run(command, use_button=True):
    """Run NM to STOP. Returns the exit code (0 = clean STOP; the RX output file
    exists only when the file completed, per upstream semantics)."""
    proc = subprocess.Popen(command, cwd=str(Path(command[1]).parent))
    if not use_button:
        return proc.wait()
    try:
        return _stop_on_button(proc)
    except Exception as error:
        log.warning("button/LED unavailable (%s); NM runs until SIGTERM", error)
        return proc.wait()
