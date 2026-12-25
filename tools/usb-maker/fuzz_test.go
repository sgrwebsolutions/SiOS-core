package main

import (
	"encoding/json"
	"testing"
)

func FuzzParseSHA256Text(f *testing.F) {
	f.Add("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  sios.iso\n")
	f.Add("")
	f.Add("not-a-hash\n\x00\xff")
	f.Fuzz(func(t *testing.T, input string) {
		got, err := parseSHA256Text(input)
		if err == nil && len(got) != 64 {
			t.Fatalf("invalid hash length returned without error: %d", len(got))
		}
	})
}

func FuzzVerifyImageSignature(f *testing.F) {
	f.Add("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "00", "00")
	f.Add("", "", "")
	f.Fuzz(func(t *testing.T, sha, sig, pub string) {
		_ = VerifyImageSignature(sha, sig, pub)
	})
}

func FuzzSelectReleaseAssets(f *testing.F) {
	f.Add([]byte("{\"tag_name\":\"v1\",\"assets\":[{\"name\":\"sios.iso\",\"browser_download_url\":\"https://example/sios.iso\"}]}"))
	f.Add([]byte("{}"))
	f.Fuzz(func(t *testing.T, raw []byte) {
		var rel ghRelease
		if err := json.Unmarshal(raw, &rel); err != nil {
			return
		}
		_, _ = selectReleaseAssets(rel)
	})
}
