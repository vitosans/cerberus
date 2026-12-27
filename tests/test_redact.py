import random
import time

import pytest

from cerberus import secret_patterns
from cerberus.redact import ADDRESS, HIDDEN, cut, read_length, redact, shorten
from cerberus.terminal_codes import without_codes, without_codes_up_to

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
    *(
        start + RANDOM
        for start in (
            *("sk_test_", "rk_test_", "whsec_", "xapp-", "xoxc-", "GOCSPX-", "ya29."),
            *("1//0", "hvs.", "glrt-", "dop_v1_", "shpat_", "xai-", "gsk_", "nvapi-"),
            *(
                "lin_api_",
                "dckr_pat_",
                "glsa_",
                "figd_",
                "ntn_",
                "sb_secret_",
                "shpss_",
            ),
            *("lin_oauth_", "pplx-", "r8_", "PMAK-", "ATATT3", "gldt-"),
        )
    ),
    *(start + "0a1b2c3d" * 4 for start in ("dapi", "sbp_", "rubygems_")),
    "AGE-SECRET-KEY-1" + "ABCD2345" * 4,
]
AWS_ID, AWS_SECRET = "AKIA" + "ABCD2345" * 2, "aB3/E5+G7h" * 4


@pytest.mark.parametrize("token", TOKENS)
@pytest.mark.parametrize(
    "around", ["{}", "use {} now", '"{}",', "a\\n{}\\nb", "({})", "%3D{}"]
)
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
        # Typed declarations
        ('const password: string = "s3cr3t"', f'const password: string = "{HIDDEN}"'),
        ("password: str = 's3cr3t'", f"password: str = '{HIDDEN}'"),
        ("password: str | None = 's3cr3t'", f"password: str | None = '{HIDDEN}'"),
        ('token: Optional[str] = "s3cr3t"', f'token: Optional[str] = "{HIDDEN}"'),
        ('var password string = "s3cr3t"', f'var password string = "{HIDDEN}"'),
        ('secret: Vault.Item = "s3cr3t"', f'secret: Vault.Item = "{HIDDEN}"'),
        (
            "password: hunter22 user=administrator",
            f"password: {HIDDEN} user=administrator",
        ),
        # Other names
        ("DB_PASS=s3cr3t", f"DB_PASS={HIDDEN}"),
        ("ENCRYPTION_KEY=s3cr3t", f"ENCRYPTION_KEY={HIDDEN}"),
        ("SIGNING_KEY: s3cr3t", f"SIGNING_KEY: {HIDDEN}"),
        ("NPM_AUTH=s3cr3t", f"NPM_AUTH={HIDDEN}"),
        ("passphrase: s3cr3t", f"passphrase: {HIDDEN}"),
        ("AccountKey=s3cr3t;x", f"AccountKey={HIDDEN}"),
        ("client-key-data: s3cr3t", f"client-key-data: {HIDDEN}"),
        ("auth_key=s3cr3t", f"auth_key={HIDDEN}"),
        ("//npm.example.com/:_auth=s3cr3t", f"//npm.example.com/:_auth={HIDDEN}"),
        ('{"auth":"Ym9iOnMzY3IzdA=="}', f'{{"auth":"{HIDDEN}"}}'),
        # Commands
        ("curl -u bob:pw https://x", f"curl -u bob:{HIDDEN} https://x"),
        ("curl --user 'bob:two w' x", f"curl --user 'bob:{HIDDEN}' x"),
        ("curl -b 'x=abc; y=d' u", f"curl -b '{HIDDEN}' u"),
        ("tool --password s3cr3t -v", f"tool --password {HIDDEN} -v"),
        ("tool --db-token 's3cr3t' -v", f"tool --db-token '{HIDDEN}' -v"),
        ("tool --secret s3cr3t", f"tool --secret {HIDDEN}"),
        ("tool --api-key s3cr3t", f"tool --api-key {HIDDEN}"),
        # Headers
        ("Cookie: a=b; c=d\nx", f"Cookie: {HIDDEN}\nx"),
        ("-H 'Set-Cookie: a=b; Path=/' x", f"-H 'Set-Cookie: {HIDDEN}' x"),
        ("Authorization: Custom ab cd\nx", f"Authorization: {HIDDEN}\nx"),
        ("-H 'Authorization: abc' x", f"-H 'Authorization: {HIDDEN}' x"),
        (
            'Authorization: Digest username="bob", response="0a1b"\nx',
            f"Authorization: Digest {HIDDEN}\nx",
        ),
        # Files and statements
        (
            "machine example.com login bob password pw\nx",
            f"machine example.com login bob password {HIDDEN}\nx",
        ),
        (
            "machine h\n  login b\n  password pw",
            f"machine h\n  login b\n  password {HIDDEN}",
        ),
        ("CREATE ROLE b PASSWORD 'p w';", f"CREATE ROLE b PASSWORD '{HIDDEN}';"),
        ("USER b IDENTIFIED BY 'pw';", f"USER b IDENTIFIED BY '{HIDDEN}';"),
        ('environ["API_KEY"] = "s3cr3t"', f'environ["API_KEY"] = "{HIDDEN}"'),
        ('"tokens":["s3cr3t","other1"]', f'"tokens":[{HIDDEN}]'),
        (
            "AWS Secret Access Key [None]: s3cr3t",
            f"AWS Secret Access Key [None]: {HIDDEN}",
        ),
        (
            '\\\\\\"password\\\\\\":\\\\\\"s3cr3t\\\\\\",',
            f'\\\\\\"password\\\\\\":\\\\\\"{HIDDEN}\\\\\\",',
        ),
        (
            "- name: DB_PASSWORD\n  value: s3cr3t",
            f"- name: DB_PASSWORD\n  value: {HIDDEN}",
        ),
        (
            '{"name": "DB_PASS", "value": "s3cr3t"}',
            f'{{"name": "DB_PASS", "value": "{HIDDEN}"}}',
        ),
        *(
            (
                f"https://x/?a=1&{name}={RANDOM}&b=2",
                f"https://x/?a=1&{name}={HIDDEN}&b=2",
            )
            for name in ("key", "sig", "code", "X-Amz-Signature")
        ),
        (
            f"https://hooks.slack.com/services/T0/B0/{RANDOM}",
            f"https://hooks.slack.com/services/{HIDDEN}",
        ),
        (
            f"https://discord.com/api/webhooks/123/{RANDOM}",
            f"https://discord.com/api/webhooks/{HIDDEN}",
        ),
        # Where a value ends, and where it only seems to
        ("PASSWORD=abcdef'rest next", f"PASSWORD={HIDDEN} next"),
        (f"password={HIDDEN}realvalue", f"password={HIDDEN}"),
        ('if password == "s3cr3t":', f'if password == "{HIDDEN}":'),
        # Colours and invisible characters
        (f"\x1b[32mghp_{RANDOM}\x1b[0m", HIDDEN),
        (f"\\u001b[1mghp_{RANDOM}", HIDDEN),
        (f"\x1b[1mhf_{RANDOM}", HIDDEN),
        (f"\x1b]8;;x\x07npm_\u200b{RANDOM}", HIDDEN),
        (f"xyzghp_{RANDOM}", f"xyz{HIDDEN}"),
        ("password\x1b[0m: s3cr3t", f"password: {HIDDEN}"),
        ("pass\u200bword: s3cr3t", f"password: {HIDDEN}"),
    ],
)
def test_values_in_context(text, expected):
    assert redact(text) == (expected, 1)


