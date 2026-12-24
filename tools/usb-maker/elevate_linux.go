//go:build linux

package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
)

func IsElevated() bool {
	return os.Geteuid() == 0
}

func PrepareDeviceBeforeWrite(devicePath string) error {
	// Best-effort unmount any mounted partitions on the USB stick
	matches, _ := filepath.Glob(devicePath + "*")
	for _, m := range matches {
		if m == devicePath {
			continue
		}
		_ = exec.Command("umount", m).Run()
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
	if allowLoop {
		args = append(args, "--allow-loop")
	}
	if IsElevated() {
		cmd := exec.Command(exe, args...)
		cmd.Stdout = os.Stdout
		cmd.Stderr = os.Stderr
		return cmd.Run()
	}
	// Prefer pkexec on desktop Linux (one GUI password prompt), fall back to sudo
	var cmd *exec.Cmd
	if _, err := exec.LookPath("pkexec"); err == nil && os.Getenv("DISPLAY")+os.Getenv("WAYLAND_DISPLAY") != "" {
		cmd = exec.Command("pkexec", append([]string{exe}, args...)...)
	} else if _, err := exec.LookPath("sudo"); err == nil {
		cmd = exec.Command("sudo", append([]string{exe}, args...)...)
	} else {
		return fmt.Errorf("root privileges required to write %s (install pkexec or run with sudo)", devicePath)
	}
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	outErr := cmd.Run()
	if outErr != nil {
		return fmt.Errorf("elevated write failed (%s): %w", strings.Join(cmd.Args, " "), outErr)
	}
	return nil
}
