//go:build darwin

package main

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
)

func IsElevated() bool {
	return os.Geteuid() == 0
}

func PrepareDeviceBeforeWrite(devicePath string) error {
	diskDev := strings.Replace(devicePath, "/dev/rdisk", "/dev/disk", 1)
	_ = exec.Command("diskutil", "unmountDisk", diskDev).Run()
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
	// One macOS Administrator Privileges prompt (Touch ID or password)
	quoted := []string{shellQuote(exe)}
	for _, a := range args {
		quoted = append(quoted, shellQuote(a))
	}
	script := fmt.Sprintf("do shell script %q with administrator privileges", strings.Join(quoted, " "))
	cmd := exec.Command("osascript", "-e", script)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	return cmd.Run()
}

func shellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}
