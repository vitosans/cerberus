from dataclasses import replace

import pytest

from cerberus.models import Label
from cerberus.policy import (
    Decision,
    account_label,
    content_label,
    decide_handoff,
    decide_resume,
    decide_start,
)

W, P, U = Label.WORK, Label.PERSONAL, Label.UNKNOWN
ALLOW, ASK, REFUSE = Decision.ALLOW, Decision.ASK, Decision.REFUSE


@pytest.mark.parametrize(
    "evidence,expected",
    [
        ([W], W),
        ([P], P),
        ([P, W], W),
        ([W, U], W),
        ([P, U], U),
        ([U], U),
        ([], U),
        ([P, P], P),
    ],
)
def test_content_label(evidence, expected):
    assert content_label(evidence) is expected


def test_content_label_reads_a_one_shot_iterable():
    assert content_label(label for label in [P, P]) is P


@pytest.mark.parametrize(
    "content,account,consented,expected",
    [
        (W, W, False, ALLOW),
        (P, P, False, ALLOW),
        (W, P, False, ASK),
        (P, W, False, ASK),
        (W, P, True, ALLOW),
        (U, W, False, ASK),
        (U, P, False, ASK),
        (U, P, True, ALLOW),
        (W, U, False, ASK),
        (P, U, False, ASK),
        (U, U, False, ASK),
        (W, W, True, ALLOW),
        (P, P, True, ALLOW),
        (P, W, True, ALLOW),
        (U, W, True, ALLOW),
        # A stored yes never covers an account whose label cannot be told.
        (W, U, True, ASK),
        (P, U, True, ASK),
        (U, U, True, ASK),
    ],
)
def test_decide_resume(content, account, consented, expected):
    assert decide_resume(content, account, consented) is expected


@pytest.mark.parametrize("content", [W, P, U])
@pytest.mark.parametrize("source", [W, P, U])
@pytest.mark.parametrize("dest", [W, P, U])
def test_decide_handoff(content, source, dest):
    expected = REFUSE if U in (source, dest) else ALLOW if content is dest else ASK
    assert decide_handoff(content, source, dest) is expected


@pytest.mark.parametrize(
    "account,pinned,expected",
    [
        (W, None, ALLOW),
        (P, None, ALLOW),
        (U, None, ALLOW),
        (W, W, ALLOW),
        (P, P, ALLOW),
        (P, W, ASK),
        (W, P, ASK),
        (U, W, ASK),
        (U, P, ASK),
        (W, U, ASK),
        (P, U, ASK),
        (U, U, ASK),
    ],
)
def test_decide_start(account, pinned, expected):
    assert decide_start(account, pinned) is expected


def known(identity):
    return {"id-2": P}.get(identity, U)


@pytest.mark.parametrize(
    "recorded,current,expected",
    [
        # Recorded identity is the one logged in.
        ("id-1", "id-1", W),
        # Recorded identity, someone else is logged in.
        ("id-1", "id-2", P),
        ("id-1", "id-3", U),
        # Recorded identity, nobody can be read: never assume it is the same.
        ("id-1", None, U),
        # No recorded identity, the current one is known or not.
        (None, "id-2", P),
        (None, "id-3", W),
        # The tool exposes no identity.
        (None, None, W),
    ],
)
def test_account_label(account, recorded, current, expected):
    stored = replace(account, identity=recorded)
    assert account_label(stored, current, known) is expected


@pytest.mark.parametrize("label", [W, P])
@pytest.mark.parametrize("recorded", [None, "", "id-1"])
def test_unidentified_login_is_unknown(account, recorded, label):
    recorded_account = replace(account, identity=recorded, label=label)

    assert account_label(recorded_account, "", lambda _: label) is U
