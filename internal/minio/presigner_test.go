package minio

import (
	"net/url"
	"strings"
	"testing"
	"time"
)

func TestPresignAttrs_NilPresigner_ReturnsOriginal(t *testing.T) {
	var p *Presigner
	attrs := map[string]string{"model": "claude", "prompt_uri": "s3://helix-blobs/2026/06/15/span1.bin"}
	got, err := p.PresignAttrs(attrs, time.Hour)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got["model"] != "claude" {
		t.Errorf("want model=claude, got %q", got["model"])
	}
	// nil presigner → original map returned unchanged, including s3:// values
	if got["prompt_uri"] != "s3://helix-blobs/2026/06/15/span1.bin" {
		t.Errorf("nil presigner should return original attrs unchanged")
	}
}

func TestPresignAttrs_EmptyAttrs_ReturnsEmpty(t *testing.T) {
	p := &Presigner{client: nil} // client is unused for empty attrs
	got, err := p.PresignAttrs(map[string]string{}, time.Hour)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(got) != 0 {
		t.Errorf("want empty map, got %v", got)
	}
}

func TestPresignAttrs_NilAttrs_ReturnsNil(t *testing.T) {
	p := &Presigner{client: nil}
	got, err := p.PresignAttrs(nil, time.Hour)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got != nil {
		t.Errorf("want nil, got %v", got)
	}
}

func TestPresignAttrs_NonS3Values_Preserved(t *testing.T) {
	// A presigner with a nil client that won't be called because there are no s3:// values.
	p := &Presigner{client: nil}
	attrs := map[string]string{
		"model":     "claude-sonnet-4-6",
		"cache_hit": "true",
		"cost_usd":  "0.001234",
	}
	got, err := p.PresignAttrs(attrs, time.Hour)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	for k, want := range attrs {
		if got[k] != want {
			t.Errorf("attr %q: want %q, got %q", k, want, got[k])
		}
	}
}

func TestFromEnv_NoEndpoint_ReturnsNil(t *testing.T) {
	t.Setenv("S3_ENDPOINT", "")
	p, err := FromEnv()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if p != nil {
		t.Error("expected nil presigner when S3_ENDPOINT is unset")
	}
}

// newTestPresigner builds a real Presigner; presigning is local (fixed region), so no
// MinIO needs to be running.
func newTestPresigner(t *testing.T, env map[string]string) *Presigner {
	t.Helper()
	t.Setenv("S3_ENDPOINT", "http://minio:9000")
	t.Setenv("S3_ACCESS_KEY", "test-access")
	t.Setenv("S3_SECRET_KEY", "test-secret")
	t.Setenv("S3_PUBLIC_ENDPOINT", "")
	t.Setenv("S3_BUCKET_BLOBS", "")
	for k, v := range env {
		t.Setenv(k, v)
	}
	p, err := FromEnv()
	if err != nil || p == nil {
		t.Fatalf("FromEnv: p=%v err=%v", p, err)
	}
	return p
}

