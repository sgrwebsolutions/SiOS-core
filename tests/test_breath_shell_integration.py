"""Unit tests for ADR 0068: Breath Evolved Live Shell Integration & UX Polish."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import unittest
from pathlib import Path

from sios.ui.web_shell import BreathShellServer


class BreathShellIntegrationTests(unittest.TestCase):
    def _req(self, host: str, port: int, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(host, port, timeout=5)
        from tests.helpers import fetch_session_token
        try:
            hdrs: dict[str, str] = {"Host": f"{host}:{port}", "Origin": f"http://{host}:{port}"}
            if path.startswith("/api/"):
                hdrs["X-SiOS-Token"] = fetch_session_token(host, port)
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=raw, headers=hdrs)
            else:
                conn.request(method, path, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_shell_serves_original_glass_orb_and_proper_svg_folder_icons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(td))
            host, port = srv.start()
            try:
                c, html = self._req(host, port, "GET", "/")
                self.assertEqual(c, 200)
                text = html.decode("utf-8")
                self.assertIn("What do you want to do today?", text)
                self.assertIn("/assets/glass/home.png", text)
                self.assertIn("/assets/icons/folder-home.svg", text)
                self.assertIn("/assets/icons/folder-generic.svg", text)

                for asset in (
                    "/favicon.ico",
                    "/assets/glass/home.png",
                    "/assets/glass/ready.png",
                    "/assets/glass/work_shell.png",
                    "/assets/icons/folder-home.svg",
                    "/assets/icons/folder-generic.svg",
                    "/assets/icons/icon-terminal.svg",
                ):
                    sc, data = self._req(host, port, "GET", asset)
                    self.assertEqual(sc, 200, asset)
                    self.assertGreater(len(data), 100, asset)
            finally:
                srv.stop()

    def test_all_wired_api_endpoints_and_localization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("SIOS_HOME")
            os.environ["SIOS_HOME"] = td
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=Path(td))
            host, port = srv.start()
            try:
                # EN / FR / RU localization + Ants strictly OFF by default
                for lang, expected in (
                    ("en", "What do you want to do today?"),
                    ("fr", "Que veux-tu faire aujourd'hui ?"),
                    ("ru", "Что ты хочешь сделать сегодня?"),
                ):
                    sc, raw = self._req(host, port, "GET", f"/api/overview?lang={lang}")
                    self.assertEqual(sc, 200)
                    ov = json.loads(raw.decode("utf-8"))
                    self.assertEqual(ov["copy"]["prompt"], expected)
                    self.assertFalse(ov["ants"]["enabled"])
                    self.assertTrue(ov["ants"]["default_off"])

                # Chat routing: Manual Mode, Games, Open Anything, Verify My Privacy, Self-Improve, Brain
                for prompt, exp_action in (
                    ("I wanna use the pc manually", "switch_manual"),
                    ("back to breath", "switch_breath"),
                    ("I wanna run Cyberpunk", "show_card"),
                    ("open VLC.dmg", "show_card"),
                    ("prove my privacy on Ants", "show_card"),
                    ("what did you improve this week?", "show_card"),
                    ("which brain am I using?", "show_card"),
                ):
                    sc, raw = self._req(host, port, "POST", "/api/chat", {"text": prompt, "lang": "en"})
                    self.assertEqual(sc, 200)
                    d = json.loads(raw.decode("utf-8"))
                    self.assertEqual(d["action"], exp_action, prompt)

                # Struggle Helper 2-step flow -> Rewind checkpoint
                sc1, r1 = self._req(host, port, "POST", "/api/helper/trigger", {"target": "report.docx", "lang": "en"})
                self.assertEqual(sc1, 200)
                self.assertEqual(json.loads(r1)["prompt"], "Do you want some help?")

                sc2, r2 = self._req(host, port, "POST", "/api/helper/respond", {"reply": "yes"})
                self.assertEqual(sc2, 200)
                self.assertIn("wanted to do", json.loads(r2)["prompt"].lower())

                sc3, r3 = self._req(host, port, "POST", "/api/helper/respond", {"reply": "yes"})
                self.assertEqual(sc3, 200)
                d3 = json.loads(r3)
                self.assertEqual(d3["state"], "done")
                self.assertTrue(d3.get("rewind_snapshot_id"))

                # Accessibility + Family + Ants opt-in toggle + Kill-switch
                sc_a, r_a = self._req(host, port, "POST", "/api/accessibility", {"high_contrast": True, "large_text": True})
                self.assertEqual(sc_a, 200)
                self.assertTrue(json.loads(r_a)["accessibility"]["high_contrast"])

                sc_t, r_t = self._req(host, port, "POST", "/api/ants/toggle", {"enabled": True})
                self.assertTrue(json.loads(r_t)["enabled"])
                sc_t2, r_t2 = self._req(host, port, "POST", "/api/ants/toggle", {"enabled": False})
                self.assertFalse(json.loads(r_t2)["enabled"])
            finally:
                srv.stop()
                if old is None:
                    os.environ.pop("SIOS_HOME", None)
                else:
                    os.environ["SIOS_HOME"] = old


if __name__ == "__main__":
    unittest.main()