BODY = "MIIE" + RANDOM * 2
BEGIN, END = "-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"
WRAPPINGS = [
    *("\n", "\r\n", "\\n", "\\\\\\\\n", '",\n  "', "' +\n '", "\\u000a", "\\\\u000D"),
    *("%0A", "%0d%0a", "<br>", "<br />\n", "&#10;", " ", "", "\n> ", "\n     2\t"),
]


@pytest.mark.parametrize("wrapping", WRAPPINGS)
def test_a_wrapped_private_key(wrapping):
    whole = wrapping.join([BEGIN, BODY, BODY, END])
    unfinished = wrapping.join([BEGIN, BODY, BODY])

    assert redact(f"a {whole} b") == (f"a {HIDDEN} b", 1)
    assert redact(f"a {unfinished}") == (f"a {HIDDEN}", 1)


@pytest.mark.parametrize(
    "text", [f"{BEGIN}::odd::{BODY}{END}", f"{BEGIN}\nProc-Type: 4,ENCRYPTED\n\n{BODY}"]
)
def test_a_private_key_after_something_else(text):
    assert redact(text) == (HIDDEN, 1)


PREFIXES = ["-", "+", "12 | ", "\u2502 ", "// ", "a/b.pem:3:", "a/b.pem-3-", "; "]


@pytest.mark.parametrize("prefix", PREFIXES)
def test_an_unfinished_private_key_after_any_prefix(prefix):
    text = f"\n{prefix}".join([BEGIN, BODY, BODY])

    assert redact(f"a {text}") == (f"a {HIDDEN}", 1)
    assert shorten(f"a {text}", 300, one_line=True).text == f"a {HIDDEN}"


@pytest.mark.parametrize("header", ["Version: x", "X-Other: y\nComment: z"])
def test_an_unfinished_private_key_after_headers(header):
    assert redact(f"{BEGIN}\n| {header}\n|\n| {BODY}") == (HIDDEN, 1)


def test_a_key_far_after_talk_of_one_is_not_looked_for():
    text = f"{BEGIN} starts a key.{' More words.' * 40} {BODY}"

    assert redact(text) == (text, 0)


def test_an_ssh2_private_key():
    begin, end = (
        f"---- {word} SSH2 ENCRYPTED PRIVATE KEY ----" for word in ("BEGIN", "END")
    )
    key = f'{begin}\nComment: "x"\n{BODY}\n{end}'

    assert redact(f"a\n{key}\nb") == (f"a\n{HIDDEN}\nb", 1)
    assert redact(f"a\n{begin}\n{BODY}") == (f"a\n{HIDDEN}", 1)
    assert redact(f"{begin} starts one") == (f"{begin} starts one", 0)


def test_a_putty_private_key():
    before = "PuTTY-User-Key-File-3: ssh-rsa\nEncryption: none\nPublic-Lines: 1\nAA\n"
    key = f"Private-Lines: 2\n{BODY}\n{BODY}"

    whole = f"{before}{key}\nPrivate-MAC: {'0a1b' * 16}\nb"
    assert redact(whole) == (f"{before}{HIDDEN}\nb", 1)
    assert redact(before + key) == (before + HIDDEN, 1)
    talk = "Private-Lines: 8 says how many follow, and Private-MAC: is last"
    assert redact(talk) == (talk, 0)


