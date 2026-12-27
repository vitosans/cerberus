"""What a secret or an email address looks like in text.

This knows common shapes only, so a secret in another shape is missed.

Patterns run on untrusted text. So that none backtracks badly, each has a start
that cannot recur within what it repeats, or a bounded or possessive repeat.
In most, an empty group marks where the secret starts, after the name it has.
"""

import re

HIDDEN = "[redacted]"
ADDRESS = "[address]"

# Colours and other terminal codes, also as JSON or a shell writes them, and
# characters of no width. They would split a name or a token.
INVISIBLE = re.compile(
    r"\x1b(?:\[[0-?]*+[ -/]*+[@-~]|\][^\x07\x1b]*+(?:\x07|\x1b\\))?+"
    r"|\\{1,3}(?:(?i:u001b|x1b)|033|e)\[[0-?]*+[ -/]*+[@-~]"
    r"|[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"
)
SURROGATE = re.compile(r"[\ud800-\udfff]")

# Not one that is hidden already, unless more of a value follows.
_NEW = r"(?!\[?\[(?:redacted|address)\](?!\w))"
_QUOTE = r"\\{0,3}[\"'`]"  # with backslashes in JSON within JSON
# A backslash, unless it starts an escaped line break or quote.
_BACKSLASH = rf"\\(?!\\{{0,2}}[nrt\"'`]){_NEW}"
_GAP = r"[ \t]{0,20}+"

_KEY_LABEL = r"[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?"
# What can stand between the lines of a key: quotes, breaks as JSON, URLs and
# HTML write them, and what numbers or quotes a line.
_KEY_WRAPPING = (
    r"(?:[\s\"'`,+>|#*]|\\++(?:[nrt]|u000[adAD])?|%0[adAD]|<br ?/?>|&#1[03];"
    r"|\d{1,6}(?:[\t:]|\u2192))*+"
)
_KEY_TEXT = r"(?:MII|[A-Za-z0-9+/]{16}|Proc-Type:|DEK-Info:|Version:|Comment:)"
PRIVATE_KEY = re.compile(
    rf"-----BEGIN {_KEY_LABEL}-----(?:"
    # To its end, if that comes before another start.
    rf"[^-]*+(?:-(?!----(?:BEGIN |END {_KEY_LABEL}-----))[^-]*+)*+"
    rf"-----END {_KEY_LABEL}-----"
    # Without an end only if a key follows, and not just talk of one.
    rf"|(?={_KEY_WRAPPING}{_KEY_TEXT}).*)",
    re.DOTALL,
)


def _quoted(least: int) -> str:
    """A quoted value, up to that quote or the end of the line."""
    return (
        rf"(?P<quote>{_QUOTE})(){_NEW}"
        rf"(?:(?!(?P=quote))(?:\\.|[^\\\n])){{{least},}}+"
    )


_TYPES = (
    r"(?:string|str|bytes|text|varchar|char|integer|int|number|float|boolean|bool"
    r"|object|any|none|null|true|false|undefined|unknown|optional|option|union|secretstr"
    r"|final|list|dict)"
)
_NOT_A_TYPE = rf"(?!{_TYPES}(?:[;,)\]}}?|=\s]|\Z))"
# A whole call or subscript, with at most one more level of brackets in it.
_INNER = r"(?>[^()\[\]\n]|\([^()\[\]\n]{0,200}+\)|\[[^()\[\]\n]{0,200}+\]){0,200}+"
_CODE = (
    rf"[a-z_][\w.:]{{0,100}}+(?:\({_INNER}\)|\[(?!redacted\]|address\]){_INNER}\])"
    r"(?=[\s;,)]|\Z)"
)
# A type of any name, before a value that is hidden already.
_TYPE_BEFORE_HIDDEN = rf"[a-z_][\w.]{{0,60}}+{_GAP}={_GAP}{_QUOTE}\[redacted\]"
_NOT_CODE = rf"{_NOT_A_TYPE}(?!{_CODE}|{_TYPE_BEFORE_HIDDEN})"
# Not looked for after NAME=, as in a shell or a file of settings.
_NOT_CODE_UNLESS_SETTING = rf"(?:(?-i:(?<=[A-Z0-9_]=))|{_NOT_CODE})"
# A quote within a word does not end it.
_BARE = (
    rf"{_NEW}()"
    rf"(?:[^\s\"'`\\]|{_BACKSLASH}|(?<=\w)[\"'`](?=\w)){{6,}}+"
)

