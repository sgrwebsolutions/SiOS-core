"""Unit tests for Code Signing, MOK, SLSA Provenance, Reproducible Builds, and Key Ceremony (ADR 0053)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from sios.ants.signing import Signer
from sios.cli import build_parser
from sios.hw_autopilot.mok import ensure_device_mok, prepare_mok_enrollment, sign_module_cms, verify_module_cms
from sios.trust import (
    build_provenance,
    compare_reproducible_builds,
    run_key_ceremony_dry_run,
    sha256_file,
    sign_provenance,
    verify_artifact,
    verify_provenance,
)


class TestCodeSigningPipeline(unittest.TestCase):
    def test_01_per_device_mok_sign_verify_and_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mok = ensure_device_mok(base / "mok")
            self.assertTrue(mok.key_path.exists() and mok.cert_der_path.exists())
            plan = prepare_mok_enrollment(mok, dry_run=True)
            self.assertEqual(len(plan.one_time_pin), 8)

            mod = base / "nvidia-dummy.ko"
            mod.write_bytes(b"ELF_DUMMY_KERNEL_MODULE_v1")
            sig_p, _tool = sign_module_cms(mod, mok)
            self.assertTrue(sig_p.exists())
            ok, msg = verify_module_cms(mod, sig_p, mok)
            self.assertTrue(ok, msg)

            mod.write_bytes(b"ELF_TAMPERED_KERNEL_MODULE")
            ok2, _ = verify_module_cms(mod, sig_p, mok)
            self.assertFalse(ok2)

            # Also verify Linux kmodsign/sign-file appended-trailer format explicitly
            import struct
            mod_inline = base / "nvidia-inline.ko"
            payload = b"ELF_INLINE_KERNEL_MODULE_v1"
            mod_inline.write_bytes(payload)
            detached_sig = base / "nvidia-inline.p7s"
            import subprocess
            subprocess.run(
                [
                    "openssl", "cms", "-sign", "-binary", "-noattr",
                    "-in", str(mod_inline), "-signer", str(mok.cert_pem_path),
                    "-inkey", str(mok.key_path), "-outform", "DER", "-out", str(detached_sig),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            cms_der = detached_sig.read_bytes()
            trailer = struct.pack(">BBBBBxxxI", 0, 0, 2, 0, 0, len(cms_der)) + b"~Module signature appended~\n"
            mod_inline.write_bytes(payload + cms_der + trailer)
            ok_in, msg_in = verify_module_cms(mod_inline, mod_inline, mok)
            self.assertTrue(ok_in, msg_in)
            mod_inline.write_bytes(b"ELF_TAMPERED_INLINE_MOD_v1!" + cms_der + trailer)
            ok_in_tamper, _ = verify_module_cms(mod_inline, mod_inline, mok)
            self.assertFalse(ok_in_tamper)

    def test_02_slsa_provenance_and_reproducible_compare(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            a = base / "build_a.bin"
            b = base / "build_b.bin"
            a.write_bytes(b"deterministic SiOS payload")
            b.write_bytes(b"deterministic SiOS payload")
            self.assertTrue(compare_reproducible_builds(a, b).reproducible)

            signer = Signer.generate()
            stmt = build_provenance(a, source_commit="deadbeef")
            env = sign_provenance(stmt, signer)
            ok, msg = verify_provenance(env, artifact_path=a, trusted_pubkeys_hex={signer.public})
            self.assertTrue(ok, msg)

            a.write_bytes(b"tampered SiOS payload")
            ok_bad, _ = verify_provenance(env, artifact_path=a, trusted_pubkeys_hex={signer.public})
            self.assertFalse(ok_bad)
            self.assertFalse(compare_reproducible_builds(a, b).reproducible)

    def test_03_sios_trust_verify_cli_and_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            img = base / "sios-test.iso"
            img.write_bytes(b"SiOS genuine ISO bytes")
            signer = Signer.generate()
            sig = base / "sios-test.iso.sig"
            sig.write_text(signer.sign(sha256_file(img).encode("utf-8")), encoding="utf-8")

            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["trust", "verify", str(img), "--sig", str(sig), "--pubkey", signer.public, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            img.write_bytes(b"SiOS EVIL ISO bytes")
            rep = verify_artifact(img, sig_path=sig, pubkey_hex=signer.public)
            self.assertFalse(rep.ok)

    def test_04_key_ceremony_dry_run_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = build_parser()
            buf = io.StringIO()
            ns = p.parse_args(["release", "ceremony", "--dry-run", "--out", td, "--json"])
            with redirect_stdout(buf):
                rc = ns.func(ns)
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data["ok"])
            self.assertTrue(data["rotation_verified"])
            self.assertTrue(data["revocation_drill_blocked_revoked_key"])
            self.assertTrue(data["provenance_verified"])


if __name__ == "__main__":
    unittest.main()