KUBERNETES = [
    "- name: DB_PASSWORD\n  value: {}",
    "- name: DB_PASSWORD\r\n  value: {}",
    "- name: DB_PASSWORD value: {}",
    '{{"name":"DB_PASSWORD","value":"{}"}}',
    '{{"name":"DB_PASSWORD",\n  "value":"{}"}}',
    "+- name: DB_PASSWORD\n+  value: {}",
    "-  - name: DB_PASSWORD\n-    value: {}",
    '+ "name": "DB_PASSWORD",\n+ "value": "{}"',
    # As grep numbers lines
    "12:  - name: DB_PASSWORD\n13:    value: {}",
    "12:  - name: DB_PASSWORD\n13-    value: '{}'",
    "a/b-1.yaml:12:- name: DB_PASSWORD\na/b-1.yaml:13:  value: {}",
    "a/b-1.yaml:12:- name: DB_PASSWORD\na/b-1.yaml-13-  value: {}",
]


@pytest.mark.parametrize("form", KUBERNETES)
def test_a_value_named_beside_it(form):
    text = form.format("s3cr3t")

    assert redact(text) == (form.format(HIDDEN), 1)
    expected = " ".join(form.format(HIDDEN).split())
    assert shorten(text, 300, one_line=True).text == expected


@pytest.mark.parametrize("escape", ["\x1b", "\\u001b", "\\033", "\\x1b"])
def test_a_character_set_code_does_not_split_a_secret(escape):
    assert redact(f"{escape}(Bghp_{RANDOM}") == (HIDDEN, 1)
    text = f"password{escape}(B{escape}[m: s3cr3t"
    assert redact(text) == (f"password: {HIDDEN}", 1)


# With {} for the value, which is all that is hidden.
FORMS = [
    # Names
    *("db_pass: {}", "signing_key={}", "encryption_key: {}", "encryptionKey: '{}'"),
    *('{{"pass": "{}"}}', "pass: '{}'", "ansible_become_pass: {}", "dbPass = '{}'"),
    *("DB_PASS_PROD={}", "ENC_KEY_V1={}", "PASS={}", "PGPASS={}", "PRIMARY_KEY={}"),
    *("PASS: {}", "PGPASS: {}", "  PASS: '{}'", '{{"PASS": "{}"}}', "PASS : {} # x"),
    # The value after a space or a comma
    "aws configure set aws_secret_access_key {}",
    "aws configure set profile.x.aws_secret_access_key '{}' --profile x",
    "npm config set //registry.example.com/:_authToken {}",
    *("tool --access-key {} -v", "tool --secret-key {}", "tool --pass {}"),
    *("ENV API_KEY {}", "set -x API_KEY {}", "set -gx DB_PASSWORD '{}'"),
    *("define('DB_PASSWORD', '{}');", 'define("AUTH_KEY","{}");'),
    # curl
    *("curl -ubob:{} https://x", "curl -sSu bob:{} https://x", "curl -U bob:{} x"),
    *("curl --proxy-user bob:{} x", "curl -s \\\n  -kubob:{} x", "tool -U bob:{} x"),
    "curl -sSu 'bob:{}' https://x",
    *(
        "curl.exe -ubob:{} https://x",
        "curl.exe -sSu 'bob:{}' x",
        "curl.exe -u bob:{} x",
    ),
    # Beside code
    *('password = SecretStr("{}")', 'password: SecretStr = pydantic.SecretStr("{}")'),
    *('let token = String::from("{}");', 'password = os.getenv("X", "{}")'),
    *('secret = os.environ.get("X", "{}")', "const token = process.env.X || '{}';"),
    "password: process.env.DB_X ?? '{}',",
    "const token = process.env['X'] || '{}';",
    "const token = import.meta.env.VITE_X || '{}';",
    "password: import.meta.env['X'] ?? '{}',",
    # Quotes
    *('password = """{}"""', "password = '''{}'''", "PASSWORD=$'{}'"),
    "tool --password $'{}'",
    # An option is never code
    *("--password={}", "--db-token={}", "tool --secret={} -v"),
]


@pytest.mark.parametrize("form", FORMS)
def test_more_forms(form):
    assert redact(form.format("s3cr3tX9")) == (form.format(HIDDEN), 1)


@pytest.mark.parametrize("name", ["key", "code"])
@pytest.mark.parametrize(
    "words", ["correct-horse-battery-staple", "documentation-page"]
)
def test_words_in_an_address_are_hidden_too(name, words):
    text = f"https://x/?{name}={{}}&b=2"

    assert redact(text.format(words)) == (text.format(HIDDEN), 1)


@pytest.mark.parametrize("name", ["--password", "--db-token"])
@pytest.mark.parametrize("value", ["abc(def)", "abc[def]", "string"])
@pytest.mark.parametrize("between", ["=", " "])
def test_the_value_of_an_option_is_never_code(name, between, value):
    before = f"tool {name}{between}"

    assert redact(f"{before}{value} -v") == (f"{before}{HIDDEN} -v", 1)


