// Package redact strips connection-string credentials from errors before they are logged.
package redact

import (
	"net/url"
	"sort"
	"strconv"
	"strings"
)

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

// URLError returns err with every copy of rawURL masked, along with the user:password part,
// the password (raw and percent-decoded) and any credential-like query value inside it.
// rawURL may be a comma-separated server list (NATS_URL); each entry is masked on its own,
// because drivers quote the single entry that failed to parse.
// The returned error keeps err in its chain, so errors.Is and errors.As still work.
func URLError(err error, rawURL string) error {
	if err == nil || rawURL == "" {
		return err
	}
	type mask struct{ secret, with string }
	var masks []mask
	for _, part := range append([]string{rawURL}, strings.Split(rawURL, ",")...) {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		for _, s := range withQuoted(part) {
			masks = append(masks, mask{s, urlMask})
		}
		for _, secret := range secrets(part) {
			for _, s := range withQuoted(secret) {
				masks = append(masks, mask{s, secretMask})
			}
		}
	}
	// Longest first, so a URL is masked whole before its password is masked inside it.
	sort.SliceStable(masks, func(i, j int) bool { return len(masks[i].secret) > len(masks[j].secret) })
	msg := err.Error()
	for _, m := range masks {
		if m.secret != "" {
			msg = strings.ReplaceAll(msg, m.secret, m.with)
		}
	}
	return &redacted{msg: msg, err: err}
}

// secrets returns the credential substrings of one URL without requiring it to parse.
func secrets(raw string) []string {
	// NATS and MinIO accept addresses without a scheme, which can still carry user:password@.
	_, rest, ok := strings.Cut(raw, "://")
	if !ok {
		rest = raw
	}
	authority, tail := rest, ""
	if i := strings.IndexAny(rest, "/?#"); i >= 0 {
		authority, tail = rest[:i], rest[i:]
	}
	var out []string
	// A raw '/', '?' or '#' in a password ends the authority early, and parsers then quote only
	// the piece before it (url.Parse drops a '#' fragment first), so mask that piece too.
	if strings.Contains(tail, "@") && (!strings.Contains(authority, "@") || tail[0] == '#') {
		out = append(out, authority)
		if _, pw, hasPw := strings.Cut(authority, ":"); hasPw {
			out = append(out, withDecoded(pw)...)
		}
	}
	if at := strings.LastIndex(authority, "@"); at > 0 {
		userinfo := authority[:at]
		out = append(out, userinfo)
		if _, pw, hasPw := strings.Cut(userinfo, ":"); hasPw {
			out = append(out, withDecoded(pw)...)
		} else {
			out = append(out, withDecoded(userinfo)...) // token-only userinfo
		}
	}
	if _, query, ok := strings.Cut(tail, "?"); ok {
		query, _, _ = strings.Cut(query, "#")
		for _, kv := range strings.Split(query, "&") {
			k, v, _ := strings.Cut(kv, "=")
			if v != "" && sensitiveKey(k) {
				out = append(out, withDecoded(v)...)
			}
		}
	}
	return out
}

// withQuoted adds the %q form of s: errors such as url.Error quote their input, which escapes a
// '"' or '\' and would otherwise defeat the match.
func withQuoted(s string) []string {
	if q := strconv.Quote(s); q[1:len(q)-1] != s {
		return []string{s, q[1 : len(q)-1]}
	}
	return []string{s}
}

func withDecoded(s string) []string {
	out := []string{s}
	if d, err := url.PathUnescape(s); err == nil && d != s {
		out = append(out, d)
	}
	if d, err := url.QueryUnescape(s); err == nil && d != s {
		out = append(out, d)
	}
	return out
}

func sensitiveKey(k string) bool {
	k = strings.ToLower(k)
	for _, s := range []string{"pass", "pwd", "secret", "token", "key", "auth", "cred"} {
		if strings.Contains(k, s) {
			return true
		}
	}
	return false
}
