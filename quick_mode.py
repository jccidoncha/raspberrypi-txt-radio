"""Local SD TXT CLI: legacy dry-run or explicitly gated PT/1 tx/rx."""
import argparse
import importlib
from importlib import metadata
from contextlib import contextmanager, nullcontext
from collections import deque
import fcntl
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import time
import zlib

import cstp24
import transfer
# CSTP-24 transfers chunk from memory, so a host-side cap still applies; the
# legacy PT/1 wire format itself caps at transfer.MAX_BYTES (1 MiB).
CSTP24_MAX_BYTES = 64 * 1024 * 1024

from transfer import (MAX_BYTES, TOTAL_TIMEOUT, RECEIPT_LINGER,
                      crc32, decode, encode, receive_v1, send_v1,
                      unpack_packet, expected_reply, START, DATA, FINISH)

BATCH_MAGIC = b"PT1DIR\x00\n"
COMPRESS_MAGIC = b"PT1Z\x00\n"


def console(message):
    """Milestones go to stderr; stdout remains the final machine-readable JSON."""
    print("[{:.3f}] {}".format(time.monotonic(), message), file=sys.stderr, flush=True)


def _enable_field_optimizations():
    """Activate large-file C-CRC32, extended timeouts and socket recovery fixes in --batch mode."""
    import radio_adapter
    transfer.crc32 = lambda content: zlib.crc32(content) & 0xffffffff
    transfer.START_TIMEOUT = 180.0
    transfer.IDLE_TIMEOUT = 60.0
    transfer.TOTAL_TIMEOUT = 3600.0
    transfer.ATTEMPTS = 25
    transfer.REPLY_TIMEOUT = 0.40
    transfer.RECEIPT_LINGER = 0.40

    def _safe_socket_call(self, name, *args):
        try:
            self.raw.settimeout(radio_adapter.IO_TIMEOUT)
            return getattr(self.raw, name)(*args)
        except OSError:
            self.io.broken = True
            raise

    radio_adapter._DeadlineSocket._call = _safe_socket_call
    radio_adapter.SEND_TIMEOUT = 0.35
    radio_adapter.CLEANUP_TIMEOUT = 0.50
    cstp24.TOTAL_TIMEOUT = 3600.0


def maybe_compress(data: bytes, enabled: bool) -> bytes:
    if not enabled or len(data) < 256 or data.startswith(COMPRESS_MAGIC):
        return data
    compressed = COMPRESS_MAGIC + zlib.compress(data, level=9)
    if len(compressed) < len(data):
        console("Lossless air compression active: {} bytes -> {} bytes".format(
            len(data), len(compressed)))
        return compressed
    return data


def maybe_decompress(data: bytes) -> bytes:
    if data.startswith(COMPRESS_MAGIC):
        return zlib.decompress(data[len(COMPRESS_MAGIC):])
    return data


