import pytest

from cerberus.output import clean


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
    assert "[hidden]" in found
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
