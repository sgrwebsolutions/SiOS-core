"""Frozen v2 benchmark for Upgrade 126 (ADR 0199): optional Wine add-on pack.

Frozen BEFORE implementing the add-on pack design (the owner decided not to ship
Wine inside the ISO). Uses fakes, temporary directories and a local HTTP server.
The v1 bench (first_windows_app_bench_u126.py) stays frozen; its ISO-shipping
cases are expected to fail under the add-on design.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def _reading(**kw: object) -> object:
    from sios.comfort.sensors import Reading

    base = dict(cores=8, mem_total_mb=16384, mem_available_mb=12000, user_active=False,
                idle_seconds=300.0, on_battery=False)
    base.update(kw)
    return Reading(**base)  # type: ignore[arg-type]


def _ap():  # type: ignore[no-untyped-def]
    from sios.opener import addon_packs

    return addon_packs


class _Server:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.hits: list[str] = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.hits.append(self.path)
                name = self.path.rsplit("/", 1)[-1]
                data = outer.files.get(name)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a: object) -> None:
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/releases/download/v0.2.3-beta"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()


def _pack_files(payload: bytes = b"wine-pack-bytes" * 1000, corrupt_manifest: bool = False) -> dict[str, bytes]:
    digest = hashlib.sha256(payload).hexdigest()
    if corrupt_manifest:
        digest = "0" * 64
    manifest = {"schema": 1, "version": "0.2.3", "packs": [
        {"name": "wine-support", "file": "sios-addon-wine-support.tar", "sha256": digest, "size": len(payload)}]}
    return {"sios-addons.json": json.dumps(manifest).encode(), "sios-addon-wine-support.tar": payload}


def _case_iso_lean_no_wine(td: Path) -> tuple[bool, str]:
    txt = (ROOT / "scripts" / "build_iso.sh").read_text(encoding="utf-8")
    bad = "wine-base" in txt or "install -y -qq --no-install-recommends wine" in txt
    return (not bad), "ISO embeds Wine" if bad else "ISO does not embed Wine"


def _case_addon_build_script_exists(td: Path) -> tuple[bool, str]:
    p = ROOT / "scripts" / "build_addon_packs.sh"
    if not p.is_file():
        return False, "scripts/build_addon_packs.sh missing"
    txt = p.read_text(encoding="utf-8")
    ok = "sha256" in txt.lower() and "SHA256SUMS" in txt and "wine32" in txt
    return ok, "addon build script present" if ok else "addon build script lacks sha256/SHA256SUMS/wine32"


def _case_manifest_lists_pack_with_sha256(td: Path) -> tuple[bool, str]:
    ap = _ap()
    files = _pack_files()
    m = ap.parse_addon_manifest(files["sios-addons.json"])
    pack = ap.find_pack(m, "wine-support")
    ok = bool(pack) and pack["sha256"] == hashlib.sha256(files["sios-addon-wine-support.tar"]).hexdigest()
    return ok, f"pack={pack}"


def _case_download_verifies_sha256(td: Path) -> tuple[bool, str]:
    ap = _ap()
    srv = _Server(_pack_files())
    try:
        res = ap.fetch_pack("wine-support", base_url=srv.url, dest_dir=td / "dl")
    finally:
        srv.close()
    ok = bool(res.get("ok")) and Path(res.get("path", "/nonexistent")).is_file()
    return ok, f"res={res}"


def _case_download_bad_sha256_fails_closed(td: Path) -> tuple[bool, str]:
    ap = _ap()
    srv = _Server(_pack_files(corrupt_manifest=True))
    try:
        res = ap.fetch_pack("wine-support", base_url=srv.url, dest_dir=td / "dl")
    finally:
        srv.close()
    left = list((td / "dl").glob("*")) if (td / "dl").exists() else []
    ok = (not res.get("ok")) and not any(p.name == "sios-addon-wine-support.tar" for p in left)
    return ok, f"res={res} left={[p.name for p in left]}"


def _allowed_kwargs() -> dict[str, object]:
    return dict(connected=lambda: True, online=lambda: True, permission=lambda: True,
                reading=_reading(), mode="balanced", installed=lambda: False)


def _case_background_allowed_when_connected_online_consented(td: Path) -> tuple[bool, str]:
    ap = _ap()
    ok, why = ap.should_fetch_addon(td, **_allowed_kwargs())
    return bool(ok), why


def _case_background_blocked_local_mode(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["connected"] = lambda: False
    ok, why = ap.should_fetch_addon(td, **kw)
    return (not ok) and "local" in why.lower(), why


def _case_background_blocked_offline(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["online"] = lambda: False
    ok, why = ap.should_fetch_addon(td, **kw)
    return (not ok) and "offline" in why.lower(), why


def _case_background_blocked_permission_off(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["permission"] = lambda: False
    ok, why = ap.should_fetch_addon(td, **kw)
    return (not ok) and ("turned off" in why.lower() or "permission" in why.lower()), why


def _case_background_blocked_weak_active(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["reading"] = _reading(cores=2, mem_total_mb=2048, user_active=True, idle_seconds=1.0)
    ok, why = ap.should_fetch_addon(td, **kw)
    return not ok, why


def _case_background_blocked_low_battery(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["reading"] = _reading(on_battery=True, battery_percent=10.0)
    ok, why = ap.should_fetch_addon(td, **kw)
    return (not ok) and "battery" in why.lower(), why


def _case_background_skipped_when_installed(td: Path) -> tuple[bool, str]:
    ap = _ap()
    kw = _allowed_kwargs()
    kw["installed"] = lambda: True
    ok, why = ap.should_fetch_addon(td, **kw)
    return not ok, why


def _case_status_progress_message(td: Path) -> tuple[bool, str]:
    from sios.opener import wine_ready as wr

    wr.write_windows_support_state(td, phase="downloading", percent=60)
    st = wr.windows_support_status(td, wine_present=lambda: False, permission=lambda: True)
    msg = str(st.get("message", ""))
    return ("Getting Windows app support ready" in msg and "60%" in msg), f"message={msg!r}"


def _case_exe_offline_explains_fetch_later(td: Path) -> tuple[bool, str]:
    ap = _ap()
    msg = ap.addon_unavailable_message(reason="offline")
    low = msg.lower()
    return ("offline" in low and "later" in low and "nothing was" in low), msg


def _case_exe_local_mode_explains(td: Path) -> tuple[bool, str]:
    ap = _ap()
    msg = ap.addon_unavailable_message(reason="local_mode")
    low = msg.lower()
    return ("local mode" in low and "nothing was" in low), msg


def _case_open_joins_background_fetch(td: Path) -> tuple[bool, str]:
    src = (ROOT / "src" / "sios" / "opener" / "resolve.py").read_text(encoding="utf-8")
    ok = "join_windows_support" in src and "addon" in src
    return ok, "resolve joins add-on preparation" if ok else "resolve.py does not join add-on preparation"


def _case_session_starts_addon_fetch(td: Path) -> tuple[bool, str]:
    txt = (ROOT / "src" / "sios" / "ui" / "session.py").read_text(encoding="utf-8")
    return ("windows_support" in txt), "session hook present" if "windows_support" in txt else "no session hook"


def _case_status_in_control_center_no_eager(td: Path) -> tuple[bool, str]:
    js = (ROOT / "src" / "sios" / "ui" / "web" / "control_center.js").read_text(encoding="utf-8")
    ok = "cc-windows-support-status" in js and "innerHTML" not in js
    return ok, "status element present, textContent only" if ok else "status missing or innerHTML used"


CASES = [
    ("iso_lean_no_wine", _case_iso_lean_no_wine),
    ("addon_build_script_exists", _case_addon_build_script_exists),
    ("manifest_lists_pack_with_sha256", _case_manifest_lists_pack_with_sha256),
    ("download_verifies_sha256", _case_download_verifies_sha256),
    ("download_bad_sha256_fails_closed", _case_download_bad_sha256_fails_closed),
    ("background_allowed_when_connected_online_consented", _case_background_allowed_when_connected_online_consented),
    ("background_blocked_local_mode", _case_background_blocked_local_mode),
    ("background_blocked_offline", _case_background_blocked_offline),
    ("background_blocked_permission_off", _case_background_blocked_permission_off),
    ("background_blocked_weak_active", _case_background_blocked_weak_active),
    ("background_blocked_low_battery", _case_background_blocked_low_battery),
    ("background_skipped_when_installed", _case_background_skipped_when_installed),
    ("status_progress_message", _case_status_progress_message),
    ("exe_offline_explains_fetch_later", _case_exe_offline_explains_fetch_later),
    ("exe_local_mode_explains", _case_exe_local_mode_explains),
    ("open_joins_background_fetch", _case_open_joins_background_fetch),
    ("session_starts_addon_fetch", _case_session_starts_addon_fetch),
    ("status_in_control_center_no_eager", _case_status_in_control_center_no_eager),
]


def main() -> int:
    results = []
    passed = 0
    for name, fn in CASES:
        with tempfile.TemporaryDirectory(prefix="u126v2-") as d:
            try:
                ok, detail = fn(Path(d))
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"{type(exc).__name__}: {exc}"
        passed += int(bool(ok))
        results.append({"case": name, "ok": bool(ok), "detail": str(detail)[:300]})
    print(json.dumps({"bench": "addon_pack_bench_u126_v2", "passed": passed, "total": len(CASES), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
