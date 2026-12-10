"""Opt-in nrf24 2.0.0 / pigpio 1.78 adapter. Importing opens no devices.

Only the intended radio pins are used. LED and button access is absent.
Private register access is isolated here because two release helpers are faulty;
see reference.md. No source from either unlicensed reference is incorporated.
"""
import importlib
from contextlib import contextmanager
from importlib import metadata
import socket
import time

from transfer import RATE_CODES

CE = 25
IRQ = 18  # nRF24 IRQ on BCM18/physical12 (MTP PCB); active low, RX_DR wake.
FALLING_EDGE = 2  # pigpio FALLING_EDGE.
RX_POLL = 0.001  # Receive poll cadence: pigpio 1.78 wait_for_edge only
# wakes on 50 ms ticks, which breaks 25-500 ms protocol budgets; a 1 ms
# data_ready poll reacts about 50x faster and does not depend on the IRQ line.
CHANNEL = 74
REQUEST_ADDRESS = b"PTX01"
REPLY_ADDRESS = b"PRX01"
SEND_TIMEOUT = 0.1
CLEANUP_TIMEOUT = 0.2
IO_TIMEOUT = 1.0


class _DeadlineExpired(TimeoutError):
    """An operation budget expired between completed daemon commands."""


class _DeadlineSocket:
    """Apply the remaining budget to *each* send/recv in pigpio's SPI calls."""

    def __init__(self, raw, io):
        self.raw, self.io = raw, io

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def _call(self, name, *args):
        try:
            self.raw.settimeout(self.io.remaining())
            result = getattr(self.raw, name)(*args)
            if name in ("send", "sendall"):
                self.io.reply_pending = True   # a reply is now owed
            elif name == "recv":
                self.io.reply_pending = False  # reply consumed
            self.io.check()
            return result
        except _DeadlineExpired:
            # Budget expiry before a command is sent or after its reply was
            # consumed leaves the stream provably intact: the radio stays
            # usable. Expiry while a reply is still owed orphans it (the next
            # command would misread it), so that still poisons the stream.
            if self.io.reply_pending:
                self.io.broken = True
            raise
        except OSError:
            # A partial command/reply cannot safely be followed by another command.
            self.io.broken = True
            raise

    def send(self, *args):
        return self._call("send", *args)

    def sendall(self, *args):
        return self._call("sendall", *args)

    def recv(self, *args):
        result = self._call("recv", *args)
        if not result:
            self.io.broken = True
            raise OSError("pigpio command connection closed")
        return result


class _PiIO:
    """Hold CE low until configuration passes; track partial-init SPI handles."""

    def __init__(self, pi):
        self.pi = pi
        self.enabled = False
        self.handles = []
        self.deadline = None
        self.broken = False
        self.reply_pending = False
        pi.sl.s = _DeadlineSocket(pi.sl.s, self)

    def check(self):
        if self.broken:
            raise OSError("pigpio command stream failed; reopen radio")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise _DeadlineExpired("radio I/O deadline expired")

    def remaining(self):
        self.check()
        if self.deadline is None:
            return IO_TIMEOUT
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExpired("radio I/O deadline expired")
        return min(IO_TIMEOUT, remaining)

    @contextmanager
    def budget(self, timeout):
        previous = self.deadline
        self.deadline = time.monotonic() + max(0, timeout)
        try:
            yield
            self.check()
        finally:
            self.deadline = previous

    def call(self, action, *args):
        self.pi.sl.s.settimeout(self.remaining())
        result = action(*args)
        self.check()
        return result

    def sleep(self, seconds):
        time.sleep(min(seconds, self.remaining()))
        self.check()

    def disconnect(self):
        # pigpio.stop() normally sends on its separate notification socket without
        # a timeout. Bounded wait_for_edge is that socket's only user; shut it
        # down locally instead.
        notify = getattr(self.pi, "_notify", None)
        try:
            if notify is not None:
                notify.go = False
                self.pi._notify = None
                try:
                    notify.sl.s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                finally:
                    notify.sl.s.close()
        finally:
            self.pi.stop()  # Only local command-socket close remains in 1.78.

    def set_mode(self, pin, mode):
        if pin == CE:
            if mode == 1:  # OUTPUT: clear a retained high latch before changing mode.
                self.write(CE, 0)
        elif pin != IRQ or mode != 0:  # IRQ is input-only.
            raise ValueError("unapproved GPIO")
        return self.call(self.pi.set_mode, pin, mode)

    def write(self, pin, value):
        if pin != CE:
            raise ValueError("unapproved GPIO")
        result = self.call(self.pi.write, pin, value if self.enabled else 0)
        if result is not None and result < 0:
            raise OSError("CE write failed")
        return result

    def spi_open(self, channel, speed):
        if channel != 0 or speed != 1000000:
            raise ValueError("unapproved SPI profile")
        self.pi.sl.s.settimeout(self.remaining())
        handle = self.pi.spi_open(channel, speed)
        if handle < 0:
            raise OSError("SPI0 CE0 open failed")
        self.handles.append(handle)
        self.check()
        return handle

    def spi_xfer(self, handle, data):
        count, received = self.call(self.pi.spi_xfer, handle, data)
        if count != len(data) or len(received) != len(data):
            raise OSError("short SPI transaction")
        return count, received