def test_a_telegram_address():
    text = "https://api.telegram.org/bot{}/getMe"

    token = f"123456789:{RANDOM[:35]}"
    assert redact(text.format(token)) == (text.format(HIDDEN), 1)


def test_two_users_of_one_command():
    text = "curl -ubob:{0} -Uann:{0} https://x"

    assert redact(text.format("s3cr3t")) == (text.format(HIDDEN), 2)


def test_talk_of_a_key_before_a_key_stays():
    text = f"A {BEGIN} line starts it:\n"

    assert redact(f"{text}{BEGIN}\n{BODY}\n{END}") == (text + HIDDEN, 1)


@pytest.mark.parametrize(
    ("before", "value"),
    [
        *(
            ("password=", value)
            for value in (
                "hunt(er2x",
                "abc[def9",
                "hunt(er)2x",
                "hunt[er]2x",
                "ab(cd]ef",
            )
        ),
        *(("password = ", value) for value in ("hunt(er2x", "a.b(c)d", "a(b[c)")),
        *(("PASSWORD=", value) for value in ("abc[def9", "abc(def)", "abc[def]")),
        *(("export DB_TOKEN_2=", value) for value in ("abc(def)", "string;")),
        *(("--password ", value) for value in ("abc(def)", "abc[def]", "string")),
        ("Authorization: ", "abc(def"),
        ("password=", "x9k2m4p7(ab)"),
        ("password: ", "a1b2c3d4[xyz]"),
    ],
)
def test_a_value_that_only_looks_like_code(before, value):
    assert redact(before + value) == (before + HIDDEN, 1)


@pytest.mark.parametrize(
    "text",
    [
        f"{AWS_ID},{AWS_SECRET}",
        f'"{AWS_ID}","{AWS_SECRET}"',
        f"{AWS_ID}\n{AWS_SECRET}",
        f"{AWS_SECRET}\t{AWS_ID}",
    ],
)
def test_an_aws_secret_beside_its_id(text):
    expected = text.replace(AWS_ID, HIDDEN).replace(AWS_SECRET, HIDDEN)

    assert redact(text) == (expected, 2)
    assert redact(AWS_SECRET) == (AWS_SECRET, 0)


def test_a_lone_surrogate_can_be_written():
    text, count = redact("a\ud800b")

    assert (text.encode(), count) == ("a\ufffdb".encode(), 0)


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
        "tokens = 50_000",
        "token_count: 123456",
        "max_tokens: int = 100000",
        "max_tokens = config.max_tokens",
        "use crate::token::Token;",
        "if password == confirm_password:",
        "token = secrets.token_hex(16)",
        "password = os.environ['API_KEY']",
        "password = request.form['password']",
        "password = get(a, b[0], c()); token = Token::new(x), 1",
        "f(password=read(path), token=tokens[i])",
        "PASSWORD = os.environ['API_KEY']",
        f"{BEGIN}\nis how such a file starts",
        f"Look for '{BEGIN}', and then stop.",
        "password: string; secret: boolean, token: object",
        "sk-toggleable__content-label-arrow",
        "Basic AuthenticationMiddleware token RefreshTokenProvider",
        "a -----BEGIN RSA PRIVATE KEY----- line starts a key",
        "PRIMARY_KEY(id) sort_key=created passing=everything",
        '"auth": "short" "auth": "none-of-the-above"',
        "docker run -u 1000:1000 --user app:8080 x",
        "cookie: a small biscuit",
        "git checkout -b feature/one",
        "the machine learning login password screen",
        "https://x/?key=short&code=1234&sort=abcdefghijklmnop",
        "https://hooks.slack.com/services/",
        "--password-file is an option, --token -v",
        "name: DB_HOST\n  value: example",
        "authorization: string;",
        "AUTHORIZATION = re.compile(pattern)",
        '{"refreshToken": False}',
        "1//0 ya29. hvs. whsec_ sk_test_ xapp- glrt-",
        "task-management-board risk-assessment-document sk-learn-tutorial-pages",
        "npm_config_registry hf_hub_download_with_progress pypi-publish-to-index",
        "@pytest.fixture and a @ b",
        # Near what the newer patterns look for
        "Authorization: Bearer $TOKEN",
        "curl -H 'Authorization: token ${GITHUB_TOKEN}' https://x",
        "tool --two-pass encoding --first-pass results --second-pass results",
        "tool --multi-pass analysis --single-pass output.o --no-pass somehost",
        "ENV TOKEN_URL https://example.com/token",
        "ENV API_KEY_FILE /run/secrets/key",
        "ENV AWS_SECRET_ACCESS_KEY_FILE /run/secrets/key",
        "npm config set token_ttl 3600000 and set -x TOKEN_LENGTH 1234567",
        "define('SECRET_PATH', '/run/secrets')",
        "token = import.meta.env.VITE_TOKEN;",
        "12:- name: DB_HOST\n13:  value: example",
        "    --- PASS: TestSomething/case_2 (0.00s)\nPASS: everything.",
        '<input name="password" placeholder="Enter it here">',
        "PRIMARY_KEY=customer CACHE_KEY: user-profile MAX_KEY = 1000000",
        "SORT_KEY='created' PARTITION_KEY=\"region\" FOREIGN_KEY=account_id",
        "MAX_KEY_LENGTH=4096000 SSH_KEY_PATH=/etc/ssh/key PASS_COUNT=1234567",
        "--- PASS: TestSomething (0.00s) PASS: everything",
        "bypass: everything compass=northward passes: seventeen",
        "public_key: something dict_key=something keyboard: something",
        "aws configure set region eu-west-1x",
        "npm config set registry https://registry.example.com",
        "ENV NODE_VERSION 20.10.0 and set -x PATH /usr/local/bin",
        "define('WP_DEBUG_LOG', 'some/where')",
        "curl -XPUT http://example.com:9200/index -HUser-Agent:something",
        "java -Dsun.option:value -unit:something",
        "name = String::from('something'); x = os.getenv('HOME', '/home/x')",
        "token = process.env.API_TOKEN;",
        "token = os.getenv('TOKEN', '')",
        'password = """"""',
        "dapi_client_for_the_database_and_more rubygems_version_requirement_for_all",
        "configd_something_with_a_long_name pplx- r8_ ntn_ sbp_ PMAK- figd_ glsa_",
        "https://example.com/bot123:short/ and /bots/123456789",
        "first_pass = something render_pass: shadowmap second_pass = 'the rest'",
        f"{BEGIN} was removed in {'0a1b2c3d' * 5}, or in {'0a1b2c3d' * 8}.",
        "f(B x) \\033 and u001b(B",
        "-----BEGIN CERTIFICATE-----\nMIIabc\n-----END CERTIFICATE-----",
        f"password={HIDDEN}) {HIDDEN} {ADDRESS} token: '{ADDRESS}'",
        f"Authorization: Bearer {HIDDEN} https://u:{HIDDEN}@example.com",
        "",
    ],
)
def test_ordinary_text_stays(text):
    assert redact(text) == (text, 0)


