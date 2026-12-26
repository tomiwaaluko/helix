// Package minio provides a MinIO / S3 presigner for the orchestrator's trace endpoint.
// It rewrites s3:// blob URIs in span attributes to presigned HTTPS GET URLs,
// so the dashboard can fetch large payloads (prompts, completions) directly.
package minio

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"os"
	"regexp"
	"strings"
	"time"

	miniogo "github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"

	"github.com/tomiwaaluko/helix/internal/redact"
)

// objectKeyRE matches the keys this deployment writes: dated span payloads
// (BlobStore.put: YYYY/MM/DD/<span_id>.bin) and model artifacts
// (BlobStore.put_artifact: artifacts/<checkpoint_id>.tar.gz). A flat, dot-free-leading
// name keeps "..", nested paths, queries and fragments out.
var objectKeyRE = regexp.MustCompile(`^(\d{4}/\d{2}/\d{2}|artifacts)/[A-Za-z0-9_-][A-Za-z0-9._-]*$`)

// Presigner generates presigned GET URLs for s3:// blob URIs stored in span attributes.
// Only URIs in its configured bucket with a key matching objectKeyRE are signed.
type Presigner struct {
	client *miniogo.Client
	bucket string
}

// FromEnv creates a Presigner from the S3_* env vars. Returns nil, nil when S3_ENDPOINT
// is not set (presigning is disabled). Returns an error when S3_ENDPOINT is set but
// S3_ACCESS_KEY or S3_SECRET_KEY is empty: there are no built-in credentials.
// URLs are signed for S3_PUBLIC_ENDPOINT (the host browsers reach) when set, else
// S3_ENDPOINT, and for region S3_REGION (default us-east-1); the bucket is
// S3_BUCKET_BLOBS (default helix-blobs, as in the worker).
func FromEnv() (*Presigner, error) {
	endpoint := os.Getenv("S3_ENDPOINT")
	if endpoint == "" {
		return nil, nil
	}
	accessKey, secretKey := os.Getenv("S3_ACCESS_KEY"), os.Getenv("S3_SECRET_KEY")
	if accessKey == "" || secretKey == "" {
		return nil, errors.New("S3_ENDPOINT is set but S3_ACCESS_KEY or S3_SECRET_KEY is empty")
	}
	endpointVar := "S3_ENDPOINT"
	if public := os.Getenv("S3_PUBLIC_ENDPOINT"); public != "" {
		endpoint, endpointVar = public, "S3_PUBLIC_ENDPOINT"
	}

	raw := endpoint
	useSSL := strings.HasPrefix(endpoint, "https://")
	// minio-go expects "host:port", not "scheme://host:port".
	endpoint = strings.TrimPrefix(endpoint, "https://")
	endpoint = strings.TrimPrefix(endpoint, "http://")

	region := cmp.Or(os.Getenv("S3_REGION"), "us-east-1")
	client, err := miniogo.New(endpoint, &miniogo.Options{
		Creds:  credentials.NewStaticV4(accessKey, secretKey, ""),
		Secure: useSSL,
		// A fixed region makes presigning local: no bucket-location call to the
		// (possibly public, unreachable-from-here) endpoint.
		Region: region,
	})
	if err != nil {
		return nil, fmt.Errorf("minio client init from %s: %w", endpointVar, redact.URLError(err, raw+","+endpoint))
	}
	return &Presigner{client: client, bucket: cmp.Or(os.Getenv("S3_BUCKET_BLOBS"), "helix-blobs")}, nil
}

// PresignAttrs returns a copy of attrs where each value whose key ends in "_uri" and
// that names an object in scope (see Presigner) is replaced by a presigned HTTPS GET
// URL valid for expiry. Every other value, including other s3:// strings, is preserved
// as text. Returns the original attrs map unchanged when p is nil.
func (p *Presigner) PresignAttrs(attrs map[string]string, expiry time.Duration) (map[string]string, error) {
	if p == nil || len(attrs) == 0 {
		return attrs, nil
	}
	out := make(map[string]string, len(attrs))
	for k, v := range attrs {
		key, ok := p.objectKey(v)
		if !ok || !strings.HasSuffix(k, "_uri") {
			out[k] = v
			continue
		}
		presigned, err := p.client.PresignedGetObject(context.Background(), p.bucket, key, expiry, nil)
		if err != nil {
			return nil, fmt.Errorf("presign attr %q: %w", k, err)
		}
		out[k] = presigned.String()
	}
	return out, nil
}

// objectKey returns the object key of uri when it is s3://<bucket>/<key> with key in scope.
func (p *Presigner) objectKey(uri string) (string, bool) {
	key, ok := strings.CutPrefix(uri, "s3://"+p.bucket+"/")
	return key, ok && objectKeyRE.MatchString(key)
}
