//go:build windows

package main

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
)

func IsElevated() bool {
	f, err := os.Open(`\\.\PHYSICALDRIVE0`)
	if err == nil {
		f.Close()
		return true
	}
	return false
}

func PrepareDeviceBeforeWrite(devicePath string) error {
	// Extract disk number from \.PhysicalDriveN and take partitions offline cleanly
	lower := strings.ToLower(devicePath)
	idx := strings.Index(lower, "physicaldrive")
	if idx >= 0 {
		num := devicePath[idx+len("physicaldrive"):]
		ps := fmt.Sprintf("Clear-Disk -Number %s -RemoveData -RemoveOEM -Confirm:$false -ErrorAction SilentlyContinue", num)
		_ = exec.Command("powershell", "-NoProfile", "-Command", ps).Run()
	}
	return nil
}

func RunElevatedWriteHelper(isoPath, devicePath, expectedSHA string, allowLoop bool) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	args := []string{
		"--write-helper",
		"--iso", isoPath,
		"--device", devicePath,
		"--sha256", expectedSHA,
	}
	if IsElevated() {
		cmd := exec.Command(exe, args...)
		cmd.Stdout = os.Stdout
		cmd.Stderr = os.Stderr
		return cmd.Run()
	}
	// One Windows UAC prompt via PowerShell Start-Process -Verb RunAs
	argStr := strings.Join(args, " ")
	ps := fmt.Sprintf("$p = Start-Process -FilePath '%s' -ArgumentList '%s' -Verb RunAs -Wait -PassThru; exit $p.ExitCode",
		strings.ReplaceAll(exe, "'", "''"),
		strings.ReplaceAll(argStr, "'", "''"),
	)
	cmd := exec.Command("powershell", "-NoProfile", "-Command", ps)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	return cmd.Run()
}