@pytest.mark.parametrize(
    "text",
    [
        *("ENV VAULT_SECRET_ID {}", "set -gx VAULT_SECRET_ID {}", "vault_secret_id {}"),
        *("define('SECRET_ID', '{}')", "npm config set vault_secret_id {}"),
        *("ENV SECRET_KEY_ID {}", "aws configure set aws_secret_access_key_id '{}'"),
        *("vault_secret_id '{}'", "ENV TOKEN_ID {}", "DB_PASS_ID={}"),
    ],
)
def test_the_id_of_a_secret_is_one(text):
    assert redact(text.format(RANDOM)) == (text.format(HIDDEN), 1)


@pytest.mark.parametrize(
    "text",
    [
        *("aws configure set aws_access_key_id {}", "ENV AWS_ACCESS_KEY_ID {}"),
        *("set -gx SIGNING_KEY_ID {}", "define('ACCESS_KEY_ID', '{}')"),
        "SSH_KEY_ID={}",
    ],
)
def test_the_id_of_a_key_is_none(text):
    assert redact(text.format(RANDOM)) == (text.format(RANDOM), 0)


def test_a_secret_id_in_a_table_of_vault():
    """Its accessor names it, and nobody can sign in with that."""
    secret, accessor = (
        "-".join((digits * 8, "1b2c", "4d5e", "8f90", digits * 12)) for digits in "3a"
    )
    table = (
        "Key                   Value\n---                   -----\n"
        "secret_id             {}\n"
        f"secret_id_accessor    {accessor}\n"
        "secret_id_num_uses    0\nsecret_id_ttl         0s\n"
    )

    assert redact(table.format(secret)) == (table.format(HIDDEN), 1)


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_a_secret_id_without_a_digit(quote):
    """Rare, but the shape of a UUID is enough."""
    value = "abcdefab-cdef-abcd-efab-cdefabcdefab"
    text = f"secret_id     {quote}{{}}{quote}\n"
    assert redact(text.format(value)) == (text.format(HIDDEN), 1)


def test_talk_of_a_secret_id_stays():
    text = "a secret_id parameter, and secret_id something-quite-long or secret_id 12"
    assert redact(text) == (text, 0)


def test_a_second_time_changes_nothing():
    pieces = [
        *TOKENS,
        *(HIDDEN, ADDRESS, RANDOM, "password", "token", "secret", "Bearer", "Basic"),
        *("Authorization", "=", ":", ": ", "'", '"', "\\", "\\n", "\n", " ", "@", "."),
        *("://", "/", "a", "bob@example.com", "-", "_", "**", "`", KEY.format("RSA ")),
        *("-----BEGIN PRIVATE KEY-----", "[", "]", "1", "\x1b[1m", "%3D", "::", "=="),
        *("Cookie: ", "a=", " -u ", " --password ", " -b ", "?key=", "_KEY", "value"),
        *(AWS_ID, AWS_SECRET, "string", "tokens", "machine ", "IDENTIFIED BY ", "("),
        *("curl ", " -sSu ", "ENV ", "set -x ", "config set ", "define('", "_pass"),
        *("Private-Lines: 8", "Private-MAC: ", "process.env.X", " || ", "SecretStr("),
        *("getenv('A', ", "$", '"""', "CACHE_KEY", "\x1b(B", "+ ", "0a1b" * 10, "/bot"),
        *("login ", "\\\\\\", ",", '"auth"', "hooks.slack.com/services/", "\u200b"),
    ]
    rng = random.Random(1)
    for _ in range(20_000):
        text = "".join(rng.choices(pieces, k=rng.randint(2, 9)))
        once, _ = redact(text)
        assert redact(once) == (once, 0), repr(text)


