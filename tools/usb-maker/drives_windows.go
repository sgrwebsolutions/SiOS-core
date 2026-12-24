//go:build windows

package main

import (
	"encoding/json"
	"fmt"
	"os/exec"
	"strings"
)

type psDisk struct {
	Number       int    `json:"Number"`
	FriendlyName string `json:"FriendlyName"`
	Size         uint64 `json:"Size"`
	BusType      string `json:"BusType"`
}

func ListUSBDrives() ([]USBDrive, error) {
	psCmd := "Get-Disk | Where-Object { $_.BusType -eq 'USB' -and $_.Size -gt 0 } | Select-Object Number,FriendlyName,Size,BusType | ConvertTo-Json -Compress"
	out, err := exec.Command("powershell", "-NoProfile", "-Command", psCmd).Output()
	if err != nil {
		return nil, fmt.Errorf("powershell Get-Disk failed: %w", err)
	}
	trimmed := strings.TrimSpace(string(out))
	if trimmed == "" || trimmed == "null" {
		return nil, nil
	}
	var disks []psDisk
	if strings.HasPrefix(trimmed, "[") {
		if err := json.Unmarshal([]byte(trimmed), &disks); err != nil {
			return nil, fmt.Errorf("parse Get-Disk JSON: %w", err)
		}
	} else {
		var single psDisk
		if err := json.Unmarshal([]byte(trimmed), &single); err != nil {
			return nil, fmt.Errorf("parse Get-Disk JSON: %w", err)
		}
		disks = []psDisk{single}
	}
	var drives []USBDrive
	for _, d := range disks {
		path := fmt.Sprintf(`\\.\PhysicalDrive%d`, d.Number)
		model := strings.TrimSpace(d.FriendlyName)
		if model == "" {
			model = "USB Flash Drive"
		}
		drives = append(drives, USBDrive{
			Path:      path,
			Name:      fmt.Sprintf("PhysicalDrive%d", d.Number),
			Model:     model,
			SizeBytes: d.Size,
			SizeHuman: formatBytes(d.Size),
			Transport: "usb",
			Removable: true,
		})
	}
	return drives, nil
}