_TYPE = (
    rf"[&*]{{0,2}}{_TYPES}\b(?:\[[^\]=\n]{{0,60}}\]{{1,3}}|<[^>=\n]{{0,60}}>{{1,3}})?"
    rf"(?:[ \t]?\|[ \t]?{_TYPES}\b)?"
)
# A type of another name counts only before a quoted value.
_TYPED = (
    rf"(?:(?:[?!]?{_GAP}:{_GAP}|(?<=[ \t]))"
    rf"(?:{_TYPE}|[a-z_][\w.]{{0,60}}+(?={_GAP}={_GAP}{_QUOTE})){_GAP}(?==(?!=)))?"
)
# Numbers and settings of how many tokens there are.
_NOT_A_COUNT = (
    rf"(?!(?:s|_?count)[\w-]{{0,40}}+(?:{_QUOTE})?\]?{_GAP}"
    rf"(?::{_GAP}(?:int|float|number)\b{_GAP})?(?::=|=(?!=)|:){_GAP}"
    r"(?:\d[\d_.,]{0,30}+k?(?![\w-])"
    r"|[a-z_]\w{0,60}+(?:\.[a-z_]\w{0,60}+){1,6}(?![\w(])))"
)
_NAME = (
    r"(?:passw(?:or)?d|passphrase|pwd|secret|credential|client-key-data"
    rf"|(?:api|access|private|account|auth)[ _-]?key|token{_NOT_A_COUNT}"
    r"|_auth(?=[ \t]{0,20}=)|(?-i:_(?:KEY|PASS|AUTH)(?![A-Za-z0-9_])))"
)
# As in environ["NAME"], **Name:** or `aws configure`, which shows [None].
_AFTER_NAME = (
    rf"[\w-]{{0,40}}+(?:{_QUOTE})?\]?\*{{0,2}}(?:[ \t]{_NEW}\[[^\]\n]{{0,40}}\])?{_GAP}"
)
_VALUE_KEY = rf",?\s{{1,40}}+(?:{_QUOTE})?value(?:{_QUOTE})?{_GAP}[:=]"  # Kubernetes
_AFTER_OPERATOR = rf"\*{{0,2}}+{_GAP}"

ASSIGNED = re.compile(
    rf"{_NAME}{_AFTER_NAME}{_TYPED}(?:"
    rf"(?>=>|:=|[!=]?==?|[?+]=|::?|{_VALUE_KEY}){_AFTER_OPERATOR}"
    rf"(?:{_quoted(6)}|\[(?=\s{{0,20}}{_QUOTE})()[^\]]{{6,}}+)"
    # A path or a comparison looks the same as an assignment without quotes.
    rf"|(?>=>|:=|[?+]?=(?!=)|:(?!:)|{_VALUE_KEY}){_AFTER_OPERATOR}{_NOT_CODE_UNLESS_SETTING}{_BARE})",
    re.IGNORECASE,
)
DOCKER_AUTH = re.compile(
    rf"{_QUOTE}auth{_QUOTE}{_GAP}:{_GAP}{_QUOTE}()[A-Za-z0-9+/=]{{12,}}+"
)
OPTION = re.compile(
    r"(?<![\w-])--[\w-]{0,30}?"
    rf"(?:password|passphrase|token|secret|api-key)[ \t]{{1,20}}+(?!-)"
    rf"(?:{_quoted(6)}|{_BARE})",
    re.IGNORECASE,
)
USER_OPTION = re.compile(
    r"(?<![^\s\"'(=])(?:-u[ \t]{1,9}+|--user[ \t=]{1,9}+)(?:"
    rf"(?P<quote>{_QUOTE})[^\s:\"'/\[]{{1,100}}:(){_NEW}(?:(?!(?P=quote))[^\n])++"
    r"|[^\s:\"'/\[]{1,100}:(?!\d{1,5}(?![^\s\"']))"  # not a port or group
    rf"(){_NEW}[^\s\"']++)"
)
STATEMENT = re.compile(
    r"\b(?:password|identified\s{1,9}(?:with\s{1,9}\S{1,60}\s{1,9})?by"
    rf"(?:\s{{1,9}}password)?)\s{{1,9}}+{_quoted(1)}",
    re.IGNORECASE,
)
NETRC = re.compile(
    r"\bmachine\s{1,20}[^\s\[]{1,200}\s{1,20}(?:login\s{1,20}[^\s\[]{1,200}\s{1,20})?"
    rf"password\s{{1,20}}+(){_NEW}\S++"
)

