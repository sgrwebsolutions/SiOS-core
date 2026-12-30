package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

func main() {
	listFlag := flag.Bool("list", false, "List detected removable USB drives and exit")
	jsonFlag := flag.Bool("json", false, "JSON output for --list")
	writeFlag := flag.Bool("write", false, "Write SiOS ISO to a USB drive in CLI mode")
	writeHelper := flag.Bool("write-helper", false, "Internal elevated write helper")
	deviceFlag := flag.String("device", "", "Target removable USB device path (e.g. /dev/sdb, /dev/rdisk2, PhysicalDrive1)")
	isoFlag := flag.String("iso", "", "Local path to SiOS .iso file")
	urlFlag := flag.String("url", "", "Direct URL to SiOS .iso file")
	repoFlag := flag.String("repo", DefaultGitHubRepo, "GitHub owner/repo for Releases")
	tokenFlag := flag.String("token", os.Getenv("GITHUB_TOKEN"), "Optional GitHub token (for private repo)")
	shaFlag := flag.String("sha256", "", "Expected SHA-256 hex digest of ISO")
	sigFlag := flag.String("sig", "", "Optional detached Ed25519 signature file (.sig) for ISO")
	allowUnsignedFlag := flag.Bool("allow-unsigned-dev", false, "Allow unsigned local development images (INSECURE — never use for releases)")
	pubKeyFlag := flag.String("pubkey", "", "Optional hex Ed25519 public key to verify --sig")
	verifyOnlyFlag := flag.Bool("verify-only", false, "Verify ISO hash/signature and exit without writing")
	yesFlag := flag.Bool("yes", false, "Skip interactive confirmation prompt in CLI mode")
	allowLoopFlag := flag.Bool("allow-loop", false, "Linux testing only: allow writing to /dev/loop* devices")
	noOpenFlag := flag.Bool("no-browser", false, "Do not auto-open browser in web UI mode")
	flag.Parse()
	AllowUnsignedDev = *allowUnsignedFlag
	if AllowUnsignedDev {
		_ = os.Setenv("SIOS_USB_ALLOW_UNSIGNED_DEV", "1")
	}

	if *verifyOnlyFlag {
		if *isoFlag == "" {
			fmt.Fprintln(os.Stderr, "--verify-only requires --iso <path>")
			os.Exit(2)
		}
		var actual string
		var err error
		if betaEnabled(*sigFlag, *pubKeyFlag) {
			actual, err = enforceBetaImage(*isoFlag, *shaFlag)
		} else {
			actual, err = VerifyImageBeforeWrite(*isoFlag, *shaFlag, *sigFlag, *pubKeyFlag)
		}
		if err != nil {
			fmt.Fprintf(os.Stderr, "VERIFY FAILED: %v\n", err)
			os.Exit(1)
		}
		fmt.Printf("VERIFY OK: sha256=%s\n", actual)
		return
	}

	if *listFlag {
		drives, err := ListUSBDrives()
		if err != nil {
			fmt.Fprintf(os.Stderr, "Error listing USB drives: %v\n", err)
			os.Exit(1)
		}
		if *jsonFlag {
			_ = json.NewEncoder(os.Stdout).Encode(drives)
			return
		}
		if len(drives) == 0 {
			fmt.Println("No removable USB drives detected.")
			return
		}
		for _, d := range drives {
			fmt.Printf("%s  %s  (%s)\n", d.Path, d.Model, d.SizeHuman)
		}
		return
	}

	if *writeHelper {
		betaQuietHelper = true
		if err := runWriteHelper(*isoFlag, *deviceFlag, *shaFlag, *allowLoopFlag); err != nil {
			fmt.Fprintf(os.Stderr, "Write helper failed: %v\n", err)
			os.Exit(1)
		}
		return
	}

	if *writeFlag {
		if err := runCLIWrite(*deviceFlag, *isoFlag, *urlFlag, *repoFlag, *tokenFlag, *shaFlag, *yesFlag, *allowLoopFlag, *sigFlag, *pubKeyFlag); err != nil {
			fmt.Fprintf(os.Stderr, "Error: %v\n", err)
			os.Exit(1)
		}
		return
	}

	// Default: friendly local web UI
	if err := runWebUI(*repoFlag, *isoFlag, *noOpenFlag); err != nil {
		fmt.Fprintf(os.Stderr, "Error starting UI: %v\n", err)
		os.Exit(1)
	}
}

