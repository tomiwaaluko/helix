// Package dispatch handles task distribution via NATS JetStream.
package dispatch

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"strings"

	"github.com/nats-io/nats.go"
	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/redact"
	"google.golang.org/protobuf/proto"
)

// Publisher is the minimal interface the API layer needs from the dispatcher.
type Publisher interface {
	PublishTaskEnvelope(ctx context.Context, pool string, env *helixv1.TaskEnvelope) error
	// IsConnected reports whether the NATS connection is up (logged by GET /readyz).
	IsConnected() bool
	// IsClosed reports whether the connection is permanently closed (fails GET /healthz).
	IsClosed() bool
}

const (
	streamName      = "HELIX_TASKS"
	streamSubjects  = "helix.tasks.dispatch.*"
	completionSubj  = "helix.events.completion"
	durableConsumer = "orchestrator-completions"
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
		return nil, fmt.Errorf("dispatch: connect to NATS at %q: %w", redactURL(natsURL), redact.URLError(err, natsURL))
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
func (c *Client) PublishTaskEnvelope(ctx context.Context, pool string, env *helixv1.TaskEnvelope) error {
	data, err := proto.Marshal(env)
	if err != nil {
		return fmt.Errorf("dispatch: marshal TaskEnvelope: %w", err)
	}

	subject := "helix.tasks.dispatch." + pool
	if _, err := c.js.Publish(subject, data); err != nil {
		return fmt.Errorf("dispatch: publish to %q: %w", subject, err)
	}
	return nil
}

// SubscribeCompletions subscribes to helix.events.completion on a durable
// consumer and calls handler for each received TaskResult. The subscription
// runs in a background goroutine; errors from handler are logged via the
// returned error channel. The goroutine exits when ctx is cancelled.
func (c *Client) SubscribeCompletions(ctx context.Context, handler func(result *helixv1.TaskResult) error) error {
	sub, err := c.js.QueueSubscribe(
		completionSubj,
		durableConsumer,
		func(msg *nats.Msg) {
			var result helixv1.TaskResult
			if unmarshalErr := proto.Unmarshal(msg.Data, &result); unmarshalErr != nil {
				// Nak so it can be retried; do not ack malformed messages.
				_ = msg.Nak()
				return
			}
			if handlerErr := handler(&result); handlerErr != nil {
				_ = msg.Nak()
				return
			}
			_ = msg.Ack()
		},
		nats.Durable(durableConsumer),
		nats.ManualAck(),
	)
	if err != nil {
		return fmt.Errorf("dispatch: subscribe to completions: %w", err)
	}

	go func() {
		<-ctx.Done()
		_ = sub.Unsubscribe()
	}()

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

// redactURL masks the password or token of every server URL in a comma-separated NATS URL list,
// so a connect error never logs the credentials the chart puts in NATS_URL.
func redactURL(servers string) string {
	parts := strings.Split(servers, ",")
	for i, part := range parts {
		server := strings.TrimSpace(part)
		if !strings.Contains(server, "://") {
			server = "nats://" + server // nats.go assumes this; url.Parse would miss the userinfo
		}
		if u, err := url.Parse(server); err == nil {
			if u.User != nil {
				if _, hasPassword := u.User.Password(); !hasPassword {
					u.User = url.User("xxxxx") // token auth: the username is the secret
				}
			}
			parts[i] = u.Redacted()
		} else {
			parts[i] = "<unparseable NATS URL>"
		}
	}
	return strings.Join(parts, ",")
}
