//go:build darwin

package main

import (
	"bufio"
	"bytes"
	"fmt"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
)

var darwinDiskRe = regexp.MustCompile(`^(/dev/disk\d+)\s+\(external, physical\)`)

func ListUSBDrives() ([]USBDrive, error) {
	out, err := exec.Command("diskutil", "list", "external", "physical").Output()
	if err != nil {
		return nil, fmt.Errorf("diskutil list failed: %w", err)
	}
	var drives []USBDrive
	sc := bufio.NewScanner(bytes.NewReader(out))
	for sc.Scan() {
		m := darwinDiskRe.FindStringSubmatch(strings.TrimSpace(sc.Text()))
		if m == nil {
			continue
		}
		devPath := m[1]
		infoOut, err := exec.Command("diskutil", "info", devPath).Output()
		if err != nil {
			continue
		}
		info := string(infoOut)
		if !strings.Contains(strings.ToLower(info), "usb") {
			continue
		}
		model := extractDarwinField(info, "Device / Media Name:")
		if model == "" {
			model = "USB Flash Drive"
		}
		size := extractDarwinSizeBytes(info)
		// Prefer raw device /dev/rdiskN for fast raw writes
		rawPath := strings.Replace(devPath, "/dev/disk", "/dev/rdisk", 1)
		drives = append(drives, USBDrive{
			Path:      rawPath,
			Name:      strings.TrimPrefix(devPath, "/dev/"),
			Model:     model,
			SizeBytes: size,
			SizeHuman: formatBytes(size),
			Transport: "usb",
			Removable: true,
		})
	}
	return drives, nil
}

func extractDarwinField(info, prefix string) string {
	for _, line := range strings.Split(info, "\n") {
		if strings.Contains(line, prefix) {
			parts := strings.SplitN(line, prefix, 2)
			if len(parts) == 2 {
				return strings.TrimSpace(parts[1])
			}
		}
	}
	return ""
}

var darwinBytesRe = regexp.MustCompile(`\((\d+)\s+Bytes\)`)

func extractDarwinSizeBytes(info string) uint64 {
	m := darwinBytesRe.FindStringSubmatch(info)
	if m == nil {
		return 0
	}
	n, _ := strconv.ParseUint(m[1], 10, 64)
	return n
}
