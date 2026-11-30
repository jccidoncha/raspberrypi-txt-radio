"""Network Mode (NMP-1) on the team PCB, driven by the shared MTP-Protocol-NM clone.

The NM implementation is NOT vendored in this repo (the upstream repo ships no
license): deploy/install-nm.sh clones sofiavaleero/MTP-Protocol-NM at
PINNED_COMMIT into NM_HOME with its own venv (pyrf24, SPIDEV backend). This
module only adapts our PCB pinout, the GO/STOP button and the USB flow to the
upstream main.py CLI. Standard library only; no hardware access at import.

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

NM_HOME = Path(os.environ.get("NM_HOME", "/opt/pt-radio/nm"))
PINNED_COMMIT = "c77ce6959531351560f9ad25df1831b20b7e6d04"  # upstream "v1", 2026-11-23
FLAG_NAME = "nm.flag"
# From nmp.py: MAX_CHUNKS * CHUNK_SIZE - HEADER.size. Files larger than this are
# silently truncated by upstream, so the USB flow must reject them instead.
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


def check_clone(home):
    """The pinned upstream clone must exist; a different commit only warns."""
    home = Path(home)
    if not (home / "main.py").is_file():
        raise NMError("NM clone missing at {}; run deploy/install-nm.sh".format(home))
    result = subprocess.run(["git", "-C", str(home), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=False)
    commit = result.stdout.strip()
    if result.returncode != 0:
        log.warning("NM clone at %s is not a git checkout; version unverified", home)
    elif commit != PINNED_COMMIT:
        log.warning("NM clone at %s is %s, not the pinned %s", home, commit, PINNED_COMMIT)
    return home


def build_command(input_path=None, output_path=None, home=None, pa=None):
    """The upstream main.py invocation for our PCB. Exactly one of the paths is
    usual: --input for a TX node, --output for an RX node (default is only a
    fallback). --go starts immediately; STOP comes from the button or SIGTERM."""
    home = check_clone(home or NM_HOME)
    pa = (pa or os.environ.get("NM_PA", "low")).strip().lower()
    if pa not in PA_LEVELS:
        raise NMError("NM_PA must be one of {}; got {!r}".format("/".join(PA_LEVELS), pa))
    venv_python = home / ".venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    command = [python, str(home / "main.py"), "--radio", "nrf24",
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
