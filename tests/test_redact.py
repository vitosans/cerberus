import random
import time

import pytest

from cerberus.redact import ADDRESS, HIDDEN, cut, redact

# Invented, and put together here so that no scanner takes them for real ones.
RANDOM = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"  # 36 characters
JWT = f"eyJ{RANDOM}.eyJ{RANDOM}.{RANDOM}"
KEY = "-----BEGIN {0}PRIVATE KEY-----\nMIIabc\ndef==\n-----END {0}PRIVATE KEY-----"
TOKENS = [
    *(
        start + RANDOM
        for start in (
            *("sk-ant-", "sk-ant-api03-", "sk-", "sk-proj-", "github_pat_", "glpat-"),
            *("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "npm_", "pypi-", "hf_", "AIza"),
            *("xoxa-", "xoxb-", "xoxp-", "xoxr-", "xoxs-"),
            *("sk_live_", "rk_live_", "pk_live_"),
        )
    ),
    "AKIA" + "ABCD2345" * 2,
    "ASIA" + "ABCD2345" * 2,
    f"SG.{RANDOM[:22]}.{RANDOM}",
    JWT,
]


@pytest.mark.parametrize("token", TOKENS)
@pytest.mark.parametrize("around", ["{}", "use {} now", '"{}",', "a\\n{}\\nb", "({})"])
def test_known_tokens(token, around):
    assert redact(around.format(token)) == (around.format(HIDDEN), 1)


@pytest.mark.parametrize("kind", ["", "RSA ", "OPENSSH ", "ENCRYPTED "])
def test_private_keys(kind):
    key = KEY.format(kind)

    assert redact(f"a\n{key}\nb") == (f"a\n{HIDDEN}\nb", 1)
    assert redact(f"a {key[:-20]}") == (f"a {HIDDEN}", 1)
    assert redact(f"{key} and {key}") == (f"{HIDDEN} and {HIDDEN}", 2)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"Authorization: Bearer {RANDOM}", f"Authorization: Bearer {HIDDEN}"),
        (f'"authorization": "Basic {RANDOM}=="', f'"authorization": "Basic {HIDDEN}"'),
        (f"Authorization: {RANDOM}", f"Authorization: {HIDDEN}"),
        ("Authorization: Bearer abcdefghijklmnop", f"Authorization: Bearer {HIDDEN}"),
        (f"-H 'authorization: token {RANDOM}'", f"-H 'authorization: token {HIDDEN}'"),
        (f"with bearer {RANDOM}.", f"with bearer {HIDDEN}"),
        (f"Basic {RANDOM}", f"Basic {HIDDEN}"),
        (f"token {RANDOM}", f"token {HIDDEN}"),
        ("postgres://bob:pw@db/x", f"postgres://bob:{HIDDEN}@db/x"),
        ("redis://:p:w@d@db:1/x", f"redis://:{HIDDEN}@db:1/x"),
        ("https://u:pw@example.com/x", f"https://u:{HIDDEN}@example.com/x"),
        ("password=hunter22 next", f"password={HIDDEN} next"),
        ("DB_PASSWORD = 'two words' next", f"DB_PASSWORD = '{HIDDEN}' next"),
        ('{"password": "a\\"bcdef", "n": 1}', f'{{"password": "{HIDDEN}", "n": 1}}'),
        ('{\\"apiKey\\":\\"abcdef\\"}', f'{{\\"apiKey\\":\\"{HIDDEN}\\"}}'),
        ("client_secret: abc123def\nx: 1", f"client_secret: {HIDDEN}\nx: 1"),
        ("TOKEN=abcdef\\nNEXT=1", f"TOKEN={HIDDEN}\\nNEXT=1"),
        ("**Password:** hunter22", f"**Password:** {HIDDEN}"),
        ("password: `hunter22`", f"password: `{HIDDEN}`"),
        ('password="unfinished val', f'password="{HIDDEN}'),
        ("password=ab@example.com", f"password={HIDDEN}"),
        ("Mail bob.o+x@mail.example.com.", f"Mail {ADDRESS}."),
        ("<bob@163.com>", f"<{ADDRESS}>"),
        ("git@github.com:org/repo.git", f"{ADDRESS}:org/repo.git"),
        ("git@server:org/repo.git", f"{ADDRESS}:org/repo.git"),
    ],
)
def test_values_in_context(text, expected):
    assert redact(text) == (expected, 1)


@pytest.mark.parametrize(
    "name",
    [
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "API-KEY",
        "accessKey",
        "access_key",
        "private-key",
        "PRIVATE_KEY",
        "clientSecret",
        "client-secret",
        "credential",
        "credentials",
        "AWS_SECRET_ACCESS_KEY",
        "MY_TOKEN_2",
    ],
)
@pytest.mark.parametrize("form", ["{}={}", "{}: {}", '"{}": "{}"', "{} := '{}'"])
def test_assigned_names(name, form):
    assert redact(form.format(name, "s3cr3t")) == (form.format(name, HIDDEN), 1)