class NrfRadio:
    def __init__(self, pi, module, role, rate, falling_edge=FALLING_EDGE, pa="min"):
        self.pi = pi
        self.io = _PiIO(pi)
        self.driver = None
        self.closed = False
        self.falling_edge = falling_edge
        try:
            # pigpio.write sets the latch before OUTPUT; set_mode alone does not.
            self.io.write(CE, 0)
            # Radio IRQ input: receive() wakes on its falling edge (RX_DR).
            self.io.set_mode(IRQ, 0)
            selected_rate = (module.RF24_DATA_RATE.RATE_250KBPS if rate == "250k"
                             else module.RF24_DATA_RATE.RATE_2MBPS)
            self.driver = module.NRF24(
                self.io, ce=CE, spi_channel=0, spi_speed=1000000,
                channel=CHANNEL, data_rate=selected_rate,
                pa_level=getattr(module.RF24_PA, pa.upper()),
                payload_size=32, address_bytes=5, crc_bytes=2, pad=0)
            nrf = self.driver
            nrf.power_down()
            # Clear any stale carrier/PLL settings. CE is still physically low.
            rf_setup = rf_setup_value(rate, pa)
            for register, value in ((0x00, 0x0c), (0x06, rf_setup),
                                    (0x01, 3), (0x02, 0), (0x1c, 0), (0x1d, 0)):
                self._write_register(register, value)
            nrf.set_retransmission(5, 15)  # 1500 us, up to 15 hardware retransmissions.
            writing, reading = REQUEST_ADDRESS, REPLY_ADDRESS
            if role == "rx":
                writing, reading = reading, writing
            nrf.open_writing_pipe(writing)
            nrf.open_reading_pipe(1, reading)
            expected = {0x00: 0x0c, 0x01: 3, 0x02: 3, 0x03: 3,
                        0x04: 0x5f, 0x05: CHANNEL, 0x06: rf_setup,
                        0x11: 32, 0x12: 32, 0x1c: 0, 0x1d: 0}
            for reg, value in expected.items():
                mask = 0xfe if reg == 0x06 else 0xff  # RF_SETUP bit 0 is obsolete.
                if (self._read_register(reg) & mask) != (value & mask):
                    raise OSError("radio profile readback mismatch; check wiring/module")
            if (nrf.get_writing_address() != writing
                    or nrf.get_reading_address(1) != reading):
                raise OSError("radio address readback mismatch")
            nrf.flush_rx()
            nrf.flush_tx()
            # Clear stale RX_DR/TX_DS/MAX_RT so the IRQ line starts deasserted.
            self._write_register(0x07, 0x70)
            nrf.power_up_rx()
            time.sleep(0.005)  # Power-up settling before enabling CE.
            self.io.enabled = True
            self.io.write(CE, 1)
        except BaseException:
            try:
                self.close()
            except Exception:
                pass  # Preserve the initialization error after all cleanup attempts.
            raise

    def _write_register(self, register, value):
        self.io.spi_xfer(self.driver.get_spi_handle(), [0x20 | register, value])

    def _read_register(self, register):
        return self.io.spi_xfer(self.driver.get_spi_handle(), [register, 0])[1][1]

    def send(self, frame):
        if len(frame) != 32:
            raise ValueError("radio requires a fixed 32-byte PT/1 packet")
        nrf = self.driver
        try:
            with self.io.budget(SEND_TIMEOUT):
                # Peer settling, preparation, driver send and polling share a budget.
                self.io.sleep(0.005)
                nrf.flush_tx()
                nrf.send(frame)
                self.io.check()
                while True:
                    status = nrf.get_status()
                    self.io.check()
                    if status & 0x10:  # MAX_RT takes precedence over TX_DS.
                        return False
                    if status & 0x20:
                        return True
                    self.io.sleep(0.001)
        except _DeadlineExpired:
            return False
        finally:
            self._restore_rx()

    def send_burst(self, frames):
        """Back-to-back burst: one RX restore at the end, no per-frame settling.

        Returns one link-ACK boolean per frame (False also when the burst budget
        expired). Control frames keep using send(); this is for data bursts and
        repair resends where the peer is already listening.
        """
        frames = [bytes(f) for f in frames]
        for f in frames:
            if len(f) != 32:
                raise ValueError("radio requires a fixed 32-byte PT/1 packet")
        nrf = self.driver
        results = []
        try:
            with self.io.budget(SEND_TIMEOUT * max(1, len(frames))):
                nrf.flush_tx()
                for f in frames:
                    nrf.send(f)
                    self.io.check()
                    while True:
                        status = nrf.get_status()
                        self.io.check()
                        if status & 0x10:  # MAX_RT takes precedence over TX_DS.
                            results.append(False)
                            nrf.flush_tx()  # Drop the failed payload for the next send.
                            break
                        if status & 0x20:
                            results.append(True)
                            break
                        self.io.sleep(0.001)
        except _DeadlineExpired:
            results.append(False)
        finally:
            self._restore_rx()
        return results

    def _restore_rx(self):
        try:
            with self.io.budget(CLEANUP_TIMEOUT):
                self.driver.unset_ce()
                self.driver.flush_tx()
                # Clear TX_DS/MAX_RT from the send: the line must return high or
                # the next receive would wait for an edge that never comes.
                self._write_register(0x07, 0x70)
                self.driver.power_up_rx()
        except BaseException as error:
            # No second cleanup budget or commands on a possibly partial stream.
            self.closed = True
            self.io.enabled = False
            self.io.broken = True
            self.io.disconnect()
            if isinstance(error, Exception):
                raise OSError("radio recovery failed; inspect hardware state") from error
            raise

    def receive(self, timeout):
        if timeout <= 0:
            return None
        recovering = False
        try:
            with self.io.budget(timeout):
                while True:
                    ready = self.driver.data_ready()
                    self.io.check()
                    if ready:
                        recovering = True
                        payload = bytes(self.driver.get_payload())
                        # Clear RX_DR: re-arms the IRQ line for the next edge.
                        self._write_register(0x07, 0x40)
                        self.io.check()
                        recovering = False
                        return payload
                    # Short data_ready poll: pigpio 1.78 wait_for_edge only wakes
                    # on 50 ms ticks, so an edge wait here overshoots every reply
                    # budget (T_GAP 50 ms, T_ACK_WAIT 500 ms). Polling also works
                    # with the IRQ line unwired or dead.
                    self.io.sleep(min(self.io.remaining(), RX_POLL))
        except _DeadlineExpired:
            return None
        except OSError:
            recovering = False
            self.close()
            raise
        finally:
            if recovering:
                self._restore_rx()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.io.enabled = False
        errors = []
        actions = [lambda: self.io.write(CE, 0)]
        if self.driver is not None:
            actions.append(self.driver.power_down)
        actions.extend(lambda handle=handle: self.io.call(self.pi.spi_close, handle)
                       for handle in self.io.handles)
        try:
            with self.io.budget(CLEANUP_TIMEOUT):
                for action in actions:
                    try:
                        self.io.check()
                        action()
                    except Exception as error:
                        errors.append(error)
        except Exception as error:
            errors.append(error)
        finally:
            self.io.broken = True
            self.io.disconnect()
        if errors:
            raise OSError("radio cleanup failed; inspect hardware state") from errors[0]

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self.close()
        except Exception:
            if kind is None:
                raise


