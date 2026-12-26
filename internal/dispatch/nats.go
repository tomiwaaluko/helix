// Package dispatch handles task distribution via NATS JetStream.
package dispatch

import (
	"context"
	"errors"
	"fmt"

	"github.com/nats-io/nats.go"
	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/redact"
	"google.golang.org/protobuf/proto"
)

// Publisher is the minimal interface the API layer needs from the dispatcher.
type Publisher interface {
	PublishTaskEnvelope(ctx context.Context, pool, msgID string, env *helixv1.TaskEnvelope) error
	// IsConnected reports whether the NATS connection is up (logged by GET /readyz).
	IsConnected() bool
	// IsClosed reports whether the connection is permanently closed (fails GET /healthz).
	IsClosed() bool
}

const (
	streamName     = "HELIX_TASKS"
	streamSubjects = "helix.tasks.dispatch.*"
)

// connectOptions retry reconnects forever; the nats.go default gives up after ~2 minutes and
// leaves the connection closed for good.
var connectOptions = []nats.Option{nats.MaxReconnects(-1)}

// Client wraps a NATS connection and JetStream context for task dispatch.
type Client struct {
	conn *nats.Conn
	js   nats.JetStreamContext
}

// NewClient connects to NATS, obtains a JetStream context, and ensures the
// HELIX_TASKS stream exists.
func NewClient(natsURL string) (*Client, error) {
	conn, err := nats.Connect(natsURL, connectOptions...)
	if err != nil {
		return nil, fmt.Errorf("dispatch: connect to NATS: %w", redact.URLError(err, natsURL))
	}

	js, err := conn.JetStream()
	if err != nil {
		conn.Close()
		return nil, fmt.Errorf("dispatch: get JetStream context: %w", err)
	}

	_, err = js.AddStream(&nats.StreamConfig{
		Name:     streamName,
		Subjects: []string{streamSubjects},
	})
	if err != nil && !errors.Is(err, nats.ErrStreamNameAlreadyInUse) {
		conn.Close()
		return nil, fmt.Errorf("dispatch: ensure stream %q: %w", streamName, err)
	}

	return &Client{conn: conn, js: js}, nil
}

// PublishTaskEnvelope marshals a TaskEnvelope proto and publishes it to
// helix.tasks.dispatch.<pool>.
func (c *Client) PublishTaskEnvelope(ctx context.Context, pool, msgID string, env *helixv1.TaskEnvelope) error {
	data, err := proto.Marshal(env)
	if err != nil {
		return fmt.Errorf("dispatch: marshal TaskEnvelope: %w", err)
	}

	subject := "helix.tasks.dispatch." + pool
	if _, err := c.js.Publish(subject, data, nats.Context(ctx), nats.MsgId(msgID)); err != nil {
		return fmt.Errorf("dispatch: publish to %q: %w", subject, err)
	}
	return nil
}

// IsConnected reports whether the underlying NATS connection is up.
func (c *Client) IsConnected() bool {
	return c.conn.IsConnected()
}

// IsClosed reports whether the underlying NATS connection is permanently closed.
func (c *Client) IsClosed() bool {
	return c.conn.IsClosed()
}

// Close drains and closes the underlying NATS connection.
func (c *Client) Close() {
	_ = c.conn.Drain()
	c.conn.Close()
}