@pytest.mark.parametrize(
    "text",
    [
        "b0241755ccab927fdc6d07b3e9a0048bd297b8cd",
        "550e8400-e29b-41d4-a716-446655440000",
        "rollout-2026-12-25T10-00-00-550e8400-e29b-41d4-a716-446655440000.jsonl",
        "/invented/repo/src/cerberus/adapters/conversation_reader.py:120",
        "node_modules/@types/node/index.d.ts and assets/icon@2x.png",
        "pkg/mod/example.com/lib@v1.2.3/file.go",
        "https://example.com:8080/a/b?page=2#part and http://localhost:3000/x@y",
        "lodash@4.17.21 react@19.0.0-rc.1 v1.2.3",
        "internationalization antidisestablishmentarianism",
        "the token is used to sign in, and the password is asked for",
        "token internationalization and basic authentication-configuration",
        "basic src/cerberus/adapters/base.py",
        "password=abc token:",
        "Secret:\nnothing to see here",
        "max_tokens: 200000",
        "task-management-board risk-assessment-document sk-learn-tutorial-pages",
        "npm_config_registry hf_hub_download_with_progress pypi-publish-to-index",
        "@pytest.fixture and a @ b",
        "-----BEGIN CERTIFICATE-----\nMIIabc\n-----END CERTIFICATE-----",
        f"password={HIDDEN}) {HIDDEN} {ADDRESS} token: '{ADDRESS}'",
        f"Authorization: Bearer {HIDDEN} https://u:{HIDDEN}@example.com",
        "",
    ],
)
def test_ordinary_text_stays(text):
    assert redact(text) == (text, 0)


def test_a_second_time_changes_nothing():
    pieces = [
        *TOKENS,
        *(HIDDEN, ADDRESS, RANDOM, "password", "token", "secret", "Bearer", "Basic"),
        *("Authorization", "=", ":", ": ", "'", '"', "\\", "\\n", "\n", " ", "@", "."),
        *("://", "/", "a", "bob@example.com", "-", "_", "**", "`", KEY.format("RSA ")),
        *("-----BEGIN PRIVATE KEY-----", "[", "]", "1"),
    ]
    rng = random.Random(1)
    for _ in range(20_000):
        text = "".join(rng.choices(pieces, k=rng.randint(2, 9)))
        once, _ = redact(text)
        assert redact(once) == (once, 0), repr(text)


@pytest.mark.parametrize(
    "unit",
    [
        "a",
        "1",
        "-",
        "_",
        ".",
        ":",
        "=",
        "@",
        "/",
        '"',
        "\\",
        "[",
        "a=",
        "eyJ",
        "eyJ-",
        "eyJa.",
        "-----BEGIN",
        "-----BEGIN|PRIVATE|KEY-----",
        "a@",
        "a@a.",
        "a.a@",
        "://",
        "://a:",
        "://a:a@",
        "token",
        "token=",
        'token="',
        "token='",
        "token:|",
        "password",
        'api_key"',
        "secret=a|",
        "Bearer|",
        "Authorization:",
        "Authorization:|a|",
        "basic|a",
        "sk-",
        "sk-a-",
        "sk-ant-",
        "SG.",
        "SG.a",
        "xoxb-",
        "AKIA",
        "ghp_",
        "ghs_a.",
        "|",
    ],
)
def test_time_grows_linearly(unit):
    unit = unit.replace("|", " ")
    text = unit * (2_000_000 // len(unit))

    start = time.perf_counter()
    redact(text)
    redact(text + " token password secret Bearer eyJ @ :// PRIVATE KEY")
    cut(text, 1_999_000)

    assert time.perf_counter() - start < 10


def test_cut_leaves_short_text_whole():
    assert cut("one two", 7) == ("one two", False)
    assert cut("", 5) == ("", False)


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("one two three", 9, "one two…"),
        ("one two three", 8, "one two…"),
        ("one two three", 7, "one…"),
        ("one\ntwo", 6, "one…"),
        ("x" * 50, 20, f"{HIDDEN}…"),
        ("x" * 50, 5, "…"),
        ("one " + "x" * 500, 300, f"one {HIDDEN}…"),
        ("one " + "x" * 500, 100, "one…"),
    ],
)
def test_cut_drops_a_partial_word(text, limit, expected):
    assert cut(text, limit) == (expected, True)


@pytest.mark.parametrize("secret", [TOKENS[0], "bob.builder@example.com", "z" * 300])
@pytest.mark.parametrize("limit", [100, 400])
def test_cut_never_leaves_part_of_a_secret(secret, limit):
    for offset in range(limit + 1):
        text = ("ab " * limit)[:offset] + " " + secret + " end" * 20

        found, was_cut = cut(text, limit)

        assert was_cut is (len(text) > limit)
        assert len(found) <= limit
        assert secret in found or secret[:3] not in found
