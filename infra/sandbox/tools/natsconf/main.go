// Command natsconf reproduces the SBX-02 NATS startup failure with the real nats-server
// config parser. It uses only synthetic random tokens and prints counts, never a token.
//
// It is a separate module so the repository's own build, vet and lint never see it.
// It needs network access once, to fetch nats-server for its parser:
//
//	cd infra/sandbox/tools/natsconf && go run .
package main

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"math/big"
	"os"

	"github.com/nats-io/nats-server/v2/conf"
)

// cfg is the shape of infra/sandbox/nats/nats.conf: the token is a $VAR reference.
const cfg = "authorization {\n  token: $NATS_TOKEN\n}\n"

const (
	letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
	alnum   = letters + "0123456789"
	samples = 100000
)

func parses(token string) bool {
	os.Setenv("NATS_TOKEN", token)
	m, err := conf.Parse(cfg)
	if err != nil {
		return false
	}
	auth, _ := m["authorization"].(map[string]interface{})
	got, _ := auth["token"].(string)
	return got == token
}

func pick(set string) byte {
	i, err := rand.Int(rand.Reader, big.NewInt(int64(len(set))))
	if err != nil {
		panic(err)
	}
	return set[i.Int64()]
}

func main() {
	var hexFail, hexDigitFirst, hexDigitFirstFail, hexLetterFirstFail int
	for i := 0; i < samples; i++ {
		b := make([]byte, 24)
		if _, err := rand.Read(b); err != nil {
			panic(err)
		}
		tok := hex.EncodeToString(b)
		digit := tok[0] >= '0' && tok[0] <= '9'
		if digit {
			hexDigitFirst++
		}
		if !parses(tok) {
			hexFail++
			if digit {
				hexDigitFirstFail++
			} else {
				hexLetterFirstFail++
			}
		}
	}
	fmt.Printf("bare 48-hex tokens:      %d  failed to parse: %d (digit-first %d of %d, letter-first %d)\n",
		samples, hexFail, hexDigitFirstFail, hexDigitFirst, hexLetterFirstFail)

	letterFail := 0
	for i := 0; i < samples; i++ {
		b := make([]byte, 32+i%40)
		b[0] = pick(letters)
		for j := 1; j < len(b); j++ {
			b[j] = pick(alnum)
		}
		if !parses(string(b)) {
			letterFail++
		}
	}
	fmt.Printf("letter-first alnum:      %d  failed to parse: %d\n", samples, letterFail)
	if hexLetterFirstFail != 0 || letterFail != 0 {
		os.Exit(1)
	}
}
