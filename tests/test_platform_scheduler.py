"""Unit tests for cross-platform OS memory/process adapters and Win/macOS/Linux/t3-only schedulers."""

from __future__ import annotations

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import _helpers  # noqa: F401  # adds src/ to sys.path
from t3po import platform_ops, scaffold, scheduler
from t3po.config import load_config


class PlatformOpsTests(unittest.TestCase):
    def test_linux_proc_meminfo_parser(self) -> None:
        sample = """MemTotal:       16384000 kB
MemFree:         2048000 kB
MemAvailable:    8192000 kB
Buffers:          512000 kB
Cached:          4096000 kB
CommitLimit:    24576000 kB
Committed_AS:   12288000 kB
"""
        mem = platform_ops.parse_proc_meminfo(sample)
        self.assertIsNotNone(mem)
        assert mem is not None
        self.assertAlmostEqual(mem["commit_frac"], 0.5, places=3)
        self.assertAlmostEqual(mem["free_gb"], (8192000 * 1024) / platform_ops.GB, places=3)
        self.assertAlmostEqual(mem["total_gb"], (16384000 * 1024) / platform_ops.GB, places=3)

        # Fallback without MemAvailable
        fallback = "MemTotal: 10000000 kB\nMemFree: 2000000 kB\nBuffers: 1000000 kB\nCached: 2000000 kB\n"
        mem2 = platform_ops.parse_proc_meminfo(fallback)
        self.assertIsNotNone(mem2)
        assert mem2 is not None
        self.assertAlmostEqual(mem2["commit_frac"], 0.5, places=3)

        self.assertIsNone(platform_ops.parse_proc_meminfo("bad data"))

    def test_macos_vm_stat_parser_intel_and_apple_silicon(self) -> None:
        # Apple Silicon 16384-byte pages on 16 GiB RAM
        sample = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                              200000.
