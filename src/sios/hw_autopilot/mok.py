"""Per-device MOK (Machine Owner Key) management for Secure Boot DKMS/out-of-tree modules (ADR 0053).

SiOS boots with Debian's distro-signed shim + stock Debian signed kernel (never a custom kernel).
Only out-of-tree DKMS modules installed by hw_autopilot (e.g. NVIDIA) are signed locally with
a per-device MOK enrolled via a friendly one-time PIN flow.
"""

from __future__ import annotations

import os
import secrets
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


def default_mok_dir() -> Path:
    return Path(os.environ.get("SIOS_HOME", str(Path.home() / ".local" / "share" / "sios"))) / "mok"


@dataclass
class MokKeyPair:
    key_path: Path
    cert_pem_path: Path
    cert_der_path: Path
    fingerprint_sha256: str


@dataclass
class MokEnrollmentPlan:
    cert_der_path: Path
    one_time_pin: str
    command: list[str]
    user_steps: list[str]
    dry_run: bool = True


def ensure_device_mok(base_dir: Path | None = None, *, cn: str = "SiOS Per-Device MOK") -> MokKeyPair:
    """Generate (or reuse) a per-device RSA-2048 X.509 MOK for signing local DKMS modules."""
    d = (base_dir or default_mok_dir()).resolve()
    d.mkdir(parents=True, exist_ok=True)
    key_p = d / "sios-mok.key"
    pem_p = d / "sios-mok.pem"
    der_p = d / "sios-mok.der"

    if not (key_p.exists() and pem_p.exists() and der_p.exists()):
        subprocess.run(
            [
                "openssl", "req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "3650", "-sha256",
                "-keyout", str(key_p), "-out", str(pem_p),
                "-subj", f"/CN={cn}/O=SiOS Local Device",
                "-addext", "keyUsage=digitalSignature",
                "-addext", "extendedKeyUsage=codeSigning",
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.chmod(key_p, 0o600)
        subprocess.run(
            ["openssl", "x509", "-in", str(pem_p), "-outform", "DER", "-out", str(der_p)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    fp = subprocess.check_output(
        ["openssl", "x509", "-in", str(pem_p), "-noout", "-fingerprint", "-sha256"],
        text=True,
    ).strip().split("=")[-1]
    return MokKeyPair(key_path=key_p, cert_pem_path=pem_p, cert_der_path=der_p, fingerprint_sha256=fp)


def prepare_mok_enrollment(mok: MokKeyPair, *, dry_run: bool = True) -> MokEnrollmentPlan:
    """Create the friendly one-time PIN enrollment plan for mokutil."""
    pin = f"{secrets.randbelow(90000000) + 10000000}"
    cmd = ["mokutil", "--import", str(mok.cert_der_path)]
    steps = [
        "SiOS created a private Secure Boot key on this PC for your hardware driver.",
        f"1. Confirm enrollment using this one-time PIN: {pin}",
        "2. Reboot once. On the blue MOK Manager screen, choose: Enroll MOK -> Continue -> Yes.",
        f"3. Enter PIN {pin} when prompted, then select Reboot.",
        "After that, SiOS signs future driver updates automatically with this key.",
    ]
    return MokEnrollmentPlan(cert_der_path=mok.cert_der_path, one_time_pin=pin, command=cmd, user_steps=steps, dry_run=dry_run)


def sign_module_cms(module_path: Path, mok: MokKeyPair, *, out_sig_path: Path | None = None) -> tuple[Path, str]:
    """Sign a kernel module (via sign-file/kmodsign if installed, else OpenSSL CMS detached signature)."""
    sign_file = shutil.which("kmodsign") or shutil.which("sign-file")
    sig_path = out_sig_path or module_path.with_suffix(module_path.suffix + ".p7s")
    if sign_file and module_path.suffix == ".ko":
        subprocess.run(
            [sign_file, "sha256", str(mok.key_path), str(mok.cert_der_path), str(module_path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return module_path, Path(sign_file).name
    subprocess.run(
        [
            "openssl", "cms", "-sign", "-binary", "-noattr",
            "-in", str(module_path), "-signer", str(mok.cert_pem_path),
            "-inkey", str(mok.key_path), "-outform", "DER", "-out", str(sig_path),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return sig_path, "openssl-cms"


_KMOD_SIG_MAGIC = b"~Module signature appended~\n"
_KMOD_SIG_STRUCT = struct.Struct(">BBBBBxxxI")


def _extract_kmod_appended_cms(module_path: Path) -> tuple[bytes, bytes] | None:
    """Extract (signed_content, cms_der) from a kmodsign/sign-file appended .ko signature."""
    raw = module_path.read_bytes()
    magic_len = len(_KMOD_SIG_MAGIC)
    hdr_len = _KMOD_SIG_STRUCT.size
    if not raw.endswith(_KMOD_SIG_MAGIC) or len(raw) <= magic_len + hdr_len:
        return None
    hdr_start = len(raw) - magic_len - hdr_len
    _algo, _hash, _id_type, _signer_len, _key_id_len, sig_len = _KMOD_SIG_STRUCT.unpack(
        raw[hdr_start : hdr_start + hdr_len]
    )
    if sig_len <= 0 or sig_len >= hdr_start:
        return None
    sig_start = hdr_start - sig_len
    return raw[:sig_start], raw[sig_start:hdr_start]


def _openssl_cms_verify(content_path: Path, sig_path: Path, mok: MokKeyPair) -> tuple[bool, str]:
    proc = subprocess.run(
        [
            "openssl", "cms", "-verify", "-binary", "-inform", "DER",
            "-in", str(sig_path), "-content", str(content_path),
            "-certfile", str(mok.cert_pem_path), "-CAfile", str(mok.cert_pem_path),
            "-purpose", "any", "-out", os.devnull,
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode == 0:
        return True, f"Verified against per-device MOK ({mok.fingerprint_sha256[:23]}...)"
    err = proc.stderr.strip() or "signature mismatch"
    return False, f"MOK verification failed: {err}"


def verify_module_cms(module_path: Path, sig_path: Path, mok: MokKeyPair) -> tuple[bool, str]:
    """Verify a CMS-signed module (detached .p7s or kmodsign/sign-file appended trailer) against the per-device MOK."""
    if sig_path.resolve() == module_path.resolve():
        extracted = _extract_kmod_appended_cms(module_path)
        if extracted is None:
            return False, "MOK verification failed: missing or malformed appended kernel module signature"
        content_bytes, sig_der = extracted
        with tempfile.TemporaryDirectory(prefix="sios-mok-verify-") as td:
            c_path = Path(td) / "module.bin"
            s_path = Path(td) / "module.p7s"
            c_path.write_bytes(content_bytes)
            s_path.write_bytes(sig_der)
            return _openssl_cms_verify(c_path, s_path, mok)
    return _openssl_cms_verify(module_path, sig_path, mok)


def verify_efi_binary(efi_path: Path, cert_pem_path: Path) -> tuple[bool, str]:
    """Verify a PE/EFI binary with sbverify if available."""
    sbv = shutil.which("sbverify")
    if not sbv:
        return False, "sbverify not installed"
    proc = subprocess.run(
        [sbv, "--cert", str(cert_pem_path), str(efi_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if proc.returncode == 0:
        return True, "sbverify: EFI signature valid"
    return False, f"sbverify failed: {(proc.stderr or proc.stdout).strip()}"
