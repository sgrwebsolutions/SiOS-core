import unittest

from sios.hardware import HardwareProfile, adapt, classify_tier, detect_hardware


def _profile(**overrides) -> HardwareProfile:
    data = dict(
        hostname="test",
        os_name="TestOS",
        os_version="1",
        kernel="test",
        arch="x86_64",
        cpu_model="Test CPU",
        cpu_cores=4,
        cpu_threads=4,
        ram_mb=8192,
        ram_available_mb=4096,
        gpus=[],
        storage_total_gb=100.0,
        storage_free_gb=40.0,
        storage_path="/",
        has_battery=False,
    )
    data.update(overrides)
    return HardwareProfile(**data)


class HardwareTests(unittest.TestCase):
    def test_detect_returns_sane_values(self) -> None:
        profile = detect_hardware()
        self.assertGreaterEqual(profile.cpu_cores, 1)
        self.assertGreater(profile.ram_mb, 0)
        self.assertGreaterEqual(profile.storage_total_gb, 0)
        self.assertTrue(profile.arch)

    def test_tier_nano(self) -> None:
        self.assertEqual(classify_tier(_profile(ram_mb=1024, cpu_cores=2)), "nano")

    def test_tier_lite(self) -> None:
        self.assertEqual(classify_tier(_profile(ram_mb=4096, cpu_cores=2)), "lite")

    def test_tier_standard(self) -> None:
        self.assertEqual(classify_tier(_profile(ram_mb=12288, cpu_cores=4)), "standard")

    def test_tier_performance(self) -> None:
        self.assertEqual(classify_tier(_profile(ram_mb=32768, cpu_cores=8)), "performance")

    def test_adapt_nano_disables_local_llm(self) -> None:
        cfg = adapt(_profile(ram_mb=1024, cpu_cores=1))
        self.assertEqual(cfg.tier, "nano")
        self.assertFalse(cfg.enable_local_llm)
        self.assertEqual(cfg.concurrency, 1)
        self.assertIn("chat", cfg.features)

    def test_low_storage_drops_install(self) -> None:
        cfg = adapt(_profile(ram_mb=12288, storage_free_gb=2.0))
        self.assertNotIn("install", cfg.features)


if __name__ == "__main__":
    unittest.main()
