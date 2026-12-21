import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jarvis.integrations.cloud_bridge import CloudBridgeClient, scrub_cloud_payload
from voice_assistant import parse_text_command


def _load_gateway_module():
    gw_path = PROJECT_ROOT / "cloud-sandbox" / "gateway.py"
    spec = importlib.util.spec_from_file_location("jarvis_cloud_gateway", str(gw_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["jarvis_cloud_gateway"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestCloudBridgeAndGateway(unittest.TestCase):
    def test_unconfigured_bridge_returns_disabled_without_tripping_circuit(self) -> None:
        with patch.dict(os.environ, {"JARVIS_CLOUD_URL": "", "JARVIS_CLOUD_TOKEN": ""}, clear=False):
            client = CloudBridgeClient()
            res = client.cloud_health()
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "disabled")
            self.assertFalse(client._is_circuit_open())

    def test_circuit_breaker_opens_on_html_login_redirect_and_recovers_after_cooldown(self) -> None:
        now = {"t": 100.0}

        class _HtmlRedirectResp:
            status_code = 302
            headers = {"Content-Type": "text/html; charset=utf-8"}

            def json(self):
                raise ValueError("not json")

        calls = {"n": 0}

        def _req(*_a, **_kw):
            calls["n"] += 1
            return _HtmlRedirectResp()

        client = CloudBridgeClient(
            base_url="https://demo.app.github.dev",
            token="T" * 40,
            requester=_req,
            clock=lambda: now["t"],
        )
        r1 = client.cloud_health()
        r2 = client.cloud_health()
        r3 = client.cloud_health()  # Circuit open -> zero HTTP call!
        self.assertEqual(r1["status"], "redirect_blocked")
        self.assertEqual(r2["status"], "redirect_blocked")
        self.assertEqual(r3["status"], "circuit_open")
        self.assertEqual(calls["n"], 2)

        # After 61s cooldown, circuit closes again
        now["t"] += 61.0
        self.assertFalse(client._is_circuit_open())

    def test_deep_pii_and_secret_scrubbing_and_omniparser_gpu_opt_in(self) -> None:
        fake_sk = "sk_" + "live_ABCDEF1234567890"
        scrubbed = scrub_cloud_payload(
            {
                "note": f"OTP: 739201, phone +91 62811 88133, 9876543210, {fake_sk}",
                "uri": "whatsapp://send?phone=916281188133&text=hello",
                "hdr": "Authorization: Bearer secret_jwt_xyz\nCookie: sid=abc123",
            }
        )
        blob = json.dumps(scrubbed)
        for forbidden in ("739201", "6281188133", "9876543210", fake_sk, "whatsapp://send", "abc123"):
            self.assertNotIn(forbidden, blob)

        # OmniParser disabled by default unless JARVIS_CLOUD_VISION_GPU=true
        client = CloudBridgeClient(base_url="https://demo.app.github.dev", token="T" * 40)
        res = client.cloud_omniparser_locate("Send", b"img", active_window={"title": "Notepad", "process": "notepad.exe"})
        self.assertEqual(res["status"], "disabled")

    def test_gateway_enforces_token_len_auth_size_cap_repo_allowlist_and_single_use_approval(self) -> None:
        gw = _load_gateway_module()

        # Fail-closed validation on short token or bad repo
        with self.assertRaises(ValueError):
            gw.GatewayConfig(token="short", allowed_repo="abhi/Jarvis").validate()
        with self.assertRaises(ValueError):
            gw.GatewayConfig(token="A" * 40, allowed_repo="not-a-repo").validate()

        cfg = gw.GatewayConfig(
            token="S" * 40,
            allowed_repo="abhi/Jarvis",
            max_body_bytes=256,
            rate_limit_per_min=10,
            coder_url="http://coder:8081",
        )
        cfg.validate()
        state = gw.GatewayState(config=cfg)
        auth_hdr = {"Authorization": f"Bearer {'S' * 40}"}

        with patch.object(gw, "_proxy_internal_json", return_value=None):
            # 401 on missing/bad auth
            code, _ = gw.handle_gateway_request(state, method="GET", path="/health", headers={}, raw_body=b"")
            self.assertEqual(code, 401)

            # 200 on valid health
            code, body = gw.handle_gateway_request(state, method="GET", path="/health", headers=auth_hdr, raw_body=b"")
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertTrue(body["services"]["coder"])
            self.assertFalse(body["services"]["brain"])

            # 413 on oversized payload
            code, _ = gw.handle_gateway_request(
                state, method="POST", path="/v1/coder/propose", headers=auth_hdr, raw_body=b"x" * 300
            )
            self.assertEqual(code, 413)

            # 403 on non-allowlisted repo
            code, _ = gw.handle_gateway_request(
                state,
                method="POST",
                path="/v1/coder/propose",
                headers=auth_hdr,
                raw_body=json.dumps({"repo": "evil/Other", "goal": "hack"}).encode(),
            )
            self.assertEqual(code, 403)

            # 202 on allowlisted repo -> jarvis-cloud/* branch namespace
            code, body = gw.handle_gateway_request(
                state,
                method="POST",
                path="/v1/coder/propose",
                headers=auth_hdr,
                raw_body=json.dumps({"repo": "abhi/Jarvis", "goal": "Optimize parser"}).encode(),
            )
            self.assertEqual(code, 202)
            self.assertTrue(body["branch"].startswith("jarvis-cloud/"))

            # Merge rejects bare confirm=True without approval_token
            code, _ = gw.handle_gateway_request(
                state,
                method="POST",
                path="/v1/coder/merge",
                headers=auth_hdr,
                raw_body=json.dumps({"pr_id": 7, "confirm": True}).encode(),
            )
            self.assertEqual(code, 403)

            # Merge succeeds once with valid single-use approval_token, then blocks replay!
            tok = "human_approved_token_123456"
            merge_body = json.dumps({"pr_id": 7, "approval_token": tok}).encode()
            code1, _ = gw.handle_gateway_request(state, method="POST", path="/v1/coder/merge", headers=auth_hdr, raw_body=merge_body)
            code2, _ = gw.handle_gateway_request(state, method="POST", path="/v1/coder/merge", headers=auth_hdr, raw_body=merge_body)
            self.assertEqual(code1, 200)
            self.assertEqual(code2, 403)

    def test_cloud_cli_shortcuts(self) -> None:
        self.assertEqual(parse_text_command("cloud status"), ("manage_skills", {"action": "cloud_status"}))
        self.assertEqual(parse_text_command("cloud brain memory"), ("manage_skills", {"action": "cloud_brain", "goal": "memory"}))
        self.assertEqual(parse_text_command("cloud evolve fix bug"), ("manage_skills", {"action": "cloud_evolve", "goal": "fix bug"}))
        self.assertEqual(
            parse_text_command("cloud merge 12 tok_1234567890abcdef"),
            {"action": "cloud_merge", "name": "12", "confirm": True, "approval_token": "tok_1234567890abcdef"}
            if False
            else ("manage_skills", {"action": "cloud_merge", "name": "12", "confirm": True, "approval_token": "tok_1234567890abcdef"}),
        )


if __name__ == "__main__":
    unittest.main()
