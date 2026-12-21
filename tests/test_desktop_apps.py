import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.pc.pc_control import BUILTIN_WEBSITES, open_app, open_website


class TestDesktopAppsAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.desktop = self.root / "Desktop"
        self.desktop.mkdir(parents=True, exist_ok=True)
        self.memory = JarvisMemory(self.root / "memory.db")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp_dir.cleanup()

    def test_custom_lnk_app_shortcut_launches_safely(self) -> None:
        wa_lnk = self.desktop / "WhatsApp.lnk"
        wa_lnk.write_bytes(b"fake-lnk")
        self.memory.set_preference("app.whatsapp", str(wa_lnk))

        launched: list[list[str]] = []
        res = open_app(
            "whatsapp",
            memory=self.memory,
            dry_run=False,
            launcher=launched.append,
            shortcut_dirs=[self.desktop],
        )
        self.assertEqual(res, "Opened app 'whatsapp'.")
        self.assertEqual(launched, [["explorer.exe", str(wa_lnk.resolve())]])

    def test_auto_discovers_desktop_lnk_exact_and_prefix(self) -> None:
        capcut = self.desktop / "CapCut.lnk"
        zoom = self.desktop / "Zoom Workplace.lnk"
        capcut.write_bytes(b"fake-lnk")
        zoom.write_bytes(b"fake-lnk")

        launched: list[list[str]] = []
        r1 = open_app("CapCut", dry_run=False, launcher=launched.append, shortcut_dirs=[self.desktop])
        r2 = open_app("zoom", dry_run=False, launcher=launched.append, shortcut_dirs=[self.desktop])
        self.assertEqual(r1, "Opened app 'capcut'.")
        self.assertEqual(r2, "Opened app 'zoom'.")
        self.assertEqual(launched[0], ["explorer.exe", str(capcut.resolve())])
        self.assertEqual(launched[1], ["explorer.exe", str(zoom.resolve())])

    def test_blocks_shell_and_uninstaller_lnk_shortcuts(self) -> None:
        ps_lnk = self.desktop / "PowerShell.lnk"
        cmd_lnk = self.desktop / "cmd.lnk"
        unins_lnk = self.desktop / "Uninstall CapCut.lnk"
        for p in (ps_lnk, cmd_lnk, unins_lnk):
            p.write_bytes(b"fake-lnk")

        self.memory.set_preference("app.evilps", str(ps_lnk))
        launched: list[list[str]] = []

        for name in ("powershell", "cmd", "evilps", "uninstall_capcut"):
            out = open_app(
                name,
                memory=self.memory,
                dry_run=False,
                launcher=launched.append,
                shortcut_dirs=[self.desktop],
            )
            self.assertNotIn("Opened app", out, f"Blocked app '{name}' should never launch: {out}")
        self.assertEqual(launched, [])

    def test_whatsapp_uri_fallback_and_google_flow_website(self) -> None:
        launched: list[list[str]] = []
        # No Desktop .lnk -> falls back to whatsapp: URI
        res = open_app("whatsapp", dry_run=False, launcher=launched.append, shortcut_dirs=[self.desktop])
        self.assertEqual(res, "Opened app 'whatsapp'.")
        self.assertEqual(launched, [["whatsapp:"]])

        # google_flow is built-in
        self.assertIn("google_flow", BUILTIN_WEBSITES)
        opened: list[str] = []
        w_res = open_website("Google Flow", dry_run=False, browser_opener=opened.append)
        self.assertEqual(opened, ["https://labs.google/fx/tools/flow"])
        self.assertIn("Opened website 'google_flow'", w_res)


if __name__ == "__main__":
    unittest.main()
