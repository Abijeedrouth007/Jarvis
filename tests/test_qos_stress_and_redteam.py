from concurrent.futures import ThreadPoolExecutor
import http.client
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.core.memory import JarvisMemory
from jarvis.integrations import cloud_bridge as cb_mod
from jarvis.ui.launcher import JarvisProcessManager, create_launcher_server


def _load_module(name: str, rel_path: str):
    path = PROJECT_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestQoSStressAndRedTeam(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.memory = JarvisMemory(self.root / "memory.db")

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_qos_sqlite_wal_concurrency_and_atomic_single_winner_claim(self) -> None:
        prop = self.memory.create_code_proposal(
            slug="race_test",
            branch_name="jarvis-local/race_test",
            worktree_path=str(self.root / "wt"),
            goal="Atomic race check",
            status="pending_approval",
            evals_passed=True,
        )

        # 1. Race 16 threads simultaneously trying to claim the same approval
        barrier = threading.Barrier(16)

        def _claim(_i: int) -> bool:
            barrier.wait(timeout=5.0)
            ok, _msg, _row = self.memory.claim_code_proposal_approval(prop["id"])
            return ok

        with ThreadPoolExecutor(max_workers=16) as pool:
            outcomes = list(pool.map(_claim, range(16)))
        self.assertEqual(outcomes.count(True), 1, f"Expected exactly 1 atomic claim winner, got: {outcomes}")

        # 2. Hammer 32 concurrent memory_block + episode writes/searches with 0 SQLite lock errors
        def _worker(idx: int) -> int:
            self.memory.upsert_memory_block(f"blk_{idx % 4}", f"Concurrent state {idx}")
            self.memory.record_episode(f"Workflow {idx % 6}", [f"step_{idx}"], outcome="success")
            return len(self.memory.search_episodes("Workflow"))

        with ThreadPoolExecutor(max_workers=16) as pool:
            counts = list(pool.map(_worker, range(32)))
        self.assertEqual(len(counts), 32)
        self.assertTrue(all(c >= 1 for c in counts))

    def test_redteam_doh_ssrf_rebinding_and_pat_leak_and_porcelain_z(self) -> None:
        # 1. DoH DNS-rebinding returning loopback/private/metadata IPs MUST be rejected
        class _FakeDohResp:
            def __init__(self, ip: str) -> None:
                self.status_code = 200
                self._ip = ip

            def json(self) -> dict:
                return {"Answer": [{"type": 1, "data": self._ip}]}

        cb_mod._DOH_CACHE.clear()
        for bad_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254"):
            with patch.object(cb_mod.requests, "get", return_value=_FakeDohResp(bad_ip)):
                self.assertIsNone(cb_mod._resolve_host_via_doh(f"rebind-{bad_ip}.example.com"))

        # Public global IPv4 succeeds
        with patch.object(cb_mod.requests, "get", return_value=_FakeDohResp("4.213.106.172")):
            self.assertEqual(cb_mod._resolve_host_via_doh("valid-codespace.app.github.dev"), "4.213.106.172")
        cb_mod._DOH_CACHE.clear()

        # 2. coder_worker PAT redaction + porcelain -z nested/rename extraction
        cw = _load_module("jarvis_cloud_coder_worker", "cloud-sandbox/coder_worker.py")
        cw.GITHUB_PAT = "ghp_TESTPATVALUE987654321"
        try:
            scrubbed = cw._redact_pat("fatal: Authentication failed for 'https://x-access-token:ghp_TESTPATVALUE987654321@github.com/a/b.git'")
            self.assertNotIn("ghp_TESTPATVALUE987654321", scrubbed)
            self.assertIn("[REDACTED_GITHUB_PAT]", scrubbed)
        finally:
            cw.GITHUB_PAT = ""

        paths = cw._extract_porcelain_z_paths("?? nested/.env\0R  evals.py\0safe_name.py\0M  jarvis/core/demo.py\0")
        self.assertIn("nested/.env", paths)
        self.assertIn("evals.py", paths)
        self.assertIn("safe_name.py", paths)

    def test_control_panel_qos_burst_csrf_rebinding_and_gemini_live_lifecycle(self) -> None:
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 42424

        mgr = JarvisProcessManager(
            project_root=PROJECT_ROOT,
            logs_dir=self.root / "logs",
            memory_path=self.root / "memory.db",
            backend="live",
            mode="all",
            dry_run=True,
            popen_factory=lambda *a, **kw: fake_proc,
        )
        srv = create_launcher_server(mgr, host="127.0.0.1", port=0)
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. DNS-rebinding Host header blocked (403)
            c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            c1.request("GET", "/api/health", headers={"Host": "evil.attacker.com"})
            self.assertEqual(c1.getresponse().status, 403)
            c1.close()

            # 2. Cross-origin CSRF blocked (403) and missing X-Jarvis-Token blocked (403)
            c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            c2.request("GET", "/api/status", headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.com"})
            self.assertEqual(c2.getresponse().status, 403)
            c2.close()

            c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            c3.request("GET", "/api/status", headers={"Host": f"127.0.0.1:{port}"})
            self.assertEqual(c3.getresponse().status, 403)
            c3.close()

            # 3. Start Gemini Live voice via Control Panel API -> verify running -> stop
            headers = {
                "Host": f"127.0.0.1:{port}",
                "X-Jarvis-Token": mgr.launcher_token,
                "Content-Type": "application/json",
            }
            c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            c4.request("POST", "/api/action", body=json.dumps({"action": "start_voice_live"}), headers=headers)
            r_start = c4.getresponse()
            start_data = json.loads(r_start.read().decode())
            c4.close()
            self.assertEqual(r_start.status, 200)
            self.assertTrue(start_data["ok"])
            self.assertEqual(start_data["status"]["voice"]["profile"], "voice_live")

            # 4. QoS burst: 30 concurrent authenticated Control Panel status/skills/plans reads
            def _poll(_i: int) -> int:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                try:
                    endpoint = ("/api/status", "/api/skills", "/api/plans")[_i % 3]
                    conn.request("GET", endpoint, headers={"Host": f"127.0.0.1:{port}", "X-Jarvis-Token": mgr.launcher_token})
                    resp = conn.getresponse()
                    resp.read()
                    return resp.status
                finally:
                    conn.close()

            with ThreadPoolExecutor(max_workers=10) as pool:
                codes = list(pool.map(_poll, range(30)))
            self.assertEqual(codes, [200] * 30)

            # Stop voice slot cleanly
            c5 = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            c5.request("POST", "/api/action", body=json.dumps({"action": "stop_voice"}), headers=headers)
            self.assertEqual(c5.getresponse().status, 200)
            c5.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
