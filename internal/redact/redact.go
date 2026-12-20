// Package redact strips connection-string credentials from errors before they are logged.
package redact

import "strings"

const (
	urlMask    = "<redacted-url>"
	secretMask = "***"
)

type redacted struct {
	msg string
	err error
}

func (e *redacted) Error() string { return e.msg }
func (e *redacted) Unwrap() error { return e.err }

// URLError returns err with every copy of rawURL, and of the user:password part inside it, masked.
// Standard-library and driver parse errors quote the whole input, credentials included.
// The returned error keeps err in its chain, so errors.Is and errors.As still work.
func URLError(err error, rawURL string) error {
	if err == nil || rawURL == "" {
		return err
	}
	msg := strings.ReplaceAll(err.Error(), rawURL, urlMask)
	if _, rest, ok := strings.Cut(rawURL, "://"); ok {
		if at := strings.LastIndex(rest, "@"); at > 0 {
			userinfo := rest[:at]
			if _, pw, hasPw := strings.Cut(userinfo, ":"); hasPw && pw != "" {
				msg = strings.ReplaceAll(msg, pw, secretMask)
			}
			msg = strings.ReplaceAll(msg, userinfo, secretMask)
		}
	}
	return &redacted{msg: msg, err: err}
}