Pages active:                            400000.
Pages inactive:                          250000.
Pages speculative:                        50000.
Pages wired down:                        148576.
Pages purgeable:                          24288.
"""
        total = 16 * platform_ops.GB
        mem = platform_ops.parse_macos_vm_stat(sample, total)
        self.assertIsNotNone(mem)
        assert mem is not None
        expected_avail = (200000 + 250000 + 50000 + 24288) * 16384
        self.assertAlmostEqual(mem["free_gb"], expected_avail / platform_ops.GB, places=3)
        self.assertAlmostEqual(mem["commit_frac"], (total - expected_avail) / total, places=3)
        self.assertIsNone(platform_ops.parse_macos_vm_stat("", total))
        self.assertIsNone(platform_ops.parse_macos_vm_stat(sample, 0))

    def test_t3_process_name_matching(self) -> None:
        self.assertTrue(platform_ops.match_t3_process_name("t3.exe"))
        self.assertTrue(platform_ops.match_t3_process_name("T3.EXE"))
        self.assertTrue(platform_ops.match_t3_process_name("/Applications/T3 Code.app/Contents/MacOS/T3 Code"))
        self.assertTrue(platform_ops.match_t3_process_name("/home/user/.t3/runtime/versions/1.0/t3"))
        self.assertFalse(platform_ops.match_t3_process_name("python3"))
        self.assertFalse(platform_ops.match_t3_process_name("notepad.exe"))

    def test_live_host_system_memory(self) -> None:
        mem = platform_ops.system_memory()
        self.assertIsNotNone(mem)
        assert mem is not None
        self.assertGreater(mem["total_gb"], 0.1)
        self.assertGreaterEqual(mem["commit_frac"], 0.0)
        self.assertLessEqual(mem["commit_frac"], 2.0)

    def test_webhook_secret_validation_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="t3po-sec-") as td:
            p = platform_ops.secret_wake_path("emails", Path(td))
            platform_ops.write_secret_file(p, "https://relay.example/abc123")
            self.assertEqual(platform_ops.load_webhook_url("emails", Path(td)), "https://relay.example/abc123")
            with self.assertRaises(ValueError):
                platform_ops.validate_webhook_url("javascript:alert(1)")
            with self.assertRaises(ValueError):
                platform_ops.validate_webhook_url("https://relay.example/bad url")


class SchedulerGeneratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-sched-test-")
        self.root = Path(self.tmp.name) / "my bots"  # intentional space in path!
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", scheduler_mode="os")
        self.cfg = load_config(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_windows_ps_generation(self) -> None:
        ps = scheduler.render_windows_ps(self.root, self.cfg, action="install")
        self.assertIn("Register-ScheduledTask", ps)
        self.assertIn("MultipleInstances IgnoreNew", ps)
        self.assertIn("Dispatch", ps)
        self.assertIn("Health-0730", ps)
        self.assertIn("Digest-0830", ps)
        self.assertIn("Dashboard-1100", ps)

        ps_rm = scheduler.render_windows_ps(self.root, self.cfg, action="remove")
        self.assertIn("Unregister-ScheduledTask", ps_rm)

    def test_macos_launchd_plists_valid_xml(self) -> None:
        plists = scheduler.render_launchd_plists(self.root, self.cfg)
        self.assertGreaterEqual(len(plists), 7)
        for fname, xml_txt in plists.items():
            self.assertTrue(fname.endswith(".plist"))
            parsed = ET.fromstring(xml_txt)
            self.assertEqual(parsed.tag, "plist")
            self.assertIn(str(self.root.resolve()), xml_txt)

    def test_linux_systemd_units_and_crontab_merge(self) -> None:
        units = scheduler.render_systemd_units(self.root, self.cfg)
        services = [k for k in units if k.endswith(".service")]
        timers = [k for k in units if k.endswith(".timer")]
        self.assertEqual(len(services), len(timers))
        self.assertGreaterEqual(len(timers), 7)
        dispatch_timer = next(v for k, v in units.items() if k.endswith("-dispatch.timer"))
        self.assertIn("OnUnitActiveSec=2min", dispatch_timer)
        health_timer = next(v for k, v in units.items() if k.endswith("-health.timer"))
        self.assertIn("OnCalendar=*-*-* 07:30:00", health_timer)
        self.assertIn("Persistent=true", health_timer)

        ws_tag = scheduler.workspace_tag(self.root)
        block = scheduler.render_crontab_block(self.root, self.cfg)
        self.assertIn("*/2 * * * *", block)
        merged = scheduler.merge_crontab_text("0 1 * * * /usr/bin/backup\n", ws_tag, block)
        self.assertIn("/usr/bin/backup", merged)
        self.assertIn(f"# BEGIN t3po:{ws_tag}", merged)
        # Re-merging replaces cleanly without duplication
        merged2 = scheduler.merge_crontab_text(merged, ws_tag, block)
        self.assertEqual(merged, merged2)
        # Removing restores original crontab
        cleaned = scheduler.merge_crontab_text(merged2, ws_tag, None)
        self.assertEqual(cleaned.strip(), "0 1 * * * /usr/bin/backup")

    def test_t3_only_mode_skips_os_scheduler(self) -> None:
        t3_root = Path(self.tmp.name) / "ws-t3only"
        scaffold.init_workspace(t3_root, owner_name="Alex", timezone="UTC", scheduler_mode="t3-only")
        res = scheduler.manage_scheduler(t3_root, "install", dry_run=False)
        self.assertEqual(res["mode"], "t3-only")
        self.assertEqual(res["backend"], "none")
        # In t3-only mode, DG-1 and RT-1 task files are marked `status: active`
        rt1 = (t3_root / "router" / "tasks" / "RT-1.md").read_text(encoding="utf-8")
        dg1 = (t3_root / "router" / "tasks" / "DG-1.md").read_text(encoding="utf-8")
        self.assertIn("- **status:** active", rt1)
        self.assertIn("- **status:** active", dg1)


if __name__ == "__main__":
    unittest.main()