HOSTILE = [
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
    "<",
    "(",
    "a=",
    "eyJ",
    "eyJ-",
    "eyJa.",
    "-----BEGIN\n",
    "",
    "",
    "",
    "-----BEGIN|PRIVATE|KEY-----",
    "a@",
    "a@a.",
    "a.a@",
    "://",
    "://a:",
    "://a:a@",
    "token",
    "token=",
    'token="\n',
    "",
    "",
    "",
    "token='",
    "token:|",
    "password",
    'api_key"',
    "secret=a|",
    "Bearer|",
    "Authorization:\n",
    "",
    "",
    "",
    "Authorization:|a|",
    'Authorization:a="',
    "basic|a",
    "sk-",
    "sk-a-",
    "sk-ant-",
    "SG.",
    "SG.a",
    "xoxb-\n",
    "",
    "",
    "",
    "AKIA",
    "ghp_",
    "ghs_a.",
    "|",
    "\x1b",
    "\x1b[",
    "\x1b[1",
    "\x1b]",
    "\\u001b[",
    "\u200b",
    "password:|string|\n",
    "",
    "",
    "",
    "password:|str[",
    "password:|a.b|=",
    "tokens=1",
    "tokens=a.",
    "_KEY",
    "A_KEY=",
    "_AUTH=",
    '"auth":\n',
    "",
    "",
    "",
    '"auth":"a',
    "|-u|",
    "|-u|a:",
    "|--user|a:a",
    "Cookie:",
    "Cookie:|a=",
    'Cookie:|a="b',
    "|-b|",
    "|-b|a=\n",
    "",
    "",
    "",
    'Authorization:|Digest|a="b',
    "machine|",
    "machine|a|login|",
    "machine|a|password|",
    "password|'\n",
    "",
    "",
    "",
    "IDENTIFIED|BY|",
    "IDENTIFIED|WITH|a|",
    'API_KEY"]=',
    "tokens:[",
    'tokens:["',
    "Key|[",
    "Key|[a]:\n",
    "",
    "",
    "",
    '\\\\\\"password\\\\\\":',
    "password\nvalue:",
    'DB_PASS","value":"',
    "?key=",
    "&sig=a",
    "?a-\n",
    "",
    "",
    "",
    "?key=a&",
    "--password",
    "--password|",
    "--password|a",
    "--a",
    "hooks.slack.com/services/\n",
    "",
    "",
    "",
    "discord.com/api/webhooks/",
    "ya29.",
    "1//0",
    "whsec_",
    "%3D",
    "%3DeyJ",
    "password=a'\n",
    "",
    "",
    "",
    "password=[",
    "password=a(",
    "password=a.",
    "password=\\",
]
HOSTILE += [
    "token|=|a(b|",
    "token|=|a((",
    "token|=|a([b",
    "token|=|a[(b)",
    "password=a(b)",
]
HOSTILE += [
    *("Private-Lines: 8\n", f"Private-Lines: 8 {'a' * 39} ", "Private-Lines: 8 P"),
    *(f"{BEGIN} {'a' * 39} ", "---- BEGIN SSH2 PRIVATE KEY ----", "---- "),
    *("\x1b(", "\\033(", "curl ", "curl -", "curl -u", "curl -ua:", "curl -ssssu "),
    *(
        "--password=",
        "--pass ",
        "password = x1x1(",
        "password , value",
        "password value",
    ),
    *("password=SecretStr(", "password=getenv('a", "password=getenv('a',"),
    *(
        "password=process.env.a",
        "password=process.env.a ||",
        'password="""',
        "password=$'",
    ),
    *("set -x ", "set -x a", "config set ", "config set a_key", "ENV ", "ENV API_KEY "),
    *("define('", "define('API_KEY", "define('API_KEY',"),
    *(
        "PASS=",
        "_pass",
        "_PASS_",
        "CACHE_KEY=",
        "CACHE_KEY=a-",
        "CACHE_KEY_",
        "signing",
    ),
    *("/bot", "/bot1234567:", "/bot1234567:a", "?key=a-", "Authorization: Bearer $A"),
    *("dapi", "dapi0", "figd_", "rubygems_0", "ATATT3", "glsa_a"),
]
HOSTILE += [
    *("curl.exe ", "curl.exe -", "curl.exe -ssssu ", "PASS: ", "PASS: a", "PGPASS:"),
    *("password\n13:", "password\na-1-", f"password\n{'1-' * 100}", "password a-"),
    *("password=import.meta.env.a", "password=import.meta.env.a ||", "--two-pass "),
    *("ENV TOKEN_FILE", "ENV TOKEN_FILE ", f"ENV TOKEN{'_FILE' * 8}a ", "&code=a-"),
    *("ENV SECRET_ID ", "set -x secret_key_id", "secret_id ", "secret_id aaaaaaaa"),
    "secret_id abcdefab-cdef-abcd-efab-cdefabcdefa ",
]
HOSTILE += [
    BEGIN + after for after in ("\n", "\\\\n", "MII", "|1\t", "-", "\n-----END|")
]
HOSTILE = [unit.strip().replace("|", " ") for unit in HOSTILE if unit.strip()]