PA_LEVELS = ("min", "low", "high", "max")
_PA_BITS = {"min": 0, "low": 1, "high": 2, "max": 3}


def rf_setup_value(rate, pa):
    """RF_SETUP register: data-rate bits plus the RF_PWR field (bits 2:1)."""
    if rate == "250k":
        base = 0x21
    elif rate == "2m":
        base = 0x09
    else:
        raise ValueError("rate must be 250k or 2m")
    if pa not in _PA_BITS:
        raise ValueError("pa must be one of {}".format("/".join(PA_LEVELS)))
    return base | (_PA_BITS[pa] << 1)


def open_radio(role, rate, hardware_checked=False, pa="min"):
    """Explicit opt-in and profile/version validation precede driver imports."""
    if pa not in PA_LEVELS:
        raise ValueError("pa must be one of {}".format("/".join(PA_LEVELS)))
    if hardware_checked is not True:
        raise ValueError("--hardware-checked is required before device access")
    if role not in ("tx", "rx") or rate not in RATE_CODES:
        raise ValueError("explicit tx/rx and rate 250k/2m required")
    for name, required in (("nrf24", "2.0.0"), ("pigpio", "1.78")):
        if metadata.version(name) != required:
            raise RuntimeError("requires {}=={}".format(name, required))
    pigpio = importlib.import_module("pigpio")
    nrf24 = importlib.import_module("nrf24")
    # Explicit numeric loopback/port bypass PIGPIO_ADDR and PIGPIO_PORT defaults.
    pi = pigpio.pi("127.0.0.1", 8888, show_errors=False)
    if not pi.connected:
        pi.stop()
        raise OSError("local pigpiod unavailable at 127.0.0.1:8888")
    return NrfRadio(pi, nrf24, role, rate,
                    falling_edge=getattr(pigpio, "FALLING_EDGE", FALLING_EDGE), pa=pa)