# The rest of a line, or of what is quoted, with quotes after = as in Digest.
_REST = rf"(?:=\\{{0,3}}\"(?=[\w/+])[^\"\n]*\"|[^\n\r\"'`\\]|{_BACKSLASH})++"
_AS_HEADER = rf"(?:{_QUOTE})?{_GAP}[:=]{_GAP}(?:{_QUOTE})?"
AUTHORIZATION = re.compile(
    rf"authorization{_AS_HEADER}"
    r"(?:(?:bearer|basic|token|digest|negotiate|apikey|aws4-hmac-sha256)[ \t]{1,20})?+"
    rf"(){_NEW}{_NOT_CODE}{_REST}",
    re.IGNORECASE,
)
_PAIR = r"(?=[\w.$!~+-]{1,100}=)"  # a cookie has a name
COOKIE = re.compile(
    rf"cookie{_AS_HEADER}(){_PAIR}{_REST}"
    rf"|(?<!\S)(?:-b|--cookie)[ \t=]{{1,9}}+(?:"
    rf"(?P<quote>{_QUOTE})(){_PAIR}(?:(?!(?P=quote))[^\n])++|(){_PAIR}[^\s\"']++)",
    re.IGNORECASE,
)
# "Basic" and "token" are also ordinary words, so what follows must look random.
_RANDOM = r"(?=[\w.~/-]{0,200}[0-9+=])"
SCHEME = re.compile(
    r"\bbearer[ \t]{1,20}()[\w.~+/=-]{16,}+"
    rf"|\bbasic[ \t]{{1,20}}(){_RANDOM}[a-z0-9+/]{{16,}}+={{0,2}}(?![\w.-])"
    rf"|\btoken[ \t]{{1,20}}(){_RANDOM}[\w.~+=-]{{16,}}+(?!/)",
    re.IGNORECASE,
)

URL_PASSWORD = re.compile(rf"://[^\s/:@\"'<>]*+:(){_NEW}[^\s/\"'<>]+(?=@)")
URL_PARAMETER = re.compile(
    r"(?:[?&]|&amp;|\\u0026)(?:key|sig|code|[\w-]{0,40}signature)="
    r"()[^\s&\"'`<>#\\\[]{12,}+",
    re.IGNORECASE,
)
WEBHOOK = re.compile(
    r"(?:hooks\.slack\.com/(?:services|workflows|triggers)"
    r"|discord(?:app)?\.com/api(?:/v\d{1,3})?/webhooks)/()[\w/-]{10,}+"
)

_AWS_ID = r"(?<![A-Za-z0-9])A(?:KI|SI)A[A-Z0-9]{16}(?![A-Za-z0-9])"
_AWS_SECRET = r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40}(?![A-Za-z0-9+/=])"
_BESIDE = r"(?:[\s,;:|\"'=]|\\[nrt\"]){1,20}"
AWS_SECRET = re.compile(
    rf"(){_AWS_SECRET}(?={_BESIDE}{_AWS_ID})|{_AWS_ID}{_BESIDE}(){_AWS_SECRET}"
)

