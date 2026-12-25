package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const DefaultGitHubRepo = "sgrwebsolutions/SiOS-core"

type ghRelease struct {
	TagName string    `json:"tag_name"`
	Name    string    `json:"name"`
	Assets  []ghAsset `json:"assets"`
}

type ghAsset struct {
	Name               string `json:"name"`
	Size               int64  `json:"size"`
	BrowserDownloadURL string `json:"browser_download_url"`
	URL                string `json:"url"`
}

type ReleaseInfo struct {
	TagName   string
	ISOName   string
	ISOURL    string
	ISOSize   int64
	SHA256URL string
	SigURL    string
}

func parseSHA256Text(text string) (string, error) {
	for _, line := range strings.Split(text, "\n") {
		fields := strings.Fields(strings.TrimSpace(line))
		if len(fields) == 0 {
			continue
		}
		cand := strings.ToLower(fields[0])
		if len(cand) == 64 {
			if _, err := hex.DecodeString(cand); err == nil {
				return cand, nil
			}
		}
	}
	return "", fmt.Errorf("no valid 64-char SHA-256 hex digest found")
}

func selectReleaseAssets(rel ghRelease) (*ReleaseInfo, error) {
	var isoAsset, shaAsset, sigAsset *ghAsset
	for i := range rel.Assets {
		a := &rel.Assets[i]
		lower := strings.ToLower(a.Name)
		if strings.HasSuffix(lower, ".iso") && isoAsset == nil {
			isoAsset = a
		}
		if strings.HasSuffix(lower, ".iso.sha256") || lower == "sha256sums" {
			shaAsset = a
		}
		if strings.HasSuffix(lower, ".iso.sig") || strings.HasSuffix(lower, ".iso.minisig") {
			sigAsset = a
		}
	}
	if isoAsset == nil {
		return nil, fmt.Errorf("release %s has no .iso asset", rel.TagName)
	}
	info := &ReleaseInfo{
		TagName: rel.TagName,
		ISOName: isoAsset.Name,
		ISOURL:  isoAsset.BrowserDownloadURL,
		ISOSize: isoAsset.Size,
	}
	if shaAsset != nil {
		info.SHA256URL = shaAsset.BrowserDownloadURL
	}
	if sigAsset != nil {
		info.SigURL = sigAsset.BrowserDownloadURL
	}
	return info, nil
}

func FetchLatestRelease(repo, token string) (*ReleaseInfo, error) {
	if repo == "" {
		repo = DefaultGitHubRepo
	}
	client := &http.Client{Timeout: 30 * time.Second}
	// Try /releases (includes prereleases) so private/early prereleases work too
	apiURL := fmt.Sprintf("https://api.github.com/repos/%s/releases?per_page=5", repo)
	req, err := http.NewRequest("GET", apiURL, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("User-Agent", "SiOS-USB-Maker/0.1")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("GitHub API request failed: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode == 404 {
		return nil, fmt.Errorf("GitHub releases not found for %s (if the repo is private, provide a token or choose a local ISO file)", repo)
	}
	if resp.StatusCode != 200 {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return nil, fmt.Errorf("GitHub API returned HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	var releases []ghRelease
	if err := json.NewDecoder(resp.Body).Decode(&releases); err != nil {
		return nil, fmt.Errorf("decode GitHub releases: %w", err)
	}
	for _, rel := range releases {
		if info, err := selectReleaseAssets(rel); err == nil {
			return info, nil
		}
	}
	return nil, fmt.Errorf("no release with a .iso asset found in %s", repo)
}

func DownloadFile(url, token, destPath string, onProgress func(done, total int64)) (string, error) {
	client := &http.Client{Timeout: 0}
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("User-Agent", "SiOS-USB-Maker/0.1")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", fmt.Errorf("download failed with HTTP %d for %s", resp.StatusCode, url)
	}
	if err := os.MkdirAll(filepath.Dir(destPath), 0o755); err != nil {
		return "", err
	}
	tmpPath := destPath + ".part"
	f, err := os.Create(tmpPath)
	if err != nil {
		return "", err
	}
	hasher := sha256.New()
	buf := make([]byte, 1024*1024)
	var done int64
	total := resp.ContentLength
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			if _, werr := f.Write(buf[:n]); werr != nil {
				f.Close()
				os.Remove(tmpPath)
				return "", werr
			}
			hasher.Write(buf[:n])
			done += int64(n)
			if onProgress != nil {
				onProgress(done, total)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			f.Close()
			os.Remove(tmpPath)
			return "", rerr
		}
	}
	if err := f.Close(); err != nil {
		os.Remove(tmpPath)
		return "", err
	}
	if err := os.Rename(tmpPath, destPath); err != nil {
		os.Remove(tmpPath)
		return "", err
	}
	return hex.EncodeToString(hasher.Sum(nil)), nil
}

func FetchSHA256FromURL(url, token string) (string, error) {
	client := &http.Client{Timeout: 30 * time.Second}
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("User-Agent", "SiOS-USB-Maker/0.1")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", fmt.Errorf("failed to fetch checksum (HTTP %d)", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if err != nil {
		return "", err
	}
	return parseSHA256Text(string(raw))
}

func ComputeFileSHA256(path string, onProgress func(done, total int64)) (string, int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", 0, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return "", 0, err
	}
	hasher := sha256.New()
	buf := make([]byte, 4*1024*1024)
	var done int64
	total := st.Size()
	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			hasher.Write(buf[:n])
			done += int64(n)
			if onProgress != nil {
				onProgress(done, total)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			return "", 0, rerr
		}
	}
	return hex.EncodeToString(hasher.Sum(nil)), total, nil
}
