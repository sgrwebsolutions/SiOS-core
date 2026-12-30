package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type betaRoundTrip func(*http.Request) (*http.Response, error)

func (f betaRoundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type betaFixture struct {
	t         *testing.T
	releases  []map[string]any
	files     map[string]string
	redirects map[string]string
	requests  []string
	apiStatus int
}

func betaResponse(r *http.Request, status int, body string, location string) *http.Response {
	h := http.Header{}
	if location != "" {
		h.Set("Location", location)
	}
	return &http.Response{StatusCode: status, Header: h, Body: io.NopCloser(strings.NewReader(body)), ContentLength: int64(len(body)), Request: r}
}

func betaHash(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func (f *betaFixture) add(tag, image string, draft bool) string {
	name := "sios-" + strings.TrimPrefix(tag, "v") + "-amd64.iso"
	f.releases = append(f.releases, map[string]any{
		"tag_name": tag,
		"draft":    draft,
		"assets": []ghAsset{
			{Name: name, Size: int64(len(image)), BrowserDownloadURL: officialBetaURL(tag, name)},
			{Name: "SHA256SUMS", BrowserDownloadURL: officialBetaURL(tag, "SHA256SUMS")},
		},
	})
	f.files[officialBetaURL(tag, name)] = image
	f.files[officialBetaURL(tag, "SHA256SUMS")] =
		betaHash("usb maker") + "  sios-usb-maker-linux-amd64\n" +
			betaHash(image) + "  " + name + "\n"
	return name
}

func newBetaFixture(t *testing.T) *betaFixture {
	t.Helper()
	tmp := t.TempDir()
	t.Setenv("TMPDIR", tmp)
	t.Setenv("TMP", tmp)
	t.Setenv("TEMP", tmp)
	t.Setenv("SIOS_USB_ALLOW_UNSIGNED_DEV", "")
	oldTransport, oldKey, oldDev := betaTransport, ReleaseImagePubKeyHex, AllowUnsignedDev
	ReleaseImagePubKeyHex = ""
	AllowUnsignedDev = false
	f := &betaFixture{t: t, files: map[string]string{}, redirects: map[string]string{}}
	betaTransport = betaRoundTrip(func(r *http.Request) (*http.Response, error) {
		u := r.URL.String()
		f.requests = append(f.requests, u)
		if loc, ok := f.redirects[u]; ok {
			return betaResponse(r, 302, "", loc), nil
		}
		if u == officialAPI {
			if f.apiStatus != 0 {
				return betaResponse(r, f.apiStatus, "", ""), nil
			}
			data, _ := json.Marshal(f.releases)
			return betaResponse(r, 200, string(data), ""), nil
		}
		if body, ok := f.files[u]; ok {
			return betaResponse(r, 200, body, ""), nil
		}
		return betaResponse(r, 404, "", ""), nil
	})
	t.Cleanup(func() {
		betaTransport, ReleaseImagePubKeyHex, AllowUnsignedDev = oldTransport, oldKey, oldDev
	})
	return f
}

const betaTestTag = "v0.2.1-beta"
const betaTestName = "sios-0.2.1-beta-amd64.iso"

func TestBetaChecksumMatchDownloadsLatestBeta(t *testing.T) {
	f := newBetaFixture(t)
	f.add("v0.2.0-beta", "old image", false)
	f.add(betaTestTag, "new image", false)
	f.add("v0.9.0-beta", "draft image", true)
	f.add("v0.3.0", "non-beta image", false)
	cdn := "https://release-assets.githubusercontent.com/github-production-release-asset/test"
	f.redirects[officialBetaURL(betaTestTag, betaTestName)] = cdn
	f.files[cdn] = "new image"

	path, sum, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil)
	if err != nil {
		t.Fatal(err)
	}
	if filepath.Base(path) != betaTestName || sum != betaHash("new image") {
		t.Fatalf("unexpected download %s %s", path, sum)
	}
	if err := EnforceSignedImageBeforeWrite(path, sum); err != nil {
		t.Fatal(err)
	}
	renamed := filepath.Join(t.TempDir(), "renamed.iso")
	if err := os.WriteFile(renamed, []byte("old image"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := EnforceSignedImageBeforeWrite(renamed, ""); err != nil {
		t.Fatalf("renamed official ISO refused: %v", err)
	}
	if _, _, err := downloadBetaISO(DefaultGitHubRepo, officialBetaURL("v0.2.0-beta", "sios-0.2.0-beta-amd64.iso"), "", nil); err != nil {
		t.Fatalf("official direct URL refused: %v", err)
	}
}

func TestBetaChecksumMismatchFailsClosed(t *testing.T) {
	f := newBetaFixture(t)
	f.add(betaTestTag, "genuine image", false)
	f.files[officialBetaURL(betaTestTag, betaTestName)] = "tampered image"
	if _, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil); err == nil || !strings.Contains(err.Error(), "mismatch") {
		t.Fatalf("expected mismatch, got %v", err)
	}
	for _, name := range []string{betaTestName, "renamed.iso"} {
		path := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(path, []byte("tampered image"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := runWriteHelper(path, filepath.Join(t.TempDir(), "unused"), "", false); err == nil || !strings.Contains(err.Error(), "mismatch") {
			t.Fatalf("write helper should refuse %s, got %v", name, err)
		}
	}
}

func TestBetaMissingSumsFailsClosed(t *testing.T) {
	cases := map[string]func(*betaFixture){
		"not listed": func(f *betaFixture) {
			f.releases[0]["assets"] = []ghAsset{{Name: betaTestName, BrowserDownloadURL: officialBetaURL(betaTestTag, betaTestName)}}
		},
		"not downloadable": func(f *betaFixture) {
			delete(f.files, officialBetaURL(betaTestTag, "SHA256SUMS"))
		},
		"no ISO entry": func(f *betaFixture) {
			f.files[officialBetaURL(betaTestTag, "SHA256SUMS")] = betaHash("image") + "  another-file\n"
		},
		"malformed": func(f *betaFixture) {
			f.files[officialBetaURL(betaTestTag, "SHA256SUMS")] = "invalid\n"
		},
		"duplicate": func(f *betaFixture) {
			sums := officialBetaURL(betaTestTag, "SHA256SUMS")
			f.files[sums] += betaHash("image") + "  " + betaTestName + "\n"
		},
	}
	for name, change := range cases {
		t.Run(name, func(t *testing.T) {
			f := newBetaFixture(t)
			f.add(betaTestTag, "image", false)
			change(f)
			if _, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil); err == nil {
				t.Fatal("download succeeded without a valid checksum")
			}
			for _, r := range f.requests {
				if r == officialBetaURL(betaTestTag, betaTestName) {
					t.Fatal("ISO downloaded before checksum was available")
				}
			}
			path := filepath.Join(t.TempDir(), betaTestName)
			if err := os.WriteFile(path, []byte("image"), 0o600); err != nil {
				t.Fatal(err)
			}
			if err := EnforceSignedImageBeforeWrite(path, ""); err == nil {
				t.Fatal("local write accepted without a valid checksum")
			}
		})
	}
}

func TestBetaRejectsNonOfficialHosts(t *testing.T) {
	bad := []string{
		"https://example.com/sios-0.2.1-beta-amd64.iso",
		"http://github.com/sgrwebsolutions/SiOS-core/releases/download/v0.2.1-beta/sios-0.2.1-beta-amd64.iso",
		"https://github.com.example.com/sgrwebsolutions/SiOS-core/releases/download/v0.2.1-beta/sios-0.2.1-beta-amd64.iso",
		"https://github.com/other/SiOS-core/releases/download/v0.2.1-beta/sios-0.2.1-beta-amd64.iso",
		"https://github.com@example.com/sgrwebsolutions/SiOS-core/releases/download/v0.2.1-beta/sios-0.2.1-beta-amd64.iso",
		"https://release-assets.githubusercontent.com/sios.iso",
	}
	for _, raw := range bad {
		t.Run(raw, func(t *testing.T) {
			f := newBetaFixture(t)
			f.add(betaTestTag, "image", false)
			if _, _, err := downloadBetaISO(DefaultGitHubRepo, raw, "", nil); err == nil {
				t.Fatal("non-official direct URL accepted")
			}
			f.releases[0]["assets"] = []ghAsset{
				{Name: betaTestName, BrowserDownloadURL: officialBetaURL(betaTestTag, betaTestName)},
				{Name: "SHA256SUMS", BrowserDownloadURL: raw},
			}
			if _, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil); err == nil {
				t.Fatal("non-official checksum URL accepted")
			}
			for _, r := range f.requests {
				if r == raw {
					t.Fatalf("requested non-official URL %s", raw)
				}
			}
		})
	}
	t.Run("redirect", func(t *testing.T) {
		for _, location := range []string{"https://example.com/SHA256SUMS", "http://release-assets.githubusercontent.com/SHA256SUMS"} {
			f := newBetaFixture(t)
			f.add(betaTestTag, "image", false)
			f.redirects[officialBetaURL(betaTestTag, "SHA256SUMS")] = location
			if _, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil); err == nil || !strings.Contains(err.Error(), "redirect") {
				t.Fatalf("expected redirect refusal, got %v", err)
			}
			for _, r := range f.requests {
				if r == location {
					t.Fatalf("followed non-official redirect %s", location)
				}
			}
		}
	})
	t.Run("other repository", func(t *testing.T) {
		f := newBetaFixture(t)
		f.add(betaTestTag, "image", false)
		if _, _, err := downloadBetaISO("other/repo", "", "", nil); err == nil {
			t.Fatal("non-official repository accepted")
		}
	})
}

func TestBetaSignedVerificationPreferredAndDevModePreserved(t *testing.T) {
	f := newBetaFixture(t)
	f.add(betaTestTag, "image", false)
	path := filepath.Join(t.TempDir(), betaTestName)
	if err := os.WriteFile(path, []byte("image"), 0o600); err != nil {
		t.Fatal(err)
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ReleaseImagePubKeyHex = hex.EncodeToString(pub)
	if err := EnforceSignedImageBeforeWrite(path, ""); err == nil {
		t.Fatal("configured signing key must require a signature")
	}
	sig := ed25519.Sign(priv, []byte(betaHash("image")))
	if err := os.WriteFile(path+".sig", []byte(hex.EncodeToString(sig)), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := EnforceSignedImageBeforeWrite(path, ""); err != nil {
		t.Fatalf("valid signed image refused: %v", err)
	}
	if err := os.WriteFile(path+".sig", []byte("bad"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := EnforceSignedImageBeforeWrite(path, ""); err == nil {
		t.Fatal("invalid signature must not fall back to checksums")
	}
	if len(f.requests) != 0 {
		t.Fatalf("signed path unexpectedly used beta checksums: %v", f.requests)
	}

	ReleaseImagePubKeyHex = ""
	AllowUnsignedDev = true
	dev := filepath.Join(t.TempDir(), "dev.iso")
	if err := os.WriteFile(dev, []byte("dev image"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := EnforceSignedImageBeforeWrite(dev, ""); err != nil {
		t.Fatalf("explicit development mode refused: %v", err)
	}
}

func TestBetaFeedFallbackWhenAPIRateLimited(t *testing.T) {
	f := newBetaFixture(t)
	f.add(betaTestTag, "image", false)
	f.apiStatus = 403
	f.files[officialWeb+"/releases.atom"] = fmt.Sprintf(
		"<feed xmlns=\"http://www.w3.org/2005/Atom\"><entry><link rel=\"alternate\" href=\"%s/releases/tag/%s\"/></entry></feed>",
		officialWeb, betaTestTag)
	path, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := EnforceSignedImageBeforeWrite(path, ""); err != nil {
		t.Fatal(err)
	}
	delete(f.files, officialBetaURL(betaTestTag, "SHA256SUMS"))
	if _, _, err := downloadBetaISO(DefaultGitHubRepo, "", "", nil); err == nil {
		t.Fatal("feed fallback accepted a release without checksums")
	}
}