# An escape in JSON or a URL ends in a letter or digit that is no part of a token.
_ESCAPED = r"(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2})|(?<=\\u[0-9A-Fa-f]{4})"
JWT = re.compile(
    rf"(?:(?<![\w-])|{_ESCAPED})"
    r"eyJ[\w-]{5,}+\.[\w-]{5,}+\.[\w-]{5,}+(?:\.[\w-]+)*+"
)
# With starts that no ordinary word holds, so that anything can come before.
DISTINCT_TOKEN = re.compile(
    r"sk-ant-[\w-]{16,}+"
    r"|gh[pousr]_\w{20,}+(?:\.[\w-]{10,}+)*+"
    r"|github_pat_\w{20,}+"
    r"|gl(?:pat|rt)-[\w-]{16,}+(?:\.[\w-]+)*+"
    r"|xox[a-z]-[\w%-]{10,}+"
    r"|xapp-[\w-]{10,}+"
    r"|AIza[\w-]{35,}+"
    r"|whsec_[A-Za-z0-9+/=]{20,}+"
    r"|GOCSPX-[\w-]{20,}+"
    r"|(?:dop_v1|shpat|lin_api)_[A-Za-z0-9]{20,}+"
    r"|nvapi-[\w-]{20,}+"
    r"|AGE-SECRET-KEY-1[A-Z0-9]{20,}+"
)
TOKEN = re.compile(
    rf"(?:(?<![A-Za-z0-9])|{_ESCAPED})(?:"
    r"sk-(?:proj|svcacct|admin)-[\w-]{16,}+"
    r"|sk-(?=[\w-]{0,80}\d)(?:[a-z0-9]{1,10}-){0,2}[A-Za-z0-9_]{16,}+[\w-]*+"
    r"|A(?:KI|SI)A[A-Z0-9]{16}(?![A-Za-z0-9])"
    r"|[srp]k_(?:live|test)_[A-Za-z0-9]{10,}+"
    r"|npm_[A-Za-z0-9]{20,}+"
    r"|pypi-[A-Za-z0-9_]{16,}+[\w-]*+"
    r"|hf_[A-Za-z0-9]{20,}+"
    r"|SG\.[\w-]{16,}+\.[\w-]{16,}+"
    r"|(?:ya29|hvs)\.[\w.-]{20,}+"
    r"|1//0[\w-]{20,}+"
    r"|(?:xai-|gsk_)[A-Za-z0-9]{20,}+"
    r")"
)

_LOCAL = r"[\w.%+-]"
_AT_HOST = (
    r"@(?!\dx\.)"  # not icon@2x.png
    # A last part starting with a letter, as a version has none. Or host:path.
    r"(?:(?!\d+\.\d+\.)(?:[\w-]++\.)+[^\W\d_][\w-]*+|[\w-]++(?=:[\w~/.]))"
)
# Those run together count as one: the second has no start of its own.
EMAIL = re.compile(rf"(?<!{_LOCAL})(?:{_LOCAL}++{_AT_HOST})++")


def _keep_name(match: re.Match) -> str:
    """What comes before the empty group that marks the secret."""
    return match.string[match.start() : match.start(match.lastindex)] + HIDDEN


def _hide(match: re.Match) -> str:
    return HIDDEN


def _hide_address(match: re.Match) -> str:
    return ADDRESS


# Hints, one of which is in any text that matches, in lower case; then what to
# replace, and with what. The order matters: a value is hidden whole before a
# part of it is recognised.
RULES = (
    (("-u",), USER_OPTION, _keep_name),
    (
        ("passw", "passphrase", "pwd", "secret", "credential", "key", "token")
        + ("_pass", "_auth"),
        ASSIGNED,
        _keep_name,
    ),
    (("auth",), DOCKER_AUTH, _keep_name),
    (("--",), OPTION, _keep_name),
    (("password", "identified"), STATEMENT, _keep_name),
    (("machine",), NETRC, _keep_name),
    (("://",), URL_PASSWORD, _keep_name),
    (("authorization",), AUTHORIZATION, _keep_name),
    (("cookie", "-b"), COOKIE, _keep_name),
    (("bearer", "basic", "token"), SCHEME, _keep_name),
    (("key=", "sig=", "code=", "signature="), URL_PARAMETER, _keep_name),
    (("hooks.slack.com", "webhooks"), WEBHOOK, _keep_name),
    (("akia", "asia"), AWS_SECRET, _keep_name),
    (
        ("sk-ant-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-")
        + ("glrt-", "xox", "xapp-", "aiza", "whsec_", "gocspx-", "dop_v1_", "shpat_")
        + ("lin_api_", "nvapi-", "age-secret-key-1"),
        DISTINCT_TOKEN,
        _hide,
    ),
    (("eyj",), JWT, _hide),
    (
        ("sk-", "akia", "asia", "k_live_", "k_test_", "npm_", "pypi-", "hf_", "sg.")
        + ("ya29.", "hvs.", "1//0", "xai-", "gsk_"),
        TOKEN,
        _hide,
    ),
    (("@",), EMAIL, _hide_address),
)
