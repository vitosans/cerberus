import pytest

from cerberus.output import clean, clean_advice


@pytest.mark.parametrize(
    "text",
    [
        "someone@secret.example",
        "<someone@secret.example>",
        "for 'some.one+x@mail.secret.example'.",
        "user=someone@secret.example, and more",
        "a:someone@secret.example;",
    ],
)
def test_addresses_are_hidden(text):
    found = clean(text)
    assert "[redacted]" in found
    assert "one" not in found and "secret" not in found


@pytest.mark.parametrize(
    "text",
    [
        "/home/me@work.example/.claude",
        "/home/me@work.example",
        "chmod 600 '/home/odd @home.example dir/x'",
        "~/a@b.example/c@d.example",
        'cerberus run work -- "$@"',
        "plugin@shop",
    ],
)
def test_paths_and_other_uses_of_the_sign_are_kept(text):
    assert clean(text) == text


def test_controls_are_removed():
    assert clean("a\x1b[2J\nb") == "a [2J b"


@pytest.mark.parametrize(
    "path",
    [
        "'/home/odd me@home.example dir/x'",
        "'/home/it'\"'\"'s me@home.example/x'",
        "'s#\"/a me@home.example/b/#\"/c/#g'",
    ],
)
def test_quoted_paths_in_commands_are_kept(path):
    text = f"Claude's file: chmod 600 {path}, then rm {path}. For a@b.example's sake"
    expected = f"Claude's file: chmod 600 {path}, then rm {path}. For [redacted]'s sake"
    assert clean_advice(text) == expected


def test_addresses_in_other_quotes_are_hidden():
    assert clean_advice("Not 'someone@secret.example'") == "Not '[redacted]'"