func runWriteHelper(isoPath, devicePath, expectedSHA string, allowLoop bool) error {
	// Fail closed on unsigned images even when invoked directly as the elevated helper.
	if err := EnforceSignedImageBeforeWrite(isoPath, expectedSHA); err != nil {
		return err
	}
	drives, err := ListUSBDrives()
	if err != nil && !allowLoop {
		return err
	}
	if err := ValidateTargetDrive(devicePath, drives, allowLoop); err != nil {
		return err
	}
	if err := PrepareDeviceBeforeWrite(devicePath); err != nil {
		return err
	}
	var lastPct int = -1
	readBackSHA, err := RawWriteAndVerify(isoPath, devicePath, expectedSHA, WriteCallbacks{
		OnWriteProgress: func(done, total int64) {
			pct := int(float64(done) / float64(total) * 100)
			if pct >= lastPct+10 || done == total {
				fmt.Printf("  Writing: %d%% (%s / %s)\n", pct, formatBytes(uint64(done)), formatBytes(uint64(total)))
				lastPct = pct
			}
		},
		OnVerifyProgress: func(done, total int64) {
			if done == total {
				fmt.Printf("  Read-back verify: 100%% (%s)\n", formatBytes(uint64(total)))
			}
		},
	})
	if err != nil {
		return err
	}
	fmt.Printf("  Verified read-back SHA-256: %s\n", readBackSHA)
	return nil
}

func runCLIWrite(device, isoPath, urlStr, repo, token, expectedSHA string, yes, allowLoop bool, sigPath, pubKeyHex string) error {
	drives, err := ListUSBDrives()
	if err != nil && !allowLoop {
		return err
	}
	if err := ValidateTargetDrive(device, drives, allowLoop); err != nil {
		return err
	}

	expectedSHA = strings.ToLower(strings.TrimSpace(expectedSHA))
	if isoPath == "" && betaEnabled(sigPath, pubKeyHex) {
		var err error
		isoPath, expectedSHA, err = downloadBetaISO(repo, urlStr, expectedSHA, nil)
		if err != nil {
			return err
		}
	} else if isoPath == "" {
		cacheDir := filepath.Join(os.TempDir(), "sios-usb-maker")
		if urlStr != "" {
			isoPath = filepath.Join(cacheDir, "sios.iso")
			fmt.Printf("Downloading %s...\n", urlStr)
			gotSHA, err := DownloadFile(urlStr, token, isoPath, nil)
			if err != nil {
				return err
			}
			if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
				return fmt.Errorf("SHA-256 mismatch: expected %s, got %s", expectedSHA, gotSHA)
			}
			expectedSHA = gotSHA
		} else {
			fmt.Printf("Checking latest GitHub release on %s...\n", repo)
			rel, err := FetchLatestRelease(repo, token)
			if err != nil {
				return err
			}
			if rel.SHA256URL != "" && expectedSHA == "" {
				if sha, serr := FetchSHA256FromURL(rel.SHA256URL, token); serr == nil {
					expectedSHA = sha
				}
			}
			isoPath = filepath.Join(cacheDir, rel.ISOName)
			fmt.Printf("Downloading %s (%s)...\n", rel.ISOName, formatBytes(uint64(rel.ISOSize)))
			FetchDetachedSignature(rel.SigURL, token, isoPath)
			gotSHA, err := DownloadFile(rel.ISOURL, token, isoPath, nil)
			if err != nil {
				return err
			}
			if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
				return fmt.Errorf("SHA-256 mismatch: expected %s, got %s", expectedSHA, gotSHA)
			}
			expectedSHA = gotSHA
		}
	} else {
		if expectedSHA == "" {
			if raw, err := os.ReadFile(isoPath + ".sha256"); err == nil {
				if parsed, perr := parseSHA256Text(string(raw)); perr == nil {
					expectedSHA = parsed
				}
			}
		}
		fmt.Printf("Verifying local ISO %s...\n", isoPath)
		gotSHA, _, err := ComputeFileSHA256(isoPath, nil)
		if err != nil {
			return err
		}
		if expectedSHA != "" && !strings.EqualFold(gotSHA, expectedSHA) {
			return fmt.Errorf("local ISO SHA-256 mismatch: expected %s, got %s", expectedSHA, gotSHA)
		}
		expectedSHA = gotSHA
	}

	beta := betaEnabled(sigPath, pubKeyHex)
	if beta {
		if err := EnforceSignedImageWithKey(isoPath, expectedSHA, sigPath, pubKeyHex); err != nil {
			return err
		}
	}

	if !yes {
		fmt.Printf("About to ERASE %s and write %s (SHA-256 %s). Type YES to continue: ", device, isoPath, expectedSHA[:12])
		var ans string
		_, _ = fmt.Scanln(&ans)
		if ans != "YES" {
			return fmt.Errorf("cancelled by user")
		}
	}

	if !beta {
		if err := EnforceSignedImageWithKey(isoPath, "", sigPath, pubKeyHex); err != nil {
			return err
		}
	}

	fmt.Printf("Writing to %s and verifying read-back...\n", device)
	if err := RunElevatedWriteHelper(isoPath, device, expectedSHA, allowLoop); err != nil {
		return err
	}
	fmt.Println("Done! Plug it into any PC and restart.")
	return nil
}
