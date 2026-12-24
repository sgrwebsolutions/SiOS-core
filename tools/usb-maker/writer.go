package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"strings"
)

type WriteCallbacks struct {
	OnWriteProgress  func(done, total int64)
	OnVerifyProgress func(done, total int64)
}

// RawWriteAndVerify writes isoPath raw bytes to devicePath, fsyncs, and reads back
// the exact byte length to verify SHA-256 matches expectedSHA256.
func RawWriteAndVerify(isoPath, devicePath, expectedSHA256 string, cb WriteCallbacks) (string, error) {
	src, err := os.Open(isoPath)
	if err != nil {
		return "", fmt.Errorf("open ISO: %w", err)
	}
	defer src.Close()

	st, err := src.Stat()
	if err != nil {
		return "", fmt.Errorf("stat ISO: %w", err)
	}
	total := st.Size()
	if total <= 0 {
		return "", fmt.Errorf("ISO file is empty")
	}

	dst, err := os.OpenFile(devicePath, os.O_RDWR, 0)
	if err != nil {
		return "", fmt.Errorf("open target device %s for raw write: %w", devicePath, err)
	}

	writeHasher := sha256.New()
	buf := make([]byte, 4*1024*1024)
	var written int64
	for {
		n, rerr := src.Read(buf)
		if n > 0 {
			if _, werr := dst.Write(buf[:n]); werr != nil {
				dst.Close()
				return "", fmt.Errorf("raw write failed at %d/%d bytes: %w", written, total, werr)
			}
			writeHasher.Write(buf[:n])
			written += int64(n)
			if cb.OnWriteProgress != nil {
				cb.OnWriteProgress(written, total)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			dst.Close()
			return "", fmt.Errorf("read ISO failed: %w", rerr)
		}
	}

	if err := dst.Sync(); err != nil {
		dst.Close()
		return "", fmt.Errorf("fsync target device failed: %w", err)
	}
	if err := dst.Close(); err != nil {
		return "", fmt.Errorf("close target device failed: %w", err)
	}

	writtenSHA := hex.EncodeToString(writeHasher.Sum(nil))
	if expectedSHA256 != "" && !strings.EqualFold(writtenSHA, expectedSHA256) {
		return "", fmt.Errorf("ISO SHA-256 mismatch during write: expected %s, got %s", expectedSHA256, writtenSHA)
	}

	// Read-back verification from the target device
	verFile, err := os.Open(devicePath)
	if err != nil {
		return "", fmt.Errorf("re-open target device for read-back verify: %w", err)
	}
	defer verFile.Close()

	readHasher := sha256.New()
	var verified int64
	remaining := total
	for remaining > 0 {
		chunk := int64(len(buf))
		if chunk > remaining {
			chunk = remaining
		}
		n, rerr := io.ReadFull(verFile, buf[:chunk])
		if n > 0 {
			readHasher.Write(buf[:n])
			verified += int64(n)
			remaining -= int64(n)
			if cb.OnVerifyProgress != nil {
				cb.OnVerifyProgress(verified, total)
			}
		}
		if rerr != nil {
			return "", fmt.Errorf("read-back verify failed at %d/%d bytes: %w", verified, total, rerr)
		}
	}

	readBackSHA := hex.EncodeToString(readHasher.Sum(nil))
	if !strings.EqualFold(readBackSHA, writtenSHA) {
		return "", fmt.Errorf("USB read-back SHA-256 MISMATCH (corrupted write!): wrote %s, read back %s", writtenSHA, readBackSHA)
	}
	return readBackSHA, nil
}
