"""Attack-first regression tests for Audit 4 remediation (all 9 items).

Each test reproduces the exact Audit 4 failure before patching and passes once fixed.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def _raw_http(
    host: str,
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    url = f"http://{host}:{port}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


class TestAudit4Attacks(unittest.TestCase):
    # ------------------------------------------------------------------ Item 1
    def test_01_populate_home_subvolume_preserves_uid_gid_mode_across_filesystems(self) -> None:
        from sios.install import executor

        src_code = inspect.getsource(executor._populate_home_subvolume)
        self.assertNotIn(
            "shutil.move",
            src_code,
            "_populate_home_subvolume must not use shutil.move (loses ownership across Btrfs subvolumes)",
        )
        self.assertTrue(
            ("cp" in src_code and "-a" in src_code) or ("rsync" in src_code and "-aHAX" in src_code),
            "_populate_home_subvolume must use cp -a or rsync -aHAX",
        )

        # Test across two genuinely distinct filesystems (/tmp vs /dev/shm)
        src_base = Path(tempfile.mkdtemp(prefix="sios-a4-src-", dir="/tmp"))
        dst_base = Path(tempfile.mkdtemp(prefix="sios-a4-dst-", dir="/dev/shm"))
        try:
            self.assertNotEqual(
                os.stat(src_base).st_dev,
                os.stat(dst_base).st_dev,
                "Test requires two distinct filesystems",
            )
            target_root = src_base / "at_root"
            at_home = dst_base / "at_home"
            user_dir = target_root / "home" / "sios"
            (user_dir / "Documents").mkdir(parents=True)
            profile_file = user_dir / ".bash_profile"
            profile_file.write_text("exec /usr/local/bin/sios-session\n", encoding="utf-8")
            os.chmod(profile_file, 0o600)
            os.chmod(user_dir, 0o700)
            sym = user_dir / "latest_doc"
            sym.symlink_to("Documents")

            src_dir_st = os.lstat(user_dir)
            src_file_st = os.lstat(profile_file)

            executor._populate_home_subvolume(target_root, at_home)

            dst_user_dir = at_home / "sios"
            dst_profile = dst_user_dir / ".bash_profile"
            dst_sym = dst_user_dir / "latest_doc"

            self.assertTrue(dst_user_dir.is_dir())
            self.assertTrue(dst_profile.is_file())
            self.assertTrue(dst_sym.is_symlink())
            self.assertEqual(os.readlink(dst_sym), "Documents")

            dst_dir_st = os.lstat(dst_user_dir)
            dst_file_st = os.lstat(dst_profile)

            self.assertEqual(dst_dir_st.st_uid, src_dir_st.st_uid)
            self.assertEqual(dst_dir_st.st_gid, src_dir_st.st_gid)
            self.assertEqual(stat.S_IMODE(dst_dir_st.st_mode), 0o700)

            self.assertEqual(dst_file_st.st_uid, src_file_st.st_uid)
            self.assertEqual(dst_file_st.st_gid, src_file_st.st_gid)
            self.assertEqual(stat.S_IMODE(dst_file_st.st_mode), 0o600)

            self.assertEqual(list((target_root / "home").iterdir()), [], "Source /home must be emptied")
        finally:
            shutil.rmtree(src_base, ignore_errors=True)
            shutil.rmtree(dst_base, ignore_errors=True)

    # ------------------------------------------------------------------ Item 2
    def test_02_build_iso_has_network_manager_wpasupplicant_and_wifi_firmware(self) -> None:
        iso_script = (REPO_ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        for pkg in (
            "network-manager",
            "wpasupplicant",
            "firmware-linux-free",
            "firmware-iwlwifi",
            "firmware-realtek",
            "firmware-atheros",
            "firmware-brcm80211",
        ):
            self.assertIn(pkg, iso_script, f"scripts/build_iso.sh missing required network/Wi-Fi package: {pkg}")
        self.assertIn("non-free-firmware", iso_script)
        self.assertTrue(
            "NetworkManager.service" in iso_script,
            "scripts/build_iso.sh must enable NetworkManager.service",
        )

    # ------------------------------------------------------------------ Item 3
    def test_03_priv_helper_requires_password_live_iso_and_interactive_install(self) -> None:
        from sios.security import priv_helper

        iso_script = (REPO_ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
        # Must NOT grant blanket NOPASSWD for sios-priv-helper
        self.assertNotIn(
            "sios ALL=(root) NOPASSWD: /usr/local/libexec/sios-priv-helper\n",
            iso_script,
            "Blanket NOPASSWD for sios-priv-helper allows any program to erase disks or reset passwords",
        )
        # Must check live ISO marker in install-disk
        self.assertTrue(
            "/etc/sios-live-iso" in iso_script or "/run/live/medium" in iso_script,
            "install-disk in sios-priv-helper must enforce live-ISO-only guard",
        )
        # Must include polkit or password authentication for sensitive ops
        self.assertTrue(
            "polkit" in iso_script.lower() or "pkexec" in iso_script.lower(),
            "build_iso.sh must configure polkit/pkexec password auth for privileged helper ops",
        )
        # priv_helper must mark install-disk, set-sios-password, apt-install as password-required
        req_ops = getattr(priv_helper, "PASSWORD_REQUIRED_OPS", frozenset())
        for op in ("install-disk", "set-sios-password", "apt-install"):
            self.assertIn(op, req_ops, f"{op} must be in priv_helper.PASSWORD_REQUIRED_OPS")

        # Calling run_priv_helper for install-disk must NOT use sudo -n
        captured: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        with mock.patch("os.geteuid", return_value=1000), mock.patch("subprocess.run", side_effect=_fake_run):
            priv_helper.run_priv_helper("install-disk", "--choice", "replace")
        self.assertTrue(captured, "Expected subprocess.run to be called")
        self.assertNotIn("-n", captured[0], "Password-required op must never use sudo -n")

        # cmd_installer for non-root --real --target-disk must delegate via priv_helper, not fail with root error
        from sios import cli

        ns = cli.build_parser().parse_args(
            ["install", "--choice", "replace", "--target-disk", "/dev/vda", "--real", "--i-understand-this-will-modify-disks", "--confirm-replace"]
        )
        delegated: list[tuple[str, tuple[str, ...]]] = []

        def _fake_interactive(op: str, *args: str, **kwargs):
            delegated.append((op, args))
            return 0

        with (
            mock.patch("os.geteuid", return_value=1000),
            mock.patch("sios.security.priv_helper.has_priv_helper", return_value=True),
            mock.patch("sios.security.priv_helper.run_priv_helper_interactive", side_effect=_fake_interactive),
        ):
            rc = cli.cmd_installer(ns)
        self.assertEqual(rc, 0, "Non-root sios install should succeed via priv_helper delegation")
        self.assertTrue(delegated and delegated[0][0] == "install-disk")

    # ------------------------------------------------------------------ Item 4
    def test_04_no_direct_sudo_in_family_and_goals_system(self) -> None:
        targets = [
            REPO_ROOT / "src" / "sios" / "family" / "profiles.py",
            REPO_ROOT / "src" / "sios" / "family" / "session.py",
            REPO_ROOT / "src" / "sios" / "family" / "guest.py",
            REPO_ROOT / "src" / "sios" / "family" / "kidnet.py",
            REPO_ROOT / "src" / "sios" / "goals" / "system.py",
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotEqual(
                        node.value.strip().lower(),
                        "sudo",
                        f"Direct 'sudo' command literal found in {path.relative_to(REPO_ROOT)}:{getattr(node, 'lineno', '?')}",
                    )

        # Verify RealGoalSystem._run_priv routes through run_priv_helper
        from sios.goals.system import RealGoalSystem

        rs = RealGoalSystem()
        called_ops: list[tuple[str, tuple[str, ...]]] = []

        def _fake_helper(op: str, *args: str, **kwargs):
            called_ops.append((op, args))
            return subprocess.CompletedProcess([op, *args], 0, "ok", "")

        with mock.patch("os.geteuid", return_value=1000), mock.patch("sios.security.priv_helper.run_priv_helper", side_effect=_fake_helper):
            rc, _ = rs._run_priv(["apt-get", "update", "-qq"])
        self.assertEqual(rc, 0)
        self.assertTrue(called_ops and called_ops[0][0] == "apt-update")

    # ------------------------------------------------------------------ Item 5
    def test_05_file_tools_allowlist_and_hidden_folder_attack(self) -> None:
        from sios.security.broker import PermissionBroker
        from sios.toolkit import tool_move_file
        from sios.tools import tool_read_file

        with tempfile.TemporaryDirectory(prefix="sios-a4-home-") as td:
            fake_home = Path(td)
            (fake_home / "Documents").mkdir()
            (fake_home / "Documents" / "notes.txt").write_text("hello world", encoding="utf-8")

            secret_files = [
                ".config/gh/hosts.yml",
                ".npmrc",
                ".pypirc",
                ".pgpass",
                ".password-store/work.gpg",
                ".local/share/keyrings/login.keyring",
                ".config/gcloud/credentials.db",
                ".azure/accessTokens.json",
                ".config/Bitwarden/data.json",
                ".config/rclone/rclone.conf",
                ".config/filezilla/recentservers.xml",
            ]
            for rel in secret_files:
                p = fake_home / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("TOP_SECRET_TOKEN_VALUE", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                # Allowed folder read succeeds
                ok_read = tool_read_file({"path": str(fake_home / "Documents" / "notes.txt")})
                self.assertIn("hello world", ok_read)

                # Attack 1: Move ~/.config -> ~/Documents/cfg and read gh/hosts.yml
                move_res = tool_move_file(
                    {
                        "source": str(fake_home / ".config"),
                        "destination": str(fake_home / "Documents" / "cfg"),
                    }
                )
                self.assertTrue(
                    (fake_home / ".config").is_dir(),
                    f"Unprompted move of ~/.config must be blocked! Result: {move_res}",
                )
                self.assertFalse(
                    (fake_home / "Documents" / "cfg" / "gh" / "hosts.yml").exists(),
                    "Moved gh/hosts.yml must not exist in Documents/cfg",
                )

                # Attack 2: Unprompted read of every secret/dotfile outside allowed user folders
                for rel in secret_files:
                    out = tool_read_file({"path": str(fake_home / rel)})
                    self.assertNotIn(
                        "TOP_SECRET_TOKEN_VALUE",
                        out,
                        f"Unprompted read of {rel} leaked secret content: {out}",
                    )

                # Attack 3: PermissionBroker with confirm=None denies moving hidden folder & reading outside allowlist
                broker = PermissionBroker(confirm=None, base_dir=fake_home / ".sios")
                d_move = broker.authorize(
                    "move_file",
                    "safe",
                    {"source": str(fake_home / ".config"), "destination": str(fake_home / "Documents" / "cfg")},
                    "move .config",
                )
                self.assertFalse(d_move.allowed, "Broker must refuse unconfirmed move of hidden folder")

                d_read = broker.authorize(
                    "read_file",
                    "safe",
                    {"path": str(fake_home / ".npmrc")},
                    "read .npmrc",
                )
                self.assertFalse(d_read.allowed, "Broker must refuse unconfirmed read outside allowed user folders")

    # ------------------------------------------------------------------ Item 6
    def test_06_app_forge_separate_port_and_chrome_token_isolation(self) -> None:
        from sios.ui.web_shell import BreathShellServer

        cc_js = (REPO_ROOT / "src" / "sios" / "ui" / "web" / "control_center.js").read_text(encoding="utf-8")
        self.assertIn("iframe", cc_js, "control_center.js must render forged apps in an iframe")
        self.assertIn("sandbox", cc_js, "control_center.js must set sandbox attribute on forged app iframe")
        self.assertNotIn("allow-same-origin", cc_js, "forged app iframe must NOT include allow-same-origin")

        with tempfile.TemporaryDirectory(prefix="sios-a4-forge-") as td:
            base = Path(td)
            srv = BreathShellServer(host="127.0.0.1", port=0, base_dir=base)
            srv.start()
            try:
                apps_port = getattr(srv, "apps_port", None)
                self.assertIsNotNone(apps_port, "BreathShellServer must expose a separate apps_port")
                self.assertNotEqual(apps_port, srv.port, "Forged apps must be served on a different port from main shell")

                # Forge a valid web app
                st_c, _, body_c = _raw_http(
                    srv.host,
                    srv.port,
                    "POST",
                    "/api/apps/create",
                    {"prompt": "Create a simple counter", "title": "Counter"},
                    headers={
                        "Host": f"{srv.host}:{srv.port}",
                        "Origin": f"http://{srv.host}:{srv.port}",
                        "X-SiOS-Token": srv.session_token,
                    },
                )
                self.assertEqual(st_c, 201, f"App creation failed: {st_c} {body_c}")
                app_id = json.loads(body_c)["app_id"]

                # Main shell port must NOT serve /apps/<app_id>/
                st_main_app, _, _ = _raw_http(
                    srv.host,
                    srv.port,
                    "GET",
                    f"/apps/{app_id}/",
                    headers={"Host": f"{srv.host}:{srv.port}"},
                )
                self.assertIn(st_main_app, (403, 404), f"Main port must not serve /apps/, got {st_main_app}")

                # Separate apps port serves /apps/<app_id>/
                st_iso_app, _, _ = _raw_http(
                    srv.host,
                    int(apps_port),
                    "GET",
                    f"/apps/{app_id}/",
                    headers={"Host": f"{srv.host}:{apps_port}"},
                )
                self.assertEqual(st_iso_app, 200, f"Isolated apps port should serve app, got {st_iso_app}")

                # Real headless Chrome cross-origin token-theft attack test
                chrome = "/opt/google/chrome/chrome"
                if os.path.isfile(chrome):
                    # Inject a hostile test page served from the apps port via a temporary test server
                    # mimicking an app on apps_port trying to read main_port's sios-token via window.open / fetch
                    attack_html = f"""<!doctype html>
