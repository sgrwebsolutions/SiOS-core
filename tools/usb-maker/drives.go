package main

import (
	"fmt"
	"strings"
)

// USBDrive represents a removable USB storage device safe to write to.
type USBDrive struct {
	Path      string `json:"path"`
	Name      string `json:"name"`
	Model     string `json:"model"`
	SizeBytes uint64 `json:"size_bytes"`
	SizeHuman string `json:"size_human"`
	Transport string `json:"transport"`
	Removable bool   `json:"removable"`
}

func formatBytes(b uint64) string {
	const unit = 1024
	if b < unit {
		return fmt.Sprintf("%d B", b)
	}
	div, exp := uint64(unit), 0
	for n := b / unit; n >= unit; n /= unit {
		div *= unit
		exp++
	}
	return fmt.Sprintf("%.1f %ciB", float64(b)/float64(div), "KMGTPE"[exp])
}

// ValidateTargetDrive ensures target is an enumerated removable USB drive
// (or a /dev/loop* device when allowLoop is explicitly enabled for Linux testing).
func ValidateTargetDrive(target string, drives []USBDrive, allowLoop bool) error {
	if target == "" {
		return fmt.Errorf("no target drive specified")
	}
	if allowLoop && strings.HasPrefix(target, "/dev/loop") {
		return nil
	}
	for _, d := range drives {
		if d.Path == target {
			return nil
		}
	}
	return fmt.Errorf("refusing to write to %q: not in detected removable USB drives list", target)
}
