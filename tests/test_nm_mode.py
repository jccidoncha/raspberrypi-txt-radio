import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import nm_mode
import usb_autorun as ua


class FlagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_flag_detection(self):
        self.assertFalse(nm_mode.flag_present(self.root))
        (self.root / "nm.flag").write_text("")
        self.assertTrue(nm_mode.flag_present(self.root))

    def test_flag_case_insensitive(self):
        (self.root / "NM.FLAG").write_text("")
        self.assertTrue(nm_mode.flag_present(self.root))

    def test_flag_directory_is_not_a_flag(self):
        (self.root / "nm.flag").mkdir()
        self.assertFalse(nm_mode.flag_present(self.root))

    def test_missing_root_is_not_a_flag(self):
        self.assertFalse(nm_mode.flag_present(self.root / "gone"))


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        for name in ("main.py", "nmp.py", "radio.py"):
            (self.home / name).write_text("# upstream stub")

    def test_missing_clone(self):
        with self.assertRaises(nm_mode.NMError):
            nm_mode.build_command(source=self.home / "absent")

    def test_tx_command_uses_pcb_pins_and_go(self):
        command = nm_mode.build_command(input_path="/staged/tx.txt", source=self.home, pa="high")
        self.assertEqual(command[1], str(self.home / "main.py"))
        self.assertIn("--go", command)
        for flag, value in (("--ce", "25"), ("--csn", "0"), ("--pa", "high"),
                            ("--input", "/staged/tx.txt"),
                            ("--output", "/dev/null")):  # TX discards its STOP write
            self.assertEqual(command[command.index(flag) + 1], value)

    def test_rx_command(self):
        command = nm_mode.build_command(output_path="/sd/rx_0001.txt", source=self.home)
        self.assertEqual(command[command.index("--output") + 1], "/sd/rx_0001.txt")
        self.assertNotIn("--input", command)

    def test_explicit_output_is_kept_on_tx(self):
        command = nm_mode.build_command(input_path="/staged/tx.txt",
                                        output_path="/sd/out.bin", source=self.home)
        self.assertEqual(command[command.index("--output") + 1], "/sd/out.bin")

    def test_pa_default_and_validation(self):
        self.assertIn("low", nm_mode.build_command(source=self.home))
        with self.assertRaises(nm_mode.NMError):
            nm_mode.build_command(source=self.home, pa="loud")

    def test_max_file_matches_upstream(self):
        self.assertEqual(nm_mode.MAX_FILE, 854)  # nmp.py: 32*27 - 10

    def test_max_file_in_sync_with_nmp(self):
        import nmp  # stdlib-only (network_mode is on sys.path via test_nm_upstream)
        self.assertEqual(nm_mode.MAX_FILE, nmp.MAX_FILE)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.mount = self.root / "mnt"
        self.mount.mkdir()
        self.state = self.root / "state"
        self.patches = [mock.patch.object(ua, "MOUNT", self.mount),
                        mock.patch.object(ua, "STATE", self.state),
                        mock.patch.object(ua, "config", return_value=("2m", ["--batch"]))]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def device(self):
        return {"path": "/dev/sda1", "fstype": "vfat", "mountpoint": None, "label": "NM"}

    def test_cycle_dispatches_to_nm_when_flag(self):
        (self.mount / "nm.flag").write_text("")
        (self.mount / "data.txt").write_bytes(b"x" * 100)
        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             mock.patch.object(ua, "stage_tx", return_value=self.root / "tx.txt"), \
             mock.patch("nm_mode.build_command", return_value=["true"]), \
             mock.patch("nm_mode.run", return_value=0) as run:
            self.assertTrue(ua.cycle(self.device()))
        run.assert_called_once_with(["true"])

    def test_nm_rx_empty_complete_file_is_delivered(self):
        (self.mount / "nm.flag").write_text("")

        def fake_run(command):
            rx = self.state / "rx" / "rx_0001.txt"
            rx.parent.mkdir(parents=True, exist_ok=True)
            rx.write_bytes(b"")  # complete empty file: valid in NMP-1
            return 0

        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             mock.patch.object(ua, "remount_rw"), \
             mock.patch.object(ua, "find_usb", return_value=self.device()), \
             mock.patch("nm_mode.build_command", return_value=["true"]), \
             mock.patch("nm_mode.run", side_effect=fake_run):
            self.assertTrue(ua.cycle(self.device()))
        self.assertEqual((self.mount / "received" / "rx_0001.txt").read_bytes(), b"")

    def test_nm_tx_rejects_oversized_file(self):
        (self.mount / "nm.flag").write_text("")
        (self.mount / "big.txt").write_bytes(b"x" * (nm_mode.MAX_FILE + 1))
        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             self.assertRaises(ua.FlowError):
            ua.cycle(self.device())

    def test_cycle_without_flag_stays_quick_mode(self):
        (self.mount / "data.txt").write_bytes(b"x")
        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             mock.patch.object(ua, "stage_tx", return_value=self.root / "tx.txt"), \
             mock.patch.object(ua, "run_radio", return_value=0), \
             mock.patch("nm_mode.run") as nm_run:
            self.assertTrue(ua.cycle(self.device()))
        nm_run.assert_not_called()

    def test_nm_rx_without_complete_file_reports_error(self):
        (self.mount / "nm.flag").write_text("")
        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             mock.patch("nm_mode.build_command", return_value=["true"]), \
             mock.patch("nm_mode.run", return_value=0), \
             self.assertRaisesRegex(ua.FlowError, "STOP before the file completed"):
            ua.cycle(self.device())
        self.assertEqual(list((self.state / "rx").glob("rx_*.txt")), [])

    def test_nm_rx_complete_file_is_delivered(self):
        (self.mount / "nm.flag").write_text("")
        received = b"n" * 500

        def fake_run(command):
            rx = self.state / "rx" / "rx_0001.txt"
            rx.parent.mkdir(parents=True, exist_ok=True)
            rx.write_bytes(received)
            return 0

        with mock.patch.object(ua, "mount_usb"), \
             mock.patch.object(ua, "unmount_usb"), \
             mock.patch.object(ua, "remount_rw"), \
             mock.patch.object(ua, "find_usb", return_value=self.device()), \
             mock.patch("nm_mode.build_command", return_value=["true"]), \
             mock.patch("nm_mode.run", side_effect=fake_run):
            self.assertTrue(ua.cycle(self.device()))
        delivered = self.mount / "received" / "rx_0001.txt"
        self.assertEqual(delivered.read_bytes(), received)
        self.assertTrue((self.state / "rx" / "rx_0001.delivered").exists())


if __name__ == "__main__":
    unittest.main()