class LoggedTxRadio:
    """Observe actual TX requests/replies without changing PT/1 or claiming RF proof."""
    def __init__(self, radio, total, debug=False, ui=None):
        self.radio, self.total, self.debug, self.ui = radio, total, debug, ui
        self.pending = None
        self.attempts = 0
        self.accepted_bytes = 0
        self.next_progress = 0

    def send(self, frame):
        kind, session, sequence, body = unpack_packet(frame)
        if self.pending == frame:
            self.attempts += 1
        else:
            self.pending, self.attempts = frame, 1
        if self.debug or self.attempts > 1 or kind in (START, FINISH):
            console("TX {} seq={} attempt={} (link ACK is not file saved)".format(
                {START: "START", DATA: "DATA", FINISH: "FINISH"}[kind],
                sequence, self.attempts))
        ack = self.radio.send(frame)
        if self.ui is not None and ack:
            self.ui.pulse_activity()
        if self.debug:
            console("TX link ACK observed={}".format(bool(ack)))
        return ack

    def receive(self, timeout):
        frame = self.radio.receive(timeout)
        if frame is None:
            if self.debug:
                console("TX reply wait expired; no matching receipt yet")
        elif self.pending is not None and frame == expected_reply(self.pending):
            if self.ui is not None:
                self.ui.pulse_activity()
            kind, session, sequence, body = unpack_packet(self.pending)
            if kind == DATA:
                self.accepted_bytes = min(self.total, sequence * 16)
                percent = (100 * self.accepted_bytes // self.total) if self.total else 100
                if self.debug or percent >= self.next_progress:
                    console("TX peer accepted data {}/{} bytes ({}%); NOT saved yet".format(
                        self.accepted_bytes, self.total, percent))
                    self.next_progress = (percent // 10 + 1) * 10
            elif kind == FINISH:
                console("TX matching remote SAVED receipt observed; awaiting normal cleanup")
            elif self.debug:
                console("TX matching START ACK observed")
        elif self.debug:
            console("TX unrelated reply ignored by protocol")
        return frame


class LoggedRxRadio:
    """Observe incoming RX frames and pulse activity LED when interactive UI is active."""
    def __init__(self, radio, debug=False, ui=None):
        self.radio, self.debug, self.ui = radio, debug, ui
        self.last_logged_pct = -1
        self.total_bytes = 0

    def send(self, frame):
        ack = self.radio.send(frame)
        if self.ui is not None:
            self.ui.pulse_activity()
        return ack

    def receive(self, timeout):
        frame = self.radio.receive(timeout)
        if frame is not None:
            if self.ui is not None:
                self.ui.pulse_activity()
            try:
                kind, session, sequence, body = unpack_packet(frame)
                if kind == START:
                    import struct
                    self.total_bytes = struct.unpack("!I", body[:4])[0]
                    console("RX START received! Incoming air payload: {} bytes".format(self.total_bytes))
                    self.last_logged_pct = -1
                elif kind == DATA and self.total_bytes > 0:
                    rx_bytes = min(self.total_bytes, sequence * 16)
                    pct = (100 * rx_bytes) // self.total_bytes
                    if self.debug or sequence == 1 or pct >= self.last_logged_pct + 5:
                        console("RX receiving DATA seq={} ({}/{} bytes, {}%)".format(
                            sequence, rx_bytes, self.total_bytes, pct))
                        self.last_logged_pct = (pct // 5) * 5
                elif kind == FINISH:
                    console("RX FINISH packet received! Verifying CRC32 and saving...")
            except Exception:
                pass
        return frame


def read_txt(path, limit=MAX_BYTES):
    if path.suffix.lower() != ".txt":
        raise ValueError("input must be a .txt file")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("input must be a regular local file")
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file exceeds {} MiB limit".format(limit // (1024 * 1024)))
    return data


def load_tx_payload(path, batch=False, compress=False, limit=MAX_BYTES):
    if path.is_dir():
        if not batch:
            txt_files = sorted(
                p for p in path.iterdir()
                if p.is_file() and p.suffix.lower() == ".txt" and not p.name.startswith(".")
            )
            if len(txt_files) == 1:
                raw = read_txt(txt_files[0], limit)
                return maybe_compress(raw, compress), [txt_files[0].name]
            raise ValueError("input must be a .txt file (or pass --batch for directories)")
        txt_files = sorted(
            p for p in path.iterdir()
            if p.is_file() and p.suffix.lower() == ".txt" and not p.name.startswith(".")
        )
        if not txt_files:
            raise ValueError(f"no .txt files found in directory {path}")
        parts = [BATCH_MAGIC, len(txt_files).to_bytes(4, "big")]
        names = []
        for f in txt_files:
            raw_name = f.name.encode("utf-8")
            file_bytes = read_txt(f, limit)
            parts.extend([len(raw_name).to_bytes(2, "big"), raw_name,
                          len(file_bytes).to_bytes(4, "big"), file_bytes])
            names.append(f.name)
        payload = maybe_compress(b"".join(parts), compress)
        if len(payload) > limit:
            raise ValueError("combined directory payload exceeds {} MiB limit".format(
                limit // (1024 * 1024)))
        return payload, names
    raw = read_txt(path, limit)
    return maybe_compress(raw, compress), [path.name]


def unpack_batch_payload(data):
    if not data.startswith(BATCH_MAGIC):
        return None
    idx = len(BATCH_MAGIC)
    count = int.from_bytes(data[idx:idx + 4], "big")
    idx += 4
    items = []
    for _ in range(count):
        name_len = int.from_bytes(data[idx:idx + 2], "big")
        idx += 2
        name = data[idx:idx + name_len].decode("utf-8")
        idx += name_len
        size = int.from_bytes(data[idx:idx + 4], "big")
        idx += 4
        items.append((name, data[idx:idx + size]))
        idx += size
    return items


class CompletedFile:
    """Same-directory staging + atomic no-replace publication on a local POSIX FS."""

    def __init__(self, path, batch=False):
        self.path = path
        self.stage = None
        self.batch = batch
        self.is_dir_target = batch and (path.exists() and path.is_dir() or path.suffix == "")
        if not self.is_dir_target:
            if path.suffix.lower() != ".txt":
                raise ValueError("output must be an explicit .txt path")
            if os.path.lexists(path):
                raise FileExistsError("output already exists; choose a new path")

    def __enter__(self):
        if self.is_dir_target:
            self.path.mkdir(parents=True, exist_ok=True)
            return self
        descriptor, name = tempfile.mkstemp(prefix=".pi-txt-", suffix=".partial",
                                            dir=self.path.parent)
        self.stage = Path(name)
        os.close(descriptor)
        return self

    def _atomic_write_single(self, target_path, content):
        if os.path.lexists(target_path):
            target_path.unlink()
        descriptor, name = tempfile.mkstemp(prefix=".pi-txt-", suffix=".partial",
                                            dir=target_path.parent)
        stage = Path(name)
        os.close(descriptor)
        try:
            with stage.open("wb") as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.link(stage, target_path)
            stage.unlink()
            directory = os.open(target_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            stage.unlink(missing_ok=True)

    def save(self, content, air_compressed=True):
        if air_compressed:
            content = maybe_decompress(content)
        batch_items = unpack_batch_payload(content)
        if batch_items is not None:
            out_dir = self.path if self.is_dir_target else self.path.parent
            for name, file_bytes in batch_items:
                self._atomic_write_single(out_dir / name, file_bytes)
            return
        if self.is_dir_target:
            dest = self.path / "ricevuto.txt"
            self._atomic_write_single(dest, content)
            self.path = dest
            return
        with self.stage.open("wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.link(self.stage, self.path)
        self.stage.unlink()
        self.stage = None
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def __exit__(self, kind, value, traceback):
        if self.stage is not None:
            self.stage.unlink(missing_ok=True)


@contextmanager
def hardware_deadline(seconds=None):
    """Linux main-thread watchdog bounds active radio transfer."""
    if seconds is None:
        seconds = int(transfer.TOTAL_TIMEOUT + transfer.RECEIPT_LINGER + 15)

    def expired(signum, frame):
        raise TimeoutError("hardware operation deadline; remote save may be unconfirmed")

    old_handler = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)


@contextmanager
def exclusive_radio():
    """One process owns this radio; no simultaneous local TX and RX."""
    descriptor = os.open("/tmp/pi-astra-radio.lock",
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


class ButtonLed:
    """MTP PCB discrete LEDs (330 ohm to GND): BCM24(R)/12(G)/16(B); button BCM20/GND."""
    PINS = (24, 12, 16)
    BUTTON = 20
    DEBOUNCE = 0.05
    BLINK_INTERVAL = 0.25
    ACTIVITY_MIN_INTERVAL = 0.04

    def __init__(self, role="tx", interactive_led=False, auto_finish=False):
        self.role = role.upper()
        self.auto_finish = auto_finish
        self.interactive_led = interactive_led
        self.pi = None
        self.io = None
        self.outputs = []
        self._last_activity_toggle = 0.0
        self._blue_state = False

    def _call(self, action, *args):
        with self.io.budget(1.0):
            result = self.io.call(action, *args)
        if isinstance(result, int) and result < 0:
            raise OSError("button/LED GPIO command failed")
        return result

    def __enter__(self):
        with hardware_deadline(15):
            return self._open()

    def _open(self):
        if metadata.version("pigpio") != "1.78":
            raise RuntimeError("requires pigpio==1.78")
        from radio_adapter import _PiIO
        pigpio = importlib.import_module("pigpio")
        try:
            self.pi = pigpio.pi("127.0.0.1", 8888, show_errors=False)
            if not self.pi.connected:
                raise OSError("local pigpiod unavailable at 127.0.0.1:8888")
            self.io = _PiIO(self.pi)
            for pin in self.PINS:
                self._call(self.pi.write, pin, 0)
                self.outputs.append(pin)
                self._call(self.pi.set_mode, pin, pigpio.OUTPUT)
            self._call(self.pi.set_mode, self.BUTTON, pigpio.INPUT)
            self._call(self.pi.set_pull_up_down, self.BUTTON, pigpio.PUD_UP)
            console("Button/RGB ready: common GND; LED off; local pigpiod")
            return self
        except BaseException:
            self.close()
            raise

    def color(self, value):
        for pin in self.outputs:
            self._call(self.pi.write, pin, 0)
        for pin, active in zip(self.PINS, value):
            if active:
                self._call(self.pi.write, pin, 1)
        self._blue_state = (value == (0, 0, 1))
        console("LED command completed: {} (physical light not sensed)".format(
            {(0, 0, 0): "off",
             (1, 1, 1): "white / waiting for button press",
             (0, 0, 1): "blue / active TX in progress",
             (0, 1, 0): "green / remote SAVED confirmed",
             (1, 0, 1): "magenta / partial result on the stick",
             (1, 0, 0): "red / TX error or unconfirmed"}.get(value, "custom")))

    def pulse_activity(self):
        if not self.interactive_led:
            return
        now = time.monotonic()
        if now - self._last_activity_toggle >= self.ACTIVITY_MIN_INTERVAL:
            self._blue_state = not self._blue_state
            try:
                self._call(self.pi.write, self.PINS[2], 1 if self._blue_state else 0)
            except Exception:
                pass
            self._last_activity_toggle = now

    def _stable(self, level, blink_rgb=None):
        since = None
        last_toggle = time.monotonic()
        led_on = True
        debounce = 0.02 if self.interactive_led else self.DEBOUNCE
        sleep_step = 0.005 if self.interactive_led else 0.01
        while True:
            value = self._call(self.pi.read, self.BUTTON)
            if value not in (0, 1):
                raise OSError("invalid button GPIO level")
            now = time.monotonic()
            if self.interactive_led and blink_rgb is not None and now - last_toggle >= self.BLINK_INTERVAL:
                led_on = not led_on
                for pin, active in zip(self.PINS, blink_rgb if led_on else (0, 0, 0)):
                    self._call(self.pi.write, pin, 1 if active else 0)
                last_toggle = now
            if value == level:
                if since is None:
                    since = now
                elif now - since >= debounce:
                    return
            else:
                since = None
            time.sleep(sleep_step)

    def stop_requested(self):
        """True when the button is stably pressed again after arming. Polls
        twice over one debounce window; used as the RX stop command."""
        try:
            if self._call(self.pi.read, self.BUTTON) != 0:
                return False
            time.sleep(self.DEBOUNCE)
            return self._call(self.pi.read, self.BUTTON) == 0
        except Exception:
            return False  # A doubtful button read never stops a transfer.

    def wait(self):
        self.color((1, 1, 1))
        print("Release button, then press and release to start {}; Ctrl-C cancels.".format(self.role),
              file=sys.stderr, flush=True)
        for level, message in ((1, "Button armed: released"),
                               (0, "Button press stable; waiting for release"),
                               (1, "Button release stable; starting {}".format(self.role))):
            self._stable(level, blink_rgb=(1, 1, 1) if level == 0 else None)
            console(message)

    def result(self, saved):
        try:
            if saved and self.auto_finish:
                self.color((0, 0, 0))  # the unattended wrapper shows the final green
                return
            self.color((0, 1, 0) if saved else (1, 0, 0))
            if saved and self.interactive_led:
                print("Blinking GREEN: transfer complete! Press and release button to finish.",
                      file=sys.stderr, flush=True)
                for level in (1, 0, 1):
                    self._stable(level, blink_rgb=(0, 1, 0))
                self.color((0, 0, 0))
            else:
                time.sleep(2)
        except Exception as error:
            print("LED indication unavailable: {}".format(error), file=sys.stderr)

    def close(self):
        if self.pi is None:
            return
        try:
            if self.io is not None and self.pi.connected:
                if self.io.broken:
                    print("GPIO connection failed; LED off cannot be verified.",
                          file=sys.stderr)
                else:
                    with self.io.budget(0.2):
                        for pin in self.outputs:
                            self.io.call(self.pi.write, pin, 0)
        except Exception as error:
            print("LED off not verified: {}".format(error), file=sys.stderr)
        finally:
            if self.io is not None:
                self.io.disconnect()
            else:
                self.pi.stop()
            self.pi = None

    def __exit__(self, kind, value, traceback):
        self.close()


def radio_main(argv):
    parser = argparse.ArgumentParser(description="CSTP-24 single-file or directory radio transfer (PT/1 legacy via --legacy-pt1)")
    parser.add_argument("role", choices=("tx", "rx"))
    parser.add_argument("file", type=Path, help="SD input .txt (TX) or new output .txt (RX)")
    parser.add_argument("--rate", choices=("250k", "2m"), required=True,
                        help="both peers must match; no inferred MRM/NM/SRI mode")
    parser.add_argument("--hardware-checked", action="store_true", required=True,
                        help="attest reviewed module, power, wiring and antenna checks")
    parser.add_argument("--button-led", action="store_true",
                        help="TX/RX: MTP PCB RGB BCM24/12/16 and button BCM20/GND")
    parser.add_argument("--batch", action="store_true",
                        help="enable directory/large-file mode, air compression and interactive LEDs")
    parser.add_argument("--auto-finish", action="store_true",
                        help="unattended: no extra button press and no green on success; caller signals the end")
    parser.add_argument("--pa", choices=("min", "low", "high", "max"), default="min",
                        help="nRF24 PA level; default min keeps the reviewed profile")
    parser.add_argument("--legacy-pt1", action="store_true",
                        help="use the superseded PT/1 protocol instead of CSTP-24; both peers must match")
    parser.add_argument("--debug", action="store_true",
                        help="TX: log every request/link ACK/reply; never file contents")
    args = parser.parse_args(argv)
    if args.role == "rx" and args.button_led and not args.batch:
        parser.error("--button-led is supported only with tx (or pass --batch)")
    try:
        if args.batch:
            _enable_field_optimizations()
            args.button_led = True
        if args.role == "tx":
            # PT/1's wire format caps at 1 MiB; CSTP-24 chunks any size but the
            # sender stages in memory, so it gets a larger host-side cap.
            limit = MAX_BYTES if args.legacy_pt1 else CSTP24_MAX_BYTES
            content, names = load_tx_payload(args.file, batch=args.batch,
                                             compress=args.batch and args.legacy_pt1,
                                             limit=limit)
            output = None
            console("TXT loaded: {} ({} bytes)".format(args.file, len(content)))
        else:
            content = None
            output = CompletedFile(args.file, batch=args.batch)
            console("RX destination checked: {}".format(args.file))
        from radio_adapter import open_radio

        use_ui = args.button_led and (args.role == "tx" or args.batch)
        with exclusive_radio(), (ButtonLed(args.role, interactive_led=args.batch, auto_finish=args.auto_finish) if use_ui else nullcontext()) as ui:
            if ui is not None:
                ui.wait()
            try:
                watchdog = None if args.legacy_pt1 else int(cstp24.TOTAL_TIMEOUT + 15)
                with hardware_deadline(watchdog):
                    transfer_fn = perform_transfer if args.legacy_pt1 else perform_transfer_cstp24
                    report = transfer_fn(args, content, output, open_radio, ui)
            except cstp24.SessionStopped:
                raise  # A deliberate stop is not an error; no red flash here.
            except BaseException:
                if ui is not None:
                    ui.result(False)
                raise
            if ui is not None:
                ui.result(True)
        report.update({"channel": 74, "rate": args.rate, "pa": args.pa.upper()})
        console("{} complete: {}".format(args.role.upper(),
                "remote SAVED confirmed" if args.role == "tx" else "local file saved"))
        print(json.dumps(report))
        return 0
    except KeyboardInterrupt:
        print("Interrupted; transfer not confirmed. Inspect any completed RX file.",
              file=sys.stderr)
        return 130
    except cstp24.SessionStopped as stop:
        print("Stopped: {}. Verified prefix (if any) stays staged for export.".format(stop),
              file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        print("Failed: {}. No transfer success claimed.".format(error), file=sys.stderr)
        return 1


class PadRadio:
    """Zero-pad CSTP-24 frames to the adapter's fixed 32-byte payload.

    radio_adapter requires exactly 32 bytes; the protocol's shorter control
    frames are parsed by kind, so padding is transparent. Enabling nRF24
    Dynamic Payload Length is a hardware-tuning follow-up (spec section 6).
    """

    def __init__(self, radio):
        self.radio = radio

    def send(self, frame):
        if len(frame) > 32:
            raise ValueError("CSTP-24 frame exceeds 32 bytes")
        return self.radio.send(frame.ljust(32, b"\0"))

    def send_burst(self, frames):
        frames = list(frames)
        for frame in frames:
            if len(frame) > 32:
                raise ValueError("CSTP-24 frame exceeds 32 bytes")
        padded = [frame.ljust(32, b"\0") for frame in frames]
        burst = getattr(self.radio, "send_burst", None)
        if burst is not None:
            return burst(padded)
        return [self.radio.send(frame) for frame in padded]

    def receive(self, timeout):
        return self.radio.receive(timeout)


class CstpTxRadio:
    """Observe CSTP-24 TX without assuming the PT/1 wire format.

    LoggedTxRadio parses every frame as PT/1 and would reject the 25-byte
    CSTP-24 SESSION_INIT; this wrapper only reports activity and debug info.
    """

    def __init__(self, radio, debug=False, ui=None):
        self.radio, self.debug, self.ui = radio, debug, ui

    def send(self, frame):
        ack = self.radio.send(frame)
        if self.ui is not None and ack:
            self.ui.pulse_activity()
        if self.debug:
            console("TX CSTP-24 frame {} bytes link-ACK={}".format(
                len(frame), bool(ack)))
        return ack

    def send_burst(self, frames):
        frames = list(frames)
        burst = getattr(self.radio, "send_burst", None)
        acks = (burst(frames) if burst is not None
                else [self.radio.send(frame) for frame in frames])
        acks = list(acks) if acks is not None else []
        if self.ui is not None:
            for ack in acks:
                if ack:
                    self.ui.pulse_activity()
        if self.debug:
            console("TX CSTP-24 burst {} frames link-ACKs={}".format(
                len(frames), sum(1 for ack in acks if ack)))
        return acks

    def receive(self, timeout):
        frame = self.radio.receive(timeout)
        if frame is not None and self.ui is not None:
            self.ui.pulse_activity()
        return frame


class CstpReceiverFiles:
    """Durable .part/.state checkpoint callbacks staged next to the RX target.

    The .part file keeps every verified chunk at chunk_index * 4096; the
    20-byte .state record (own CRC-32, atomic replace) lets a later session
    resume after power loss. Both survive a failed run on purpose; they are
    removed only after the whole file verifies and publishes atomically.
    """

    def __init__(self, output):
        self.output = output
        base = (output.path / "incoming") if output.is_dir_target else output.path
        self.part = base.with_name(base.name + ".cstp-part")
        self.state = base.with_name(base.name + ".cstp-state")
        self.saved_bytes = 0
        self._file_size = 0
        self._file_crc = 0

    def _reset(self):
        self.part.unlink(missing_ok=True)
        self.state.unlink(missing_ok=True)

    def lookup(self, file_size, file_crc, total_chunks):
        self._file_size = file_size
        self._file_crc = file_crc
        try:
            record = cstp24.parse_state(self.state.read_bytes())
        except OSError:
            record = None
        next_chunk = 0
        if record is not None:
            state_size, state_crc, candidate = record
            if (state_size, state_crc) == (file_size, file_crc) \
                    and 0 <= candidate <= total_chunks:
                expected = (file_size if candidate == total_chunks
                            else candidate * cstp24.CHUNK_BYTES)
                try:
                    actual = self.part.stat().st_size
                except OSError:
                    actual = -1
                if actual > expected:
                    # Crash between the .part write and the checkpoint
                    # replace: drop the uncheckpointed tail, keep the prefix.
                    with self.part.open("r+b") as target:
                        target.truncate(expected)
                        target.flush()
                        os.fsync(target.fileno())
                    console("Dropped uncheckpointed .part tail ({} -> {} bytes)".format(
                        actual, expected))
                    actual = expected
                if actual == expected:
                    next_chunk = candidate
        if next_chunk == 0:
            self._reset()
        else:
            console("Resuming CSTP-24 session at chunk {} of {}".format(
                next_chunk, total_chunks))
        return next_chunk

    def commit(self, index, raw):
        with self.part.open("r+b" if self.part.exists() else "w+b") as target:
            target.seek(index * cstp24.CHUNK_BYTES)
            target.write(raw)
            target.flush()
            os.fsync(target.fileno())
        record = cstp24.state_record(self._file_size, self._file_crc, index + 1)
        descriptor, tmp = tempfile.mkstemp(prefix=self.state.name + ".",
                                           dir=self.state.parent)
        with os.fdopen(descriptor, "wb") as stage:
            stage.write(record)
            stage.flush()
            os.fsync(stage.fileno())
        os.replace(tmp, self.state)
        directory = os.open(self.state.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def finalize(self, file_crc):
        content = self.part.read_bytes() if self._file_size else b""
        if len(content) != self._file_size or cstp24.crc32(content) != file_crc:
            return False
        self.output.save(content, air_compressed=False)
        self.saved_bytes = len(content)
        self._reset()
        return True


@contextmanager
def cstp_block_trace(enabled):
    """Keep block-zero diagnostics off the radio I/O path until close."""
    if not enabled:
        yield None
        return
    events = deque(maxlen=256)

    def record(event, session, index, detail=None):
        events.append((time.monotonic(), event, session, index, detail))

    try:
        yield record
    finally:
        for timestamp, event, session, index, detail in events:
            console("CSTP-24 block trace t={:.3f} {} session={} block={} detail={}".format(
                timestamp, event, session, index, detail))


def perform_transfer_cstp24(args, content, output, open_radio, ui):
    if ui is not None:
        ui.color((0, 0, 1))
    console("Opening {} radio: channel74 rate={} PA={} (CSTP-24)".format(
        args.role.upper(), args.rate, args.pa.upper()))
    session = int.from_bytes(os.urandom(2), "little") or 1
    with cstp_block_trace(args.debug) as trace, \
            open_radio(args.role, args.rate, args.hardware_checked, args.pa) as radio:
        padded = PadRadio(radio)
        if args.role == "tx":
            total = (len(content) + cstp24.CHUNK_BYTES - 1) // cstp24.CHUNK_BYTES
            console("TX radio ready; {} bytes as {} chunk(s) of 4 KB".format(
                len(content), total))
            observed = CstpTxRadio(padded, args.debug, ui=ui)
            stats = cstp24.send_session(
                lambda i: content[i * cstp24.CHUNK_BYTES:(i + 1) * cstp24.CHUNK_BYTES],
                total, len(content), cstp24.crc32(content), session,
                observed, time.monotonic, trace=trace)
            report = {"mode": "tx", "protocol": "CSTP-24", "bytes": len(content),
                      "chunks": stats["chunks"], "resumed_from": stats["resumed_from"],
                      "data_frames": stats["data_frames"], "nacks": stats["nacks"],
                      "chunk_retries": stats["chunk_retries"],
                      "remote_file_ok": True,
                      "crc32": "{:08x}".format(cstp24.crc32(content))}
        else:
            files = CstpReceiverFiles(output)
            console("RX radio ready; waiting for SESSION_INIT ({}s)".format(
                int(cstp24.START_TIMEOUT)))
            observed_rx = LoggedRxRadio(padded, args.debug, ui=ui) if args.batch else padded
            with output:
                stats = cstp24.receive_session(
                    observed_rx, time.monotonic, files.lookup, files.commit,
                    files.finalize,
                    should_stop=ui.stop_requested if ui is not None else None, trace=trace)
            report = {"mode": "rx", "protocol": "CSTP-24",
                      "bytes": files.saved_bytes, "chunks": stats["chunks"],
                      "resumed_from": stats["resumed_from"], "nacks": stats["nacks"],
                      "local_file_saved": True, "output": str(output.path)}
    return report


def perform_transfer(args, content, output, open_radio, ui):
    if ui is not None:
        ui.color((0, 0, 1))
    console("Opening {} radio: channel74 rate={} PA={}".format(args.role.upper(), args.rate, args.pa.upper()))
    if args.role == "tx":
        session = int.from_bytes(os.urandom(8), "big") or 1
        with open_radio(args.role, args.rate, args.hardware_checked, args.pa) as radio:
            console("TX radio ready; beginning START/data/FINISH ({} data blocks)".format(
                (len(content) + 15) // 16))
            observed = LoggedTxRadio(radio, len(content), args.debug, ui=ui)
            frames = send_v1(content, session, args.rate, observed, time.monotonic)
        report = {"mode": "tx", "protocol": "PT/1", "bytes": len(content),
                  "frames": frames, "remote_saved_receipt": True,
                  "crc32": "{:08x}".format(crc32(content))}
    else:
        with output:
            with open_radio(args.role, args.rate, args.hardware_checked, args.pa) as radio:
                console("RX radio ready; waiting for START (30s); RX also transmits replies")
                observed_rx = LoggedRxRadio(radio, args.debug, ui=ui) if args.batch else radio
                def save_and_log(data):
                    output.save(data)
                    console("RX TXT saved atomically: {} bytes; sending SAVED reply".format(len(data)))
                count = receive_v1(args.rate, observed_rx, save_and_log, time.monotonic)
        report = {"mode": "rx", "protocol": "PT/1", "bytes": count,
                  "local_file_saved": True, "output": str(output.path)}
    return report


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("tx", "rx"):
        return radio_main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="explicit local .txt input")
    parser.add_argument("--dry-run", action="store_true", required=True,
                        help="legacy host framing only; use tx/rx for PT/1")
    args = parser.parse_args(argv)
    if args.file.suffix.lower() != ".txt":
        parser.error("input must be a .txt file")
    try:
        data = read_txt(args.file)
        frames = encode(data)
        if decode(frames) != data:
            raise ValueError("local reconstruction mismatch")
    except (OSError, ValueError) as error:
        parser.exit(1, f"Failed: {error}\n")
    print(json.dumps({"mode": "host-dry-run", "bytes": len(data),
                      "data_frames": len(frames) - 1,
                      "radio_transmitted": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())