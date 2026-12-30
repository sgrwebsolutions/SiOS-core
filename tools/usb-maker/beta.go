package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	betaNotice       = "Beta build — checked against the official release checksum (not yet signed)"
	officialWeb      = "https://github.com/" + DefaultGitHubRepo
	officialAPI      = "https://api.github.com/repos/" + DefaultGitHubRepo + "/releases?per_page=100"
	officialDownload = officialWeb + "/releases/download/"
)

var (
	betaTagRE                         = regexp.MustCompile(`^v?([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})-beta(?:[.-]?([0-9]{1,9}))?$`)
	betaNameRE                        = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._+-]*$`)
	sha256HexRE                       = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
	betaTransport   http.RoundTripper = http.DefaultTransport
	betaQuietHelper                   = false
)

func betaEnabled(sigPath, pubKey string) bool {
	if AllowUnsignedDev || os.Getenv("SIOS_USB_ALLOW_UNSIGNED_DEV") == "1" {
		// The existing gate still requires a signature whenever a release key is configured.
		return false
	}
	return strings.TrimSpace(ReleaseImagePubKeyHex) == "" &&
		strings.TrimSpace(sigPath) == "" && strings.TrimSpace(pubKey) == ""
}
func secureGitHubURL(raw string) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return nil, fmt.Errorf("invalid download URL")
	}
	if u.Scheme != "https" || u.User != nil || u.Opaque != "" || u.Fragment != "" || u.Port() != "" {
		return nil, fmt.Errorf("refusing non-official download: only HTTPS downloads from %s/releases are allowed", officialWeb)
	}
	return u, nil
}

func officialBetaURL(tag, name string) string {
	return officialDownload + tag + "/" + name
}

// parseOfficialBetaISO accepts only an ISO download in an official SiOS beta release.
func parseOfficialBetaISO(raw string) (string, string, error) {
	fail := fmt.Errorf("refusing non-official ISO URL: use an ISO from %s/releases", officialWeb)
	u, err := secureGitHubURL(raw)
	if err != nil {
		return "", "", fail
	}
	if u.Host != "github.com" || u.RawQuery != "" || u.ForceQuery || u.RawPath != "" {
		return "", "", fail
	}
	if !strings.HasPrefix(raw, officialDownload) {
		return "", "", fail
	}
	parts := strings.Split(strings.TrimPrefix(raw, officialDownload), "/")
	if len(parts) != 2 || !betaTagRE.MatchString(parts[0]) || !betaNameRE.MatchString(parts[1]) ||
		!strings.HasSuffix(strings.ToLower(parts[1]), ".iso") {
		return "", "", fail
	}
	return parts[0], parts[1], nil
}

func allowedBetaRedirect(u *url.URL) bool {
	if u.Scheme != "https" || u.User != nil || u.Opaque != "" {
		return false
	}
	switch u.Host {
	case "github.com":
		return strings.HasPrefix(u.Path, "/"+DefaultGitHubRepo+"/") && u.RawPath == "" && !strings.Contains(u.Path, "..")
	case "release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com":
		return true
	}
	return false
}

type betaHTTPError struct {
	status int
	url    string
}

func (e *betaHTTPError) Error() string {
	return fmt.Sprintf("official release request failed (HTTP %d) for %s", e.status, e.url)
}

func betaGet(raw string, download bool, allowFeed bool) (*http.Response, error) {
	u, err := secureGitHubURL(raw)
	if err != nil {
		return nil, err
	}
	allowed := raw == officialAPI || (allowFeed && raw == officialWeb+"/releases.atom")
	if strings.HasPrefix(raw, officialDownload) {
		parts := strings.Split(strings.TrimPrefix(raw, officialDownload), "/")
		if len(parts) == 2 && betaTagRE.MatchString(parts[0]) && betaNameRE.MatchString(parts[1]) {
			allowed = true
		}
	}
	if !allowed {
		return nil, fmt.Errorf("refusing non-official download: use %s/releases", officialWeb)
	}
	client := &http.Client{
		Transport: betaTransport,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) >= 5 {
				return fmt.Errorf("too many redirects")
			}
			if !download || !allowedBetaRedirect(req.URL) {
				return fmt.Errorf("refusing redirect to a non-official download location")
			}
			return nil
		},
	}
	if !download {
		client.Timeout = 30 * time.Second
	} else {
		client.Timeout = 2 * time.Hour
	}
	req, err := http.NewRequest("GET", u.String(), nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "SiOS-USB-Maker/0.2")
	resp, err := client.Do(req)
	if err != nil {
		// Redirect URLs contain temporary signed query strings; do not print them.
		var ue *url.Error
		if errors.As(err, &ue) {
			return nil, fmt.Errorf("official release request failed for %s: %s", raw, ue.Err.Error())
		}
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, &betaHTTPError{status: resp.StatusCode, url: raw}
	}
	return resp, nil
}

func betaRead(raw string, limit int64, asset bool, feed bool) ([]byte, error) {
	resp, err := betaGet(raw, asset, feed)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("official release metadata is too large")
	}
	return data, nil
}

func parseBetaVersion(tag string) ([4]int, bool) {
	var v [4]int
	m := betaTagRE.FindStringSubmatch(tag)
	if m == nil {
		return v, false
	}
	for i := 0; i < 4; i++ {
		if m[i+1] != "" {
			v[i], _ = strconv.Atoi(m[i+1])
		}
	}
	return v, true
}

type betaRelease struct {
	tag      string
	version  [4]int
	isoName  string
	isoSize  int64
	hasSums  bool
	fromFeed bool
}

type ghBetaRelease struct {
	ghRelease
	Draft bool `json:"draft"`
}

func betaReleaseFromGitHub(rel ghBetaRelease) (betaRelease, bool, error) {
	version, ok := parseBetaVersion(rel.TagName)
	if !ok || rel.Draft {
		return betaRelease{}, false, nil
	}
	b := betaRelease{tag: rel.TagName, version: version}
	isoCount, sumsCount := 0, 0
	for _, a := range rel.Assets {
		lower := strings.ToLower(a.Name)
		if !strings.HasSuffix(lower, ".iso") && a.Name != "SHA256SUMS" {
			continue
		}
		if !betaNameRE.MatchString(a.Name) || a.BrowserDownloadURL != officialBetaURL(rel.TagName, a.Name) {
			return betaRelease{}, false, fmt.Errorf("refusing non-official asset in release %s: downloads must come from %s/releases", rel.TagName, officialWeb)
		}
		if a.Name == "SHA256SUMS" {
			sumsCount++
			b.hasSums = true
		} else {
			isoCount++
			if b.isoName == "" || strings.HasSuffix(lower, "-amd64.iso") {
				b.isoName = a.Name
				b.isoSize = a.Size
			}
		}
	}
	if sumsCount > 1 {
		return betaRelease{}, false, fmt.Errorf("release %s has multiple SHA256SUMS files", rel.TagName)
	}
	if isoCount == 0 {
		return betaRelease{}, false, nil
	}
	return b, true, nil
}

func listBetaReleases() ([]betaRelease, error) {
	var releases []betaRelease
	data, err := betaRead(officialAPI, 16<<20, false, false)
	var apiErr *betaHTTPError
	useFeed := false
	if errors.As(err, &apiErr) {
		useFeed = apiErr.status == 403 || apiErr.status == 429 || apiErr.status >= 500
	}
	if err != nil && useFeed {
		// The public releases feed remains available when GitHub limits API requests.
		releases, err = listBetaReleasesFromFeed()
	} else if err == nil {
		var raw []ghBetaRelease
		if err = json.Unmarshal(data, &raw); err != nil {
			return nil, fmt.Errorf("decode official releases: %w", err)
		}
		for _, rel := range raw {
			b, ok, rerr := betaReleaseFromGitHub(rel)
			if rerr != nil {
				return nil, rerr
			}
			if ok {
				releases = append(releases, b)
			}
		}
	}
	if err != nil {
		return nil, err
	}
	sort.Slice(releases, func(i, j int) bool {
		a, b := releases[i].version, releases[j].version
		for k := 0; k < 4; k++ {
			if a[k] != b[k] {
				return a[k] > b[k]
			}
		}
		return releases[i].tag > releases[j].tag
	})
	if len(releases) == 0 {
		return nil, fmt.Errorf("no official SiOS beta release with an ISO was found")
	}
	return releases, nil
}

func listBetaReleasesFromFeed() ([]betaRelease, error) {
	data, err := betaRead(officialWeb+"/releases.atom", 8<<20, false, true)
	if err != nil {
		return nil, err
	}
	var feed struct {
		Entries []struct {
			Links []struct {
				Href string `xml:"href,attr"`
				Rel  string `xml:"rel,attr"`
			} `xml:"link"`
		} `xml:"entry"`
	}
	if err := xml.Unmarshal(data, &feed); err != nil {
		return nil, fmt.Errorf("decode official releases feed: %w", err)
	}
	var out []betaRelease
	prefix := officialWeb + "/releases/tag/"
	for _, e := range feed.Entries {
		for _, l := range e.Links {
			if l.Rel != "" && l.Rel != "alternate" {
				continue
			}
			if !strings.HasPrefix(l.Href, prefix) {
				continue
			}
			tag := strings.TrimPrefix(l.Href, prefix)
			if v, ok := parseBetaVersion(tag); ok {
				out = append(out, betaRelease{tag: tag, version: v, hasSums: true, fromFeed: true})
			}
		}
	}
	return out, nil
}

// parseBetaSums reads sha256sum output, keeping each checksum tied to its filename.
func parseBetaSums(text string) (map[string]string, error) {
	sums := map[string]string{}
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSuffix(line, "\r")
		if strings.TrimSpace(line) == "" {
			continue
		}
		if len(line) < 67 || !sha256HexRE.MatchString(line[:64]) || line[64] != ' ' || (line[65] != ' ' && line[65] != '*') {
			return nil, fmt.Errorf("official SHA256SUMS is malformed; refusing to write")
		}
		name := line[66:]
		if _, exists := sums[name]; exists {
			return nil, fmt.Errorf("official SHA256SUMS contains a duplicate entry for %s; refusing to write", name)
		}
		sums[name] = strings.ToLower(line[:64])
	}
	return sums, nil
}

func fetchBetaSums(b betaRelease) (map[string]string, error) {
	if !b.hasSums || !betaTagRE.MatchString(b.tag) {
		return nil, fmt.Errorf("official release %s has no SHA256SUMS; refusing to write an unchecked image", b.tag)
	}
	data, err := betaRead(officialBetaURL(b.tag, "SHA256SUMS"), 1<<20, true, false)
	if err != nil {
		return nil, fmt.Errorf("could not get official SHA256SUMS for %s; refusing to write: %w", b.tag, err)
	}
	return parseBetaSums(string(data))
}

func betaISOSums(sums map[string]string) map[string]string {
	out := map[string]string{}
	for name, sum := range sums {
		if betaNameRE.MatchString(name) && strings.HasSuffix(strings.ToLower(name), ".iso") {
			out[name] = sum
		}
	}
	return out
}

func checkBetaExpected(actual, expected string) error {
	expected = strings.ToLower(strings.TrimSpace(expected))
	if expected != "" && actual != expected {
		return fmt.Errorf("refusing to write image: SHA-256 mismatch (got %s, want %s)", actual, expected)
	}
	return nil
}

func checkOfficialBetaRepo(repo string) error {
	if repo != "" && repo != DefaultGitHubRepo {
		return fmt.Errorf("refusing non-official repository %q: the beta is downloaded only from %s/releases", repo, officialWeb)
	}
	return nil
}

// downloadBetaISO fetches SHA256SUMS first, then downloads the ISO from the same release.
func downloadBetaISO(repo, directURL, expected string, progress func(done, total int64)) (string, string, error) {
	if err := checkOfficialBetaRepo(repo); err != nil {
		return "", "", err
	}
	var chosen betaRelease
	releases, err := listBetaReleases()
	if err != nil {
		return "", "", err
	}
	if directURL != "" {
		tag, name, err := parseOfficialBetaISO(directURL)
		if err != nil {
			return "", "", err
		}
		found := false
		for _, b := range releases {
			if b.tag == tag {
				chosen = b
				found = true
				break
			}
		}
		if !found {
			return "", "", fmt.Errorf("ISO is not part of a published official SiOS beta release")
		}
		if chosen.isoName != name {
			chosen.isoSize = 0
		}
		chosen.isoName = name
	} else {
		chosen = releases[0]
	}
	sums, err := fetchBetaSums(chosen)
	if err != nil {
		return "", "", err
	}
	if chosen.isoName == "" {
		chosen.isoName = chooseFeedISO(sums)
	}
	want, ok := betaISOSums(sums)[chosen.isoName]
	if !ok || chosen.isoName == "" {
		return "", "", fmt.Errorf("official SHA256SUMS for %s has no checksum for the ISO; refusing to write", chosen.tag)
	}
	if err := checkBetaExpected(want, expected); err != nil {
		return "", "", err
	}
	cacheDir := filepath.Join(os.TempDir(), "sios-usb-maker", "beta", chosen.tag)
	if err := os.MkdirAll(cacheDir, 0o700); err != nil {
		return "", "", err
	}
	dest := filepath.Join(cacheDir, chosen.isoName)
	fmt.Printf("Downloading %s from %s...\n", chosen.isoName, chosen.tag)
	if err := downloadBetaFile(officialBetaURL(chosen.tag, chosen.isoName), dest, want, progress); err != nil {
		return "", "", err
	}
	return dest, want, nil
}

func chooseFeedISO(sums map[string]string) string {
	var names []string
	for name := range betaISOSums(sums) {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, n := range names {
		if strings.HasSuffix(strings.ToLower(n), "-amd64.iso") {
			return n
		}
	}
	if len(names) > 0 {
		return names[0]
	}
	return ""
}

func downloadBetaFile(raw, dest, want string, progress func(done, total int64)) error {
	if _, _, err := parseOfficialBetaISO(raw); err != nil {
		return err
	}
	resp, err := betaGet(raw, true, false)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	f, err := os.CreateTemp(filepath.Dir(dest), ".sios-download-*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	defer os.Remove(tmp)
	defer f.Close()
	h := sha256.New()
	buf := make([]byte, 1024*1024)
	var done int64
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			if _, err := f.Write(buf[:n]); err != nil {
				return err
			}
			h.Write(buf[:n])
			done += int64(n)
			if progress != nil {
				progress(done, resp.ContentLength)
			}
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			return fmt.Errorf("download interrupted; refusing to write")
		}
	}
	if err := f.Close(); err != nil {
		return err
	}
	got := hex.EncodeToString(h.Sum(nil))
	if got != want {
		return fmt.Errorf("refusing to write image: SHA-256 mismatch with official release checksum (got %s, want %s)", got, want)
	}
	return os.Rename(tmp, dest)
}

// verifyBetaLocal checks a local ISO against checksums published by official beta releases.
// The elevated write helper calls this again before touching the USB drive.
func verifyBetaLocal(imagePath, expected string) (string, error) {
	actual, _, err := ComputeFileSHA256(imagePath, nil)
	if err != nil {
		return "", fmt.Errorf("compute image SHA-256: %w", err)
	}
	if err := checkBetaExpected(actual, expected); err != nil {
		return "", err
	}
	releases, err := listBetaReleases()
	if err != nil {
		return "", err
	}

	// Prefer the release whose ISO has the same filename as the local file.
	base := filepath.Base(imagePath)
	var preferred, others []betaRelease
	for _, b := range releases {
		if !b.fromFeed && b.isoName == base {
			preferred = append(preferred, b)
		} else {
			others = append(others, b)
		}
	}
	ordered := append(preferred, others...)

	var firstErr error
	checked := 0
	for i, b := range ordered {
		if i >= 20 {
			break
		}
		sums, err := fetchBetaSums(b)
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		isos := betaISOSums(sums)
		if sum, ok := isos[base]; ok && !b.fromFeed && b.isoName == base {
			if sum != actual {
				// A file named after this release must match that release.
				return "", fmt.Errorf("refusing to write image: SHA-256 mismatch with official release %s (got %s, want %s)", b.tag, actual, sum)
			}
			return actual, nil
		}
		if b.fromFeed {
			if sum, ok := isos[base]; ok {
				if sum != actual {
					return "", fmt.Errorf("refusing to write image: SHA-256 mismatch with official release %s (got %s, want %s)", b.tag, actual, sum)
				}
				return actual, nil
			}
		}
		if len(isos) == 0 {
			if firstErr == nil {
				firstErr = fmt.Errorf("official SHA256SUMS for %s has no checksum for the ISO; refusing to write", b.tag)
			}
			continue
		}
		checked++
		// A renamed local copy is accepted only if its content is an official ISO.
		for _, sum := range isos {
			if sum == actual {
				return actual, nil
			}
		}
		// The named release's metadata did not list this file, so continue looking.
	}
	if firstErr != nil {
		return "", firstErr
	}
	if checked == 0 {
		return "", fmt.Errorf("no official checksum is available; refusing to write")
	}
	return "", fmt.Errorf("refusing to write image: SHA-256 mismatch; this ISO does not match any official SiOS beta release")
}

func enforceBetaImage(imagePath, expected string) (string, error) {
	sha, err := verifyBetaLocal(imagePath, expected)
	if err != nil {
		return "", err
	}
	if !betaQuietHelper {
		fmt.Println(betaNotice)
	}
	return sha, nil
}
