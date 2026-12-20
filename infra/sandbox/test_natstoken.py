"""NATS token contract: nats-server parses `$NATS_TOKEN` as a config value.

Root cause of the intermittent live failure (run 23affeadf6ca): about 7% of random 48-hex
tokens are digit-first and read as a number or exponent (`12e5...`, `7eb9...`), which the
nats-server config parser rejects. With the real parser (nats-server v2.10.29, synthetic
inputs only) 20743 of 300000 random hex tokens failed, all digit-first, none letter-first, and
300000 letter-first alphanumeric tokens of length 32 to 71 all parsed. The contract is
therefore: every generated secret starts with a letter, and the NATS token must.
"""

import json
import re
from pathlib import Path

import audit
import pytest
import runstate
from test_runstate import LOCAL_ENDPOINT, Probe

HERE = Path(__file__).parent
ALIVE = runstate.procinfo.ProcState("present", "100")

# Digit-first shapes observed failing with the real parser, plus digit-first ones that happened
# to parse: validation is deliberately stricter than the parser, so neither may be accepted.
FAILING_SHAPES = [
    "12e5" + "a1" * 22,
    "7eb9a3a21bae" + "0123456789ab" * 3,
    "3983977422eb" + "0123456789ab" * 3,
    "40eb599f2305" + "0123456789ab" * 3,
    "7" * 48,
    "0" * 48,
    "1" + "abcdef0123456789" * 3,
    "9" + "f" * 47,
]


def digit_first_hex():
    """A stand-in for secrets.token_hex that is deterministic, unique per call and digit-first."""
    counter = iter(range(10**6))

    def token_hex(n: int) -> str:
        return (f"{next(counter):06d}" + "7e" * 40)[: 2 * n]

    return token_hex


def env_with(**changes: str) -> dict[str, str]:
    env = audit.generate_env()
    env.update(changes)
    return env


@pytest.mark.parametrize("token", FAILING_SHAPES)
def test_a_digit_first_nats_token_is_rejected_with_the_reason(token):
    errors = audit.validate_env(env_with(HELIX_NATS_TOKEN=token))
    assert any("HELIX_NATS_TOKEN" in e and "start with a letter" in e for e in errors), errors


@pytest.mark.parametrize(
    "token",
    [
        "a" + "0123456789ab" * 4,
        "f" + "1e" * 23 + "1",
        "Zq" + "A1b2" * 11,
        "n" + "7" * 47,
        "abcdefgh" * 6,
    ],
)
def test_a_letter_first_nats_token_is_accepted(token):
    assert audit.validate_env(env_with(HELIX_NATS_TOKEN=token)) == []


@pytest.mark.parametrize("token", ["_" + "a" * 47, "-" + "a" * 47, "." + "a" * 47, " " + "a" * 47])
def test_other_first_characters_are_rejected_too(token):
    assert audit.validate_env(env_with(HELIX_NATS_TOKEN=token))


def test_other_secrets_are_not_forced_letter_first_by_the_nats_rule():
    env = env_with(HELIX_PG_PASSWORD="1" + "a" * 47)
    assert audit.validate_env(env) == []


def test_the_generator_never_produces_a_digit_first_secret_even_for_digit_first_hex(monkeypatch):
    monkeypatch.setattr(audit._secrets, "token_hex", digit_first_hex())
    env = audit.generate_env()
    for name in audit.REQUIRED_SECRETS:
        assert env[name][0] in "abcdef", name
        assert re.fullmatch(r"[a-f][0-9a-f]{47}", env[name]), name
    assert audit.validate_env(env) == []


def test_generated_secrets_are_always_letter_first_48_hex_and_distinct():
    for _ in range(3000):
        env = audit.generate_env()
        values = [env[n] for n in audit.REQUIRED_SECRETS]
        assert all(re.fullmatch(r"[a-f][0-9a-f]{47}", v) for v in values)
        assert len(set(values)) == len(values)
        assert audit.validate_env(env) == []


def test_generator_keeps_full_entropy_in_the_remaining_characters(monkeypatch):
    seen = set()
    for i in range(40):
        monkeypatch.setattr(audit._secrets, "token_hex", lambda n, i=i: f"{i:02x}" * n)
        seen.add(audit.generate_env()["HELIX_NATS_TOKEN"][1:])
    assert len(seen) == 40


def test_a_run_acquired_while_the_rng_returns_digit_first_hex_still_gets_a_valid_env(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(audit._secrets, "token_hex", digit_first_hex())
    run = runstate.acquire(tmp_path / ".local", 111, LOCAL_ENDPOINT, probe=Probe({111: ALIVE}))
    env = audit.parse_env(run.env_file.read_text())
    assert audit.validate_env(env) == []
    assert env["HELIX_NATS_TOKEN"][0].isalpha()


def test_a_hand_edited_env_with_a_digit_first_nats_token_is_refused_before_compose(tmp_path):
    env = env_with(HELIX_NATS_TOKEN="12e5" + "a1" * 22)
    env_file = tmp_path / "sandbox.env"
    env_file.write_text(audit.render_env(env))
    import verify

    errors = verify.env_file_errors(env_file)
    assert any("HELIX_NATS_TOKEN" in e for e in errors)


def test_the_example_env_still_only_complains_about_placeholders():
    env = audit.parse_env((HERE / "sandbox.env.example").read_text())
    errors = audit.validate_env(env)
    assert all("CHANGE_ME" in e or "RUN_ID" in e for e in errors if "HELIX_" in e or "RUN_ID" in e)


# ── the config side of the contract ──


def test_nats_conf_reads_the_token_from_the_environment_variable_and_documents_the_rule():
    text = (HERE / "nats" / "nats.conf").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert re.search(r"^\s*token:\s*\$NATS_TOKEN\s*$", code, re.M)
    assert "letter" in text and "config value" in text


def test_compose_feeds_nats_token_only_from_the_validated_secret():
    overlay = (HERE / "compose.sandbox.yml").read_text()
    assert re.search(r"NATS_TOKEN:\s*\$\{HELIX_NATS_TOKEN:\?", overlay)


def test_the_manifest_is_unaffected():
    assert json.loads((HERE / "seed" / "manifest.json").read_text())["synthetic"] is True