# For each pattern, text that is nearly a match again and again.
WORST = {
    secret_patterns.INVISIBLE: "\x1b[1",
    secret_patterns.PRIVATE_KEY: "-----BEGIN PRIVATE KEY-----",
    secret_patterns.ASSIGNED: "password",
    secret_patterns.PUTTY_KEY: f"Private-Lines: 8 {'a' * 39} ",
    secret_patterns.NAMED_BEFORE: "set -x a_key",
    secret_patterns.SECRET_ID: "secret_id aaaaaaaaaaaaaaaa ",
    secret_patterns.CURL_USER: "curl -su a ",
    secret_patterns.TELEGRAM: "/bot1234567:a",
    secret_patterns.DOCKER_AUTH: '"auth":"a',
    secret_patterns.OPTION: "--password",
    secret_patterns.USER_OPTION: " -u a:",
    secret_patterns.STATEMENT: "IDENTIFIED WITH a ",
    secret_patterns.NETRC: "machine a login ",
    secret_patterns.URL_PASSWORD: "://a:",
    secret_patterns.AUTHORIZATION: 'Authorization:a="',
    secret_patterns.COOKIE: 'Cookie: a="b ',
    secret_patterns.SCHEME: "basic a ",
    secret_patterns.URL_PARAMETER: "?a-",
    secret_patterns.WEBHOOK: "hooks.slack.com/services/",
    secret_patterns.AWS_SECRET: f"{AWS_SECRET},",
    secret_patterns.JWT: "eyJa.",
    secret_patterns.DISTINCT_TOKEN: "ghs_a.",
    secret_patterns.TOKEN: "SG.a",
    secret_patterns.EMAIL: "a@a.",
}


def _seconds(unit, size):
    text = unit * (size // len(unit))
    start = time.perf_counter()
    redact(text + " token password secret Bearer eyJ @ :// PRIVATE KEY -u cookie")
    cut(text, len(text) - 1000)
    return time.perf_counter() - start


def test_every_pattern_has_a_worst_text():
    patterns = {pattern for _, pattern, _ in secret_patterns.RULES}

    assert patterns <= set(WORST)


@pytest.mark.parametrize("unit", WORST.values())
def test_two_megabytes_take_seconds(unit):
    assert _seconds(unit, 2_000_000) < 15


@pytest.mark.parametrize("spaces", [40, 41, 1_999_991])
def test_a_secret_id_before_very_many_spaces(spaces):
    unit = "secret_id" + " " * spaces
    text = unit * (2_000_000 // len(unit))
    start = time.perf_counter()
    assert not list(secret_patterns.SECRET_ID.finditer(text))
    assert time.perf_counter() - start < 1
    assert _seconds(unit, 2_000_000) < 15


@pytest.mark.parametrize("unit", [*HOSTILE, f"{AWS_ID},"])
def test_hostile_text_takes_no_time(unit):
    """Smaller, but growth with the square of the size would still take far longer."""
    assert _seconds(unit, 30_000) < 0.75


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


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("令" * 500, 300, "令" * 299 + "…"),
        ("令" * 50 + "ghp_" + RANDOM, 70, "令" * 50 + "…"),
        (f'{{"a":1,"b":"{RANDOM}"}}', 20, '{"a":1,"b":"…'),
        (f"password={HIDDEN} x", 15, "password=…"),
    ],
)
def test_cut_looks_only_at_what_could_be_a_secret(text, limit, expected):
    assert cut(text, limit) == (expected, True)


SECRETS = {
    "token": "ghp_" + RANDOM,
    "quoted password": "password = \"correct horse 'battery' staple\"",
    "password": "DB_PASSWORD=zq!$zq#zqzq",
    "private key": KEY.format("RSA ").replace("MIIabc", "\n".join(["Qz9" * 21] * 2)),
    "url": "postgres://bob:zq!zq$zqzq@db.example.com/x",
    "address": "bob.builder@example.com",
    "header": "Authorization: Digest zqzq zqzq zqzq",
    "aws": f"{AWS_SECRET} {AWS_ID}",
}
# What is left of each secret must hold none of these.
PARTS = {
    "token": ["ghp", RANDOM[:3]],
    "quoted password": ["corr", "horse", "batt", "stap", '"c'],
    "password": ["zq"],
    "private key": ["Qz9", "MII", "def=="],
    "url": ["zq"],
    "address": ["bob", "builder", "example"],
    "header": ["zq"],
    "aws": [AWS_SECRET[:3], "AKIA"],
}


# Redacted to so little that the end of what is read is within the limit.
SHRINKING = "password=" + "x" * 500 + " "


def _places(limit, length, filler):
    """Where a secret starts, and what follows it.

    Every place in which it crosses the final limit, and, if the end of what is
    read can be kept at all, that end and the start of what is dropped there.
    Around those and in between, only some.
    """
    most = read_length(limit)
    crossed = (limit,) if filler != SHRINKING else (limit, most - 2000, most)
    every = {n for at in crossed for n in range(at - length - 3, at + 3)}
    near = {
        n
        for at in (limit, most - 2000, most)
        for n in range(max(1, at - 300), at + 300, 41)
    }
    some = set(range(1, most + 300, 503))
    for offset in sorted(every | near | some):
        # Longer than what is read only where that matters.
        yield offset, " end" * 100 if offset < limit + 3 else "\nend" * 1500
    for offset in range(1, most, 997):
        yield offset, " end"