func TestPresignAttrs_Scope(t *testing.T) {
	const blob = "s3://helix-blobs/2026/01/01/x.bin"
	cases := []struct {
		name    string
		key     string
		value   string
		presign bool
	}{
		{"query text that looks like a blob URI", "query", blob, false},
		{"prompt payload", "prompt_uri", blob, true},
		{"completion payload", "completion_uri", "s3://helix-blobs/2026/12/15/0123abcd.bin", true},
		{"model artifact", "artifact_uri", "s3://helix-blobs/artifacts/0b1c-uuid.tar.gz", true},
		{"attempt artifact", "artifact_uri", "s3://helix-blobs/artifacts/2b7b1bf8-8350-57ea-ab6b-518ddfaec130.1229de7e0bf44f4aac77397b96e429ed.tar.gz", true},
		{"other bucket", "prompt_uri", "s3://other-bucket/2026/01/01/x.bin", false},
		{"bucket name prefix", "prompt_uri", "s3://helix-blobs-evil/2026/01/01/x.bin", false},
		{"key outside allowed prefixes", "prompt_uri", "s3://helix-blobs/secrets/x.bin", false},
		{"bucket root", "prompt_uri", "s3://helix-blobs/x.bin", false},
		{"nested key", "prompt_uri", "s3://helix-blobs/2026/01/01/a/x.bin", false},
		{"dot segment", "artifact_uri", "s3://helix-blobs/artifacts/../x.bin", false},
		{"bad date shape", "prompt_uri", "s3://helix-blobs/2026/1/01/x.bin", false},
		{"query string", "prompt_uri", blob + "?x=1", false},
		{"userinfo", "prompt_uri", "s3://u@helix-blobs/2026/01/01/x.bin", false},
		{"non-s3 value", "prompt_uri", "https://example.com/2026/01/01/x.bin", false},
		{"plain text", "model", "claude", false},
	}
	p := newTestPresigner(t, nil)
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, err := p.PresignAttrs(map[string]string{tc.key: tc.value}, time.Hour)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			v := got[tc.key]
			if !tc.presign {
				if v != tc.value {
					t.Errorf("want %q passed through, got %q", tc.value, v)
				}
				return
			}
			u, err := url.Parse(v)
			if err != nil || u.Scheme != "http" || u.Host != "minio:9000" || u.Query().Get("X-Amz-Signature") == "" {
				t.Errorf("want presigned URL for %q, got %q", tc.value, v)
			}
			if wantPath := "/" + strings.TrimPrefix(tc.value, "s3://"); u.Path != wantPath {
				t.Errorf("want path %q, got %q", wantPath, u.Path)
			}
		})
	}
}

func TestPresignAttrs_ConfiguredBucketAndPublicEndpoint(t *testing.T) {
	p := newTestPresigner(t, map[string]string{
		"S3_BUCKET_BLOBS":    "blobs-prod",
		"S3_PUBLIC_ENDPOINT": "https://files.example.com",
	})
	got, err := p.PresignAttrs(map[string]string{
		"prompt_uri":     "s3://blobs-prod/2026/01/01/x.bin",
		"completion_uri": "s3://helix-blobs/2026/01/01/x.bin",
	}, time.Hour)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.HasPrefix(got["prompt_uri"], "https://files.example.com/blobs-prod/2026/01/01/x.bin?") {
		t.Errorf("want URL signed for the public endpoint, got %q", got["prompt_uri"])
	}
	if got["completion_uri"] != "s3://helix-blobs/2026/01/01/x.bin" {
		t.Errorf("default bucket must not be signed when another is configured, got %q", got["completion_uri"])
	}
}

func TestFromEnv_EndpointWithoutCredentials_Errors(t *testing.T) {
	for _, missing := range []string{"S3_ACCESS_KEY", "S3_SECRET_KEY"} {
		t.Run(missing, func(t *testing.T) {
			t.Setenv("S3_ENDPOINT", "http://minio:9000")
			t.Setenv("S3_ACCESS_KEY", "a")
			t.Setenv("S3_SECRET_KEY", "b")
			t.Setenv(missing, "")
			if p, err := FromEnv(); err == nil || p != nil {
				t.Errorf("want error and nil presigner, got p=%v err=%v", p, err)
			}
		})
	}
}

func TestFromEnv_BadPublicEndpoint_ErrorNamesVariable(t *testing.T) {
	t.Setenv("S3_ENDPOINT", "http://minio:9000")
	t.Setenv("S3_ACCESS_KEY", "a")
	t.Setenv("S3_SECRET_KEY", "b")
	t.Setenv("S3_PUBLIC_ENDPOINT", "https://files.example.com/minio")
	if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "S3_PUBLIC_ENDPOINT") {
		t.Errorf("want an error naming S3_PUBLIC_ENDPOINT, got %v", err)
	}
}
