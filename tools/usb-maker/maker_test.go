package main

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"testing"
)

func TestParseSHA256Text(t *testing.T) {
	want := "22ba6a008dc2ab520e087e43ba561744bd69c3a8763deec2b81fe6d8c3464ce5"
	got, err := parseSHA256Text(want + "  /workspace/sios-iso/sios-0.1.0-amd64.iso\n")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got != want {
		t.Fatalf("got %s, want %s", got, want)
	}
	if _, err := parseSHA256Text("not-a-hash"); err == nil {
		t.Fatal("expected error for invalid hash")
	}
}

func TestSelectReleaseAssets(t *testing.T) {
	rel := ghRelease{
		TagName: "v0.1.0-usb",
		Assets: []ghAsset{
			{Name: "sios-0.1.0-amd64.iso", Size: 830373888, BrowserDownloadURL: "https://example.com/sios.iso"},
			{Name: "sios-0.1.0-amd64.iso.sha256", Size: 107, BrowserDownloadURL: "https://example.com/sios.iso.sha256"},
		},
	}
	info, err := selectReleaseAssets(rel)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if info.ISOURL != "https://example.com/sios.iso" || info.SHA256URL != "https://example.com/sios.iso.sha256" {
		t.Fatalf("unexpected info: %+v", info)
	}
}

func TestValidateTargetDriveBlocksNonUSB(t *testing.T) {
	drives := []USBDrive{
		{Path: "/dev/sdb", Name: "sdb", Model: "SanDisk Ultra", SizeBytes: 16 << 30, Transport: "usb", Removable: true},
	}
	if err := ValidateTargetDrive("/dev/sda", drives, false); err == nil {
		t.Fatal("expected internal disk /dev/sda to be rejected")
	}
	if err := ValidateTargetDrive("/dev/nvme0n1", drives, false); err == nil {
		t.Fatal("expected NVMe disk to be rejected")
	}
	if err := ValidateTargetDrive("/dev/sdb", drives, false); err != nil {
		t.Fatalf("expected USB drive /dev/sdb to be allowed: %v", err)
	}
	if err := ValidateTargetDrive("/dev/loop0", drives, false); err == nil {
		t.Fatal("expected /dev/loop0 to be rejected without allowLoop")
	}
	if err := ValidateTargetDrive("/dev/loop0", drives, true); err != nil {
		t.Fatalf("expected /dev/loop0 to be allowed with allowLoop: %v", err)
	}
}

func TestParseLsblkFiltersInternalDisks(t *testing.T) {
	sample := []byte(`{
		"blockdevices": [
			{"name":"nvme0n1","path":"/dev/nvme0n1","model":"Samsung 990","size":1000000000000,"tran":"nvme","rm":false,"hotplug":false,"type":"disk"},
			{"name":"sda","path":"/dev/sda","model":"Internal SATA","size":500000000000,"tran":"sata","rm":false,"hotplug":false,"type":"disk"},
			{"name":"sdb","path":"/dev/sdb","model":"SanDisk Ultra","size":32000000000,"tran":"usb","rm":true,"hotplug":true,"type":"disk"},
			{"name":"loop0","path":"/dev/loop0","model":null,"size":104857600,"tran":null,"rm":false,"hotplug":false,"type":"loop"}
		]
	}`)
	drives, err := parseLsblkUSBDrives(sample)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(drives) != 1 || drives[0].Path != "/dev/sdb" {
		t.Fatalf("expected only /dev/sdb, got %+v", drives)
	}
}

func TestRawWriteAndVerify(t *testing.T) {
	tmp := t.TempDir()
	isoPath := filepath.Join(tmp, "test.iso")
	usbPath := filepath.Join(tmp, "fake-usb.img")

	payload := make([]byte, 6*1024*1024+12345) // > 4 MiB chunk size
	if _, err := rand.Read(payload); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(isoPath, payload, 0o644); err != nil {
		t.Fatal(err)
	}
	// Pre-allocate larger fake USB image
	if err := os.WriteFile(usbPath, make([]byte, 8*1024*1024), 0o644); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(payload)
	wantSHA := hex.EncodeToString(sum[:])

	gotSHA, err := RawWriteAndVerify(isoPath, usbPath, wantSHA, WriteCallbacks{})
	if err != nil {
		t.Fatalf("RawWriteAndVerify failed: %v", err)
	}
	if gotSHA != wantSHA {
		t.Fatalf("got %s, want %s", gotSHA, wantSHA)
	}

	// Wrong expected SHA must fail
	if _, err := RawWriteAndVerify(isoPath, usbPath, "0000000000000000000000000000000000000000000000000000000000000000", WriteCallbacks{}); err == nil {
		t.Fatal("expected checksum mismatch error")
	}
}