@pytest.mark.parametrize("kind", SECRETS)
@pytest.mark.parametrize("filler", ["ab ", "ab cd\n", "令", 'x="y" ', SHRINKING])
@pytest.mark.parametrize("limit", [300, 1100])
def test_no_part_of_a_secret_is_left_at_a_cut(kind, filler, limit):
    secret, parts = SECRETS[kind], PARTS[kind]
    for offset, after in _places(limit, len(secret), filler):
        before = (filler * (offset // len(filler) + 1))[: offset - 1]
        text = f"{before} {secret}{after}"
        for one_line in (False, True):
            found = shorten(text, limit, one_line=one_line)

            assert len(found.text) <= limit
            assert not any(part in found.text for part in parts), offset


def test_shorten_tells_what_it_did():
    assert shorten(f"a  {TOKENS[0]}", 300) == (f"a  {HIDDEN}", 1, False)
    assert shorten("a \n b", 300, one_line=True) == ("a b", 0, False)
    assert shorten("ab " * 101, 300) == ("ab " * 99 + "ab…", 0, True)
    # Shrunk to less than the limit, but its end was never looked at.
    text, hidden, was_cut = shorten(("password=" + "x" * 500 + " ") * 90, 300)
    assert text.endswith("…") and was_cut and hidden == 4


def test_a_path_is_cut_at_a_folder():
    path = "/invented/" + "folder/" * 60

    assert shorten(path, 300, path=True).text == path[:297] + "…"
    assert shorten("x" * 400, 300, path=True).text == f"{HIDDEN}…"


# Terminal codes within each other: each shows when the one within it goes.
CODES = [
    ("\x1b", "[31m"),
    ("\\e", "[31m"),
    ("\\\\u001B[3", ";1 m"),
    ("\x1b", "]0;title\x07"),
    ("\x1b\u200b", "(B"),
]
DEPTHS = [1, 2, 6, 12, 5_000]


def split(depth, start, end):
    token = "ghp_" + RANDOM
    return token[:20] + start * depth + end * depth + token[20:]


def holds_part(text):
    token = "ghp_" + RANDOM
    return any(token[at : at + 4] in text for at in range(len(token) - 3))


@pytest.mark.parametrize("depth", DEPTHS)
@pytest.mark.parametrize(("start", "end"), CODES)
def test_codes_within_codes_split_no_token(start, end, depth):
    text = f"use {split(depth, start, end)} now"
    assert redact(text) == (f"use {HIDDEN} now", 1)
    for one_line in (False, True):
        assert shorten(text, 300, one_line=one_line) == (f"use {HIDDEN} now", 1, False)


@pytest.mark.parametrize("depth", DEPTHS)
@pytest.mark.parametrize(("start", "end"), CODES)
@pytest.mark.parametrize("one_line", [False, True])
def test_codes_within_codes_leave_no_part_of_a_token_at_a_cut(
    start, end, depth, one_line
):
    limit, most = 300, read_length(300)
    for at in (limit, most - 2000, most):
        for offset in range(at - 50, at + 5, 6):
            text = f"{('ab ' * most)[: offset - 1]} {split(depth, start, end)} end"
            for each in (text, text + " end" * 2000):
                found = shorten(each, limit, one_line=one_line).text
                assert not holds_part(found) and len(found) <= limit, offset


@pytest.mark.parametrize("depth", DEPTHS)
def test_a_line_break_that_goes_makes_no_code(depth):
    """In one line it is a space, which can be a part of a code."""
    token = "ghp_" + RANDOM
    text = token[:30] + "\\e" * depth + "[\nm" * depth + token[30:]
    for before in ("", "ab " * 90):
        found = shorten(before + text, 300, one_line=True).text
        assert redact(found)[0] == found and not holds_part(found)


def test_a_place_in_a_text_is_still_known_without_its_codes():
    pieces = [
        *("\x1b", "\\", "\\e", "[", "]", "(", "\x07", "\x1b\\", "x1b", "e", "3", ";"),
        *(" ", "m", "B", "b", "\n", "\u200b"),
    ]
    dice = random.Random(3)
    for _ in range(20_000):
        before, after = ("".join(dice.choices(pieces, k=7)) for _ in range(2))
        text, end = without_codes_up_to(before + after, len(before))
        assert text == without_codes(before + after)
        assert not secret_patterns.INVISIBLE.search(text)
        for kept, part in ((text[:end], before), (text[end:], after)):
            rest = iter(part)
            assert all(char in rest for char in kept), repr((before, after))


@pytest.mark.parametrize(
    "unit", ["\\e", "\\e[", "\\e[3", "\x1b", "\x1b]", "\x1b\\", "\\\x1b", "\u200b"]
)
def test_two_megabytes_of_codes_take_seconds(unit):
    half = unit * (1_000_000 // len(unit))
    for text in (half * 2, half + "[31m" * 250_000, f"{half}[{'3' * 1_000_000}"):
        start = time.perf_counter()
        redact(text)
        shorten(text, 300, one_line=True)
        assert time.perf_counter() - start < 15
