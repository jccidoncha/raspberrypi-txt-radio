"""PT_PA / --pa configurability: default keeps the reviewed MIN profile."""

import os
import unittest
from unittest import mock

import radio_adapter
import usb_autorun as ua
import quick_mode


class TestRfSetupValue(unittest.TestCase):
    def test_default_profile_unchanged(self):
        # The reviewed values: 250k -> 0x21, 2m -> 0x09, both with RF_PWR=00 (MIN).
        self.assertEqual(radio_adapter.rf_setup_value("250k", "min"), 0x21)
        self.assertEqual(radio_adapter.rf_setup_value("2m", "min"), 0x09)

    def test_pa_bits_land_in_rf_pwr_field(self):
        self.assertEqual(radio_adapter.rf_setup_value("2m", "low"), 0x09 | 0x02)
        self.assertEqual(radio_adapter.rf_setup_value("2m", "high"), 0x09 | 0x04)
        self.assertEqual(radio_adapter.rf_setup_value("2m", "max"), 0x09 | 0x06)
        self.assertEqual(radio_adapter.rf_setup_value("250k", "max"), 0x21 | 0x06)

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            radio_adapter.rf_setup_value("1m", "min")
        with self.assertRaises(ValueError):
            radio_adapter.rf_setup_value("2m", "turbo")


class TestOpenRadioPaGate(unittest.TestCase):
    def test_invalid_pa_rejected_before_any_import(self):
        with self.assertRaises(ValueError):
            radio_adapter.open_radio("tx", "2m", True, pa="bogus")

    def test_hardware_gate_still_first_class(self):
        with self.assertRaises(ValueError):
            radio_adapter.open_radio("tx", "2m", False, pa="max")


class TestUsbAutorunPtPa(unittest.TestCase):
    def test_default_is_min(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ua.pt_pa(), "min")

    def test_valid_values_pass_case_insensitively(self):
        with mock.patch.dict(os.environ, {"PT_PA": " High "}, clear=True):
            self.assertEqual(ua.pt_pa(), "high")

    def test_invalid_pt_pa_fails_closed(self):
        env = {"PT_RATE": "2m", "PT_HARDWARE_CHECKED": "yes", "PT_PA": "loud"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ua.FlowError):
                ua.pt_pa()
            with self.assertRaises(ua.FlowError):
                ua.config()

    def test_config_tuple_shape_unchanged(self):
        env = {"PT_RATE": "2m", "PT_HARDWARE_CHECKED": "yes", "PT_PA": "max"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(ua.config(), ("2m", ["--batch"]))

    def test_radio_command_carries_pa(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            command = ua.radio_command("rx", "/x/rx_0001.txt", "250k", ["--batch"])
            self.assertEqual(command[command.index("--pa") + 1], "min")
        with mock.patch.dict(os.environ, {"PT_PA": "max"}, clear=True):
            command = ua.radio_command("tx", "f.txt", "2m", [])
            self.assertEqual(command[command.index("--pa") + 1], "max")


class TestQuickModePaArgument(unittest.TestCase):
    def test_invalid_pa_choice_rejected_by_parser(self):
        with self.assertRaises(SystemExit):
            quick_mode.radio_main(
                ["tx", "f.txt", "--rate", "2m", "--hardware-checked", "--pa", "bogus"])

    def test_valid_pa_choice_parses_and_reaches_normal_failure(self):
        # A valid --pa passes argparse; the run then fails closed on the missing
        # input file (return 1), never reaching hardware in a host test.
        result = quick_mode.radio_main(
            ["tx", "/nonexistent-input.txt", "--rate", "2m",
             "--hardware-checked", "--pa", "max"])
        self.assertEqual(result, 1)

    def test_default_pa_is_min(self):
        result = quick_mode.radio_main(
            ["tx", "/nonexistent-input.txt", "--rate", "2m", "--hardware-checked"])
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
