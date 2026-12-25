package minio

import (
	"strings"
	"testing"
)

func TestFromEnvErrorsDoNotLeakEndpointCredentials(t *testing.T) {
	const marker = "DUMMY-MARKER-PW"
	t.Setenv("S3_ENDPOINT", "http://k:"+marker+"@127.0.0.1:notaport")
	t.Setenv("S3_ACCESS_KEY", "dummy-access")
	t.Setenv("S3_SECRET_KEY", "dummy-secret")
	_, err := FromEnv()
	if err == nil {
		t.Fatal("expected an error")
	}
	if strings.Contains(err.Error(), marker) {
		t.Fatalf("credential leaked: %v", err)
	}
}
