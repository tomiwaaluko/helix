package grpcserver_test

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"io"
	"log/slog"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	grpcserver "github.com/tomiwaaluko/helix/internal/grpc"
	"github.com/tomiwaaluko/helix/internal/testutil"
)

const (
	testToken    = "s3cret"
	testMaxBytes = 4 << 20
)

// serve runs a server configured by cfg on lis until the test ends.
func serve(t *testing.T, lis net.Listener, cfg grpcserver.ServerConfig) {
	t.Helper()
	opts, err := grpcserver.ServerOptions(cfg)
	if err != nil {
		t.Fatalf("ServerOptions: %v", err)
	}
	srv := grpc.NewServer(opts...)
	helixv1.RegisterOrchestratorServer(srv, grpcserver.NewServer(
		&testutil.MockStore{}, nil, slog.New(slog.NewTextHandler(io.Discard, nil)),
	))
	go func() { _ = srv.Serve(lis) }()
	t.Cleanup(srv.Stop)
}

func dial(t *testing.T, target string, opts ...grpc.DialOption) helixv1.OrchestratorClient {
	t.Helper()
	conn, err := grpc.NewClient(target, opts...)
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	return helixv1.NewOrchestratorClient(conn)
}

func startConfigured(t *testing.T, cfg grpcserver.ServerConfig) helixv1.OrchestratorClient {
	t.Helper()
	lis := bufconn.Listen(bufSize)
	serve(t, lis, cfg)
	return dial(t, "passthrough:///bufnet",
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return lis.DialContext(ctx)
		}),
		grpc.WithTransportCredentials(insecure.NewCredentials()),
	)
}

func register(ctx context.Context, client helixv1.OrchestratorClient) error {
	_, err := client.RegisterWorker(ctx, &helixv1.RegisterWorkerRequest{Pool: "research"})
	return err
}

func heartbeat(ctx context.Context, client helixv1.OrchestratorClient) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stream, err := client.Heartbeat(ctx)
	if err != nil {
		return err
	}
	// A rejected stream surfaces its status on Recv; Send may only report io.EOF.
	_ = stream.Send(&helixv1.HeartbeatRequest{WorkerId: "w"})
	_, err = stream.Recv()
	return err
}

func TestTokenAuth(t *testing.T) {
	tests := []struct {
		name        string
		serverToken string
		md          []string // metadata key/value pairs
		wantCode    codes.Code
		wantMessage string
	}{
		{
			name: "no metadata", serverToken: testToken,
			wantCode: codes.Unauthenticated, wantMessage: "authorization header required",
		},
		{
			name: "wrong scheme", serverToken: testToken,
			md:       []string{"authorization", "Basic x"},
			wantCode: codes.Unauthenticated, wantMessage: "authorization must use Bearer scheme",
		},
		{
			name: "wrong token", serverToken: testToken,
			md:       []string{"authorization", "Bearer nope"},
			wantCode: codes.Unauthenticated, wantMessage: "invalid token",
		},
		{
			name: "two values", serverToken: testToken,
			md:       []string{"authorization", "Bearer " + testToken, "authorization", "Bearer " + testToken},
			wantCode: codes.Unauthenticated, wantMessage: "invalid token",
		},
		{
			name: "correct token", serverToken: testToken,
			md:       []string{"authorization", "Bearer " + testToken},
			wantCode: codes.OK,
		},
		{name: "auth disabled", wantCode: codes.OK},
	}
	calls := map[string]func(context.Context, helixv1.OrchestratorClient) error{
		"unary":  register,
		"stream": heartbeat,
	}
	for _, tc := range tests {
		for kind, call := range calls {
			t.Run(tc.name+"/"+kind, func(t *testing.T) {
				client := startConfigured(t, grpcserver.ServerConfig{Token: tc.serverToken, MaxRecvMsgBytes: testMaxBytes})
				ctx := context.Background()
				if len(tc.md) > 0 {
					ctx = metadata.AppendToOutgoingContext(ctx, tc.md...)
				}

				st := status.Convert(call(ctx, client))

				if st.Code() != tc.wantCode {
					t.Fatalf("code = %v (%s), want %v", st.Code(), st.Message(), tc.wantCode)
				}
				if st.Message() != tc.wantMessage {
					t.Errorf("message = %q, want %q", st.Message(), tc.wantMessage)
				}
			})
		}
	}
}

func TestMaxRecvMsgBytes(t *testing.T) {
	client := startConfigured(t, grpcserver.ServerConfig{MaxRecvMsgBytes: 1024})
	for _, tc := range []struct {
		name string
		size int
		want codes.Code
	}{
		{"under limit", 128, codes.OK},
		{"over limit", 4096, codes.ResourceExhausted},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := client.CompleteTask(context.Background(), &helixv1.CompleteTaskRequest{
				Result: &helixv1.TaskResult{TaskId: "t", Status: "succeeded", OutputJson: make([]byte, tc.size)},
			})
			if got := status.Code(err); got != tc.want {
				t.Fatalf("code = %v (%v), want %v", got, err, tc.want)
			}
		})
	}
}

// writeSelfSignedCert returns PEM file paths for a localhost certificate and its own root pool.
func writeSelfSignedCert(t *testing.T) (certFile, keyFile string, roots *x509.CertPool) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "localhost"},
		NotBefore:             time.Now().Add(-time.Hour),
		NotAfter:              time.Now().Add(time.Hour),
		KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
		IsCA:                  true,
		DNSNames:              []string{"localhost"},
		IPAddresses:           []net.IP{net.ParseIP("127.0.0.1")},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	dir := t.TempDir()
	certFile, keyFile = filepath.Join(dir, "cert.pem"), filepath.Join(dir, "key.pem")
	if err := os.WriteFile(certFile, certPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyFile, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), 0o600); err != nil {
		t.Fatal(err)
	}
	roots = x509.NewCertPool()
	roots.AppendCertsFromPEM(certPEM)
	return certFile, keyFile, roots
}

func TestTLS(t *testing.T) {
	certFile, keyFile, roots := writeSelfSignedCert(t)
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	serve(t, lis, grpcserver.ServerConfig{
		Token: testToken, TLSCertFile: certFile, TLSKeyFile: keyFile, MaxRecvMsgBytes: testMaxBytes,
	})
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	ctx = metadata.AppendToOutgoingContext(ctx, "authorization", "Bearer "+testToken)

	secure := dial(t, lis.Addr().String(),
		grpc.WithTransportCredentials(credentials.NewClientTLSFromCert(roots, "")))
	if err := register(ctx, secure); err != nil {
		t.Fatalf("TLS client: %v", err)
	}

	plain := dial(t, lis.Addr().String(), grpc.WithTransportCredentials(insecure.NewCredentials()))
	if got := status.Code(register(ctx, plain)); got != codes.Unavailable {
		t.Fatalf("plaintext client code = %v, want Unavailable", got)
	}
}

func TestServerOptions_BadKeyPair(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "missing.pem")
	_, err := grpcserver.ServerOptions(grpcserver.ServerConfig{
		TLSCertFile: missing, TLSKeyFile: missing, MaxRecvMsgBytes: testMaxBytes,
	})
	if err == nil {
		t.Fatal("want error for a nonexistent certificate file")
	}
}