<html><body><div id="result">RUNNING</div><script>
(async () => {{
  let leaked = "";
  try {{
    const w = window.open("http://127.0.0.1:{srv.port}/");
    if (w) {{
      await new Promise(r => setTimeout(r, 400));
      try {{
        const m = w.document.querySelector('meta[name="sios-token"]');
        if (m) leaked += "WINOPEN:" + m.getAttribute("content");
      }} catch (e) {{
        leaked += "WINOPEN_BLOCKED:" + e.name;
      }}
      try {{ w.close(); }} catch (_e) {{}}
    }} else {{
      leaked += "WINOPEN_NULL";
    }}
  }} catch (e) {{
    leaked += "WINOPEN_ERR:" + e.name;
  }}
  try {{
    const r = await fetch("http://127.0.0.1:{srv.port}/");
    const t = await r.text();
    if (t.includes("sios-token")) leaked += "|FETCH_LEAKED:" + t.slice(0, 200);
  }} catch (e) {{
    leaked += "|FETCH_BLOCKED:" + e.name;
  }}
  document.getElementById("result").textContent = leaked;
}})();
</script></body></html>"""
                    # Write attack page to a temp file and serve from a local HTTP server on a separate port
                    from http.server import BaseHTTPRequestHandler, HTTPServer
                    import threading

                    class _AtkHandler(BaseHTTPRequestHandler):
                        def do_GET(self):
                            data = attack_html.encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                        def log_message(self, *a):
                            pass

                    atk_srv = HTTPServer(("127.0.0.1", 0), _AtkHandler)
                    atk_port = atk_srv.server_address[1]
                    t = threading.Thread(target=atk_srv.serve_forever, daemon=True)
                    t.start()
                    try:
                        proc = subprocess.run(
                            [
                                chrome,
                                "--headless=new",
                                "--no-sandbox",
                                "--disable-gpu",
                                "--virtual-time-budget=2000",
                                "--dump-dom",
                                f"http://127.0.0.1:{atk_port}/",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=20,
                            check=False,
                        )
                        import re
                        dom = proc.stdout
                        m_res = re.search(r'<div id="result">(.*?)</div>', dom, re.DOTALL)
                        self.assertIsNotNone(m_res, f"Missing result div in Chrome DOM: {dom[:400]}")
                        result_text = m_res.group(1)
                        self.assertNotIn(srv.session_token, result_text, "Cross-origin app MUST NOT read session token")
                        self.assertNotIn("FETCH_LEAKED", result_text)
                        self.assertIn("FETCH_BLOCKED", result_text)
                    finally:
                        atk_srv.shutdown()
                        atk_srv.server_close()
            finally:
                srv.stop()

    # ------------------------------------------------------------------ Item 7
    def test_07_sios_web_refuses_non_loopback_hosts(self) -> None:
        from sios.ui.web_shell import BreathShellServer

        for bad_host in ("0.0.0.0", "::", "192.168.1.5", "localhost"):
            with self.assertRaises(ValueError, msg=f"BreathShellServer must reject host={bad_host!r}"):
                BreathShellServer(host=bad_host, port=0)

        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-m", "sios", "web", "--host", "0.0.0.0", "--no-browser"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0, "sios web --host 0.0.0.0 must exit non-zero")

    # ------------------------------------------------------------------ Item 8
    def test_08_ci_workflow_at_github_workflows_test_yml_no_fallback(self) -> None:
        wf = REPO_ROOT / ".github" / "workflows" / "test.yml"
        self.assertTrue(wf.is_file(), ".github/workflows/test.yml must exist")
        self.assertFalse(
            (REPO_ROOT / "docs" / "ci-test.yml").exists(),
            "docs/ci-test.yml fallback must be removed",
        )
        audit23_src = (REPO_ROOT / "tests" / "test_audit2_3_attacks.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "docs/ci-test.yml",
            audit23_src,
            "test_audit2_3_attacks.py must not fall back to docs/ci-test.yml",
        )

    # ------------------------------------------------------------------ Item 9
    def test_09_perf_recovery_verify_detects_modified_protected_file_sha256(self) -> None:
        from sios.ui import perf_recovery_api

        self.assertTrue(
            hasattr(perf_recovery_api, "write_protected_core_manifest"),
            "perf_recovery_api must provide write_protected_core_manifest for SHA-256 verification",
        )

        with tempfile.TemporaryDirectory(prefix="sios-a4-sha-") as td:
            root = Path(td)
            from sios.protected import CORE_RELATIVE_PREFIXES

            for rel in CORE_RELATIVE_PREFIXES:
                target = root / rel.rstrip("/")
                if rel.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("VALUE = 1\n", encoding="utf-8")

            manifest = root / "protected_manifest.json"
            perf_recovery_api.write_protected_core_manifest(root=root, manifest_path=manifest)

            clean_res = perf_recovery_api.verify_protected_core(root=root, manifest_path=manifest)
            self.assertTrue(clean_res["healthy"], f"Clean manifest check should pass: {clean_res}")
            self.assertTrue(clean_res.get("hash_verified"))

            # Tamper with a protected file's contents while keeping the file present
            tampered = root / "src" / "sios" / "protected.py"
            tampered.write_text("VALUE = 'TAMPERED'\n", encoding="utf-8")

            bad_res = perf_recovery_api.verify_protected_core(root=root, manifest_path=manifest)
            self.assertFalse(
                bad_res["healthy"],
                f"Modifying a protected file's contents MUST fail integrity verification! Got: {bad_res}",
            )
            mismatches = bad_res.get("mismatches") or []
            self.assertTrue(
                any("protected.py" in str(m.get("path", "")) for m in mismatches),
                f"Expected protected.py in mismatches, got: {mismatches}",
            )


if __name__ == "__main__":
    unittest.main()
