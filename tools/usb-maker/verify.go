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

// VerifyImageBeforeWrite enforces both SHA-256 digest equality and (when sigPath
// or a pinned release key is present) Ed25519 detached signature verification.
// It refuses to allow writing on any mismatch.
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
	if sigPath != "" || effectivePub != "" {
		if sigPath == "" {
			return actualSHA, fmt.Errorf("refusing to write image: release key is pinned but no detached signature file was provided")
		}
		if effectivePub == "" {
			return actualSHA, fmt.Errorf("refusing to write image: signature provided but no trusted public key is configured")
		}
		rawSig, err := os.ReadFile(sigPath)
		if err != nil {
			return actualSHA, fmt.Errorf("read detached signature %s: %w", sigPath, err)
		}
		if err := VerifyImageSignature(actualSHA, string(rawSig), effectivePub); err != nil {
			return actualSHA, fmt.Errorf("refusing to write image: %w", err)
		}
	}
	return actualSHA, nil
}
