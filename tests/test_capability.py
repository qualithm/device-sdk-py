import unittest

from device_fakes import wire

from qualithm_device import CapabilityError
from qualithm_device._capability import build_manifest


class BuildManifestTest(unittest.TestCase):
    def test_builds_the_manifest_for_every_capability_type(self):
        fixture = wire("capabilities")
        self.assertEqual(build_manifest(fixture["declarations"]), fixture["manifest"])

    def test_omits_unset_optional_config(self):
        fixture = wire("capabilities")["optionalOmitted"]
        self.assertEqual(build_manifest(fixture["declarations"]), fixture["manifest"])

    def test_accepts_a_tuple(self):
        manifest = build_manifest(({"key": "reboot", "type": "trigger"},))
        self.assertEqual(
            manifest["capabilities"], [{"key": "reboot", "type": "trigger", "config": {}}]
        )

    def test_rejects_invalid_declarations(self):
        for declarations in wire("capabilities")["invalid"]:
            with self.assertRaises(CapabilityError):
                build_manifest(declarations)

    def test_rejects_a_metric_name_the_platform_would_leave_out(self):
        # The platform keeps the rest of such a manifest, so the device would never learn of it.
        for metric in ("temp C", "a/b", "temp\u00b0", "m" * 65):
            with self.assertRaises(CapabilityError) as caught:
                build_manifest([{"key": "t", "type": "sensor", "metric": metric}])
            message = str(caught.exception)
            self.assertIn("sensor capability t has an invalid metric name", message)
            self.assertIn("use 1 to 64 letters", message)
        for metric in ("temp", "Temp_1.max-5m", "m" * 64, "_"):
            build_manifest([{"key": "t", "type": "sensor", "metric": metric}])

    def test_rejects_a_list_that_is_not_a_list(self):
        with self.assertRaises(CapabilityError):
            build_manifest("power")  # pyright: ignore[reportArgumentType] -- an untyped caller

    def test_rejects_a_missing_list_and_non_finite_bounds(self):
        for declarations in (
            None,
            [{"key": "r", "type": "range", "min": float("nan"), "max": 1}],
            [{"key": "r", "type": "range", "min": 0, "max": float("inf")}],
            [{"key": "r", "type": "range", "min": 0, "max": 1, "step": float("inf")}],
        ):
            with self.assertRaises(CapabilityError):
                build_manifest(declarations)
