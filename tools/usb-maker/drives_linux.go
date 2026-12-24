//go:build linux

package main

import (
	"encoding/json"
	"fmt"
	"os/exec"
	"strconv"
	"strings"
)

type lsblkOutput struct {
	Blockdevices []lsblkDev `json:"blockdevices"`
}

type lsblkDev struct {
	Name   string `json:"name"`
	Path   string `json:"path"`
	Model  string `json:"model"`
	Size   any    `json:"size"`
	Tran   string `json:"tran"`
	Rm     any    `json:"rm"`
	Type   string `json:"type"`
	Hotplg any    `json:"hotplug"`
}

func parseBoolish(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case float64:
		return x != 0
	case string:
		return x == "1" || strings.EqualFold(x, "true")
	default:
		return false
	}
}

func parseUint64ish(v any) uint64 {
	switch x := v.(type) {
	case float64:
		if x < 0 {
			return 0
		}
		return uint64(x)
	case string:
		n, _ := strconv.ParseUint(strings.TrimSpace(x), 10, 64)
		return n
	default:
		return 0
	}
}

func parseLsblkUSBDrives(raw []byte) ([]USBDrive, error) {
	var out lsblkOutput
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("parse lsblk JSON: %w", err)
	}
	var drives []USBDrive
	for _, dev := range out.Blockdevices {
		if dev.Type != "disk" {
			continue
		}
		isUSB := strings.EqualFold(strings.TrimSpace(dev.Tran), "usb")
		isRemovable := parseBoolish(dev.Rm) || parseBoolish(dev.Hotplg)
		if !isUSB || !isRemovable {
			continue
		}
		size := parseUint64ish(dev.Size)
		if size == 0 {
			continue
		}
		path := dev.Path
		if path == "" {
			path = "/dev/" + dev.Name
		}
		model := strings.TrimSpace(dev.Model)
		if model == "" {
			model = "USB Flash Drive"
		}
		drives = append(drives, USBDrive{
			Path:      path,
			Name:      dev.Name,
			Model:     model,
			SizeBytes: size,
			SizeHuman: formatBytes(size),
			Transport: "usb",
			Removable: true,
		})
	}
	return drives, nil
}

func ListUSBDrives() ([]USBDrive, error) {
	cmd := exec.Command("lsblk", "-b", "-J", "-d", "-o", "NAME,PATH,MODEL,SIZE,TRAN,RM,HOTPLUG,TYPE")
	out, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("lsblk failed: %w", err)
	}
	return parseLsblkUSBDrives(out)
}
