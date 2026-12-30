package main

import (
	"crypto/ed25519"
	"encoding/hex"
	"fmt"
	"os"
	"strings"
)

// ReleaseImagePubKeyHex stays empty until the launch key ceremony (ADR 0053).
// When set, USB Maker requires every downloaded image to carry a valid signature
// from this key (unless explicitly overridden for local dev testing via --pubkey).
var ReleaseImagePubKeyHex = ""

// VerifyImageSignature verifies a hex-encoded Ed25519 detached signature over
// the SHA-256 hex digest of an image (or raw file bytes).
func VerifyImageSignature(sha256Hex, sigHex, pubKeyHex string) error {
	pubBytes, err := hex.DecodeString(strings.TrimSpace(pubKeyHex))
	if err != nil || len(pubBytes) != ed25519.PublicKeySize {
		return fmt.Errorf("invalid Ed25519 public key (expected %d hex bytes)", ed25519.PublicKeySize)
	}
	sigBytes, err := hex.DecodeString(strings.TrimSpace(sigHex))
	if err != nil || len(sigBytes) != ed25519.SignatureSize {
		return fmt.Errorf("invalid Ed25519 signature (expected %d hex bytes)", ed25519.SignatureSize)
	}
	msg := []byte(strings.ToLower(strings.TrimSpace(sha256Hex)))
	if !ed25519.Verify(ed25519.PublicKey(pubBytes), msg, sigBytes) {
		return fmt.Errorf("signature verification failed: image may be tampered or signed by an untrusted key")
	}
	return nil
}

// AllowUnsignedDev must remain false in production. Only an explicit
// --allow-unsigned-dev flag enables unsigned local development images.
var AllowUnsignedDev = false

// VerifyImageBeforeWrite enforces both SHA-256 digest equality and Ed25519
// detached signature verification against a non-empty trusted signing key.
// It fails closed when no signing key is configured unless AllowUnsignedDev is true.
func VerifyImageBeforeWrite(imagePath, expectedSHA256, sigPath, pubKeyHex string) (string, error) {
	actualSHA, _, err := ComputeFileSHA256(imagePath, nil)
	if err != nil {
		return "", fmt.Errorf("compute image SHA-256: %w", err)
	}
	if expectedSHA256 != "" {
		want := strings.ToLower(strings.TrimSpace(expectedSHA256))
		if actualSHA != want {
			return actualSHA, fmt.Errorf("refusing to write tampered image: SHA-256 mismatch (got %s, want %s)", actualSHA, want)
		}
	}
	effectivePub := strings.TrimSpace(pubKeyHex)
	if effectivePub == "" {
		effectivePub = strings.TrimSpace(ReleaseImagePubKeyHex)
	}
	if effectivePub == "" {
		if !AllowUnsignedDev {
			return actualSHA, fmt.Errorf("refusing to write image: no release signing public key is configured (pass --pubkey or --allow-unsigned-dev for local dev)")
		}
		if sigPath == "" {
			return actualSHA, nil
		}
		return actualSHA, fmt.Errorf("refusing to write image: signature provided but no trusted public key is configured")
	}
	if sigPath == "" {
		return actualSHA, fmt.Errorf("refusing to write image: trusted signing key is required but no detached signature file was provided")
	}
	rawSig, err := os.ReadFile(sigPath)
	if err != nil {
		return actualSHA, fmt.Errorf("read detached signature %s: %w", sigPath, err)
	}
	if err := VerifyImageSignature(actualSHA, string(rawSig), effectivePub); err != nil {
		return actualSHA, fmt.Errorf("refusing to write image: %w", err)
	}
	return actualSHA, nil
}

// FindDetachedSignature returns the sidecar detached signature path for an ISO
// (<iso>.sig or <iso>.minisig) if one exists next to it, else "".
func FindDetachedSignature(isoPath string) string {
	for _, suffix := range []string{".sig", ".minisig"} {
		cand := isoPath + suffix
		if st, err := os.Stat(cand); err == nil && !st.IsDir() {
			return cand
		}
	}
	return ""
}

// EnforceSignedImageBeforeWrite is the single fail-closed gate used by every write
// path (CLI local ISO, CLI download, web UI, elevated write helper). It picks up a
// sidecar signature automatically. SIOS_USB_ALLOW_UNSIGNED_DEV=1 is honoured only so
// the explicit --allow-unsigned-dev opt-in survives process elevation.
func EnforceSignedImageBeforeWrite(isoPath, expectedSHA256 string) error {
	return EnforceSignedImageWithKey(isoPath, expectedSHA256, "", "")
}

// EnforceSignedImageWithKey is EnforceSignedImageBeforeWrite with optional explicit
// detached signature path and trusted public key (CLI --sig / --pubkey).
func EnforceSignedImageWithKey(isoPath, expectedSHA256, sigPath, pubKeyHex string) error {
	if os.Getenv("SIOS_USB_ALLOW_UNSIGNED_DEV") == "1" {
		AllowUnsignedDev = true
	}
	if betaEnabled(sigPath, pubKeyHex) {
		_, err := enforceBetaImage(isoPath, expectedSHA256)
		return err
	}
	if sigPath == "" {
		sigPath = FindDetachedSignature(isoPath)
	}
	_, err := VerifyImageBeforeWrite(isoPath, expectedSHA256, sigPath, pubKeyHex)
	return err
}

// FetchDetachedSignature downloads a release's detached signature next to the ISO
// so the fail-closed signature gate can verify it. Missing signatures are not an
// error here: the gate itself refuses unsigned images.
func FetchDetachedSignature(sigURL, token, isoPath string) {
	if strings.TrimSpace(sigURL) == "" {
		return
	}
	_, _ = DownloadFile(sigURL, token, isoPath+".sig", nil)
}
