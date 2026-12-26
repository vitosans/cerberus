"""What state a migration was left in, and which command goes on from there."""

from collections.abc import Sequence
from pathlib import Path

from cerberus import migrate
from cerberus.migrate_archive import waiting
from cerberus.migrate_places import standing, unused_copies
from cerberus.migrate_state import ITEMS, Manifest
from cerberus.migrate_texts import COMMAND, leftovers, separate_text, undo_hint
from cerberus.models import Tool
from cerberus.store import Store


def _leftovers(work: Path, done: Sequence[str] = ()) -> str:
    found = ", ".join(leftovers(unused_copies(work, done)))
    if not found:
        return ""
    return (
        f" Unused copies are left in {found}. {COMMAND} deletes them, whatever you "
        "answer there."
    )


def _any_leftovers(store: Store) -> str:
    """Without a manifest, any of the accounts can be the work one."""
    homes = [a.home for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    return "".join(map(_leftovers, homes))


def _separate_text(manifest: Manifest, unfinished: Sequence[str], store: Store) -> str:
    """Of what is in place, with a command for all that can follow."""
    text = f"Separate now: {separate_text(manifest.done)}."
    if unfinished:
        text += f" Not finished: a copy for the {separate_text(unfinished)}."
    text += _leftovers(manifest.work, manifest.done)
    if len(manifest.done) < len(ITEMS):
        text += f" To separate the rest: {COMMAND}."
    if "projects" in manifest.done and waiting(store.state_folder):
        text += f" To move originals away: {COMMAND} --archive."
    return f"{text} {undo_hint(manifest)}"


def state_text(store: Store) -> str:
    """What state things are in, and the command to run next."""
    manifest = migrate.load(store.state_folder)
    if manifest is None:
        return (
            "Nothing was changed: your Claude data is as it was."
            f"{_any_leftovers(store)} Next: {COMMAND}"
        )
    if manifest.undo:
        return f"An undo is half done. Go on with: {COMMAND} --undo"
    if migrate.interrupted(manifest):
        return (
            "The separation is half done, so do not start Claude on work yet. "
            f"To finish it: {COMMAND}. {undo_hint(manifest)}"
        )
    base = standing(manifest)
    if base is None:
        return (
            "Nothing was put in place: your Claude data is as it was."
            f"{_leftovers(manifest.work)} To start again: {COMMAND}"
        )
    return _separate_text(base, manifest.pending, store)
