"""What state a migration was left in, and which command goes on from there."""

from collections.abc import Sequence
from pathlib import Path

from cerberus import migrate
from cerberus.migrate_archive import waiting
from cerberus.migrate_files import short
from cerberus.migrate_places import shared_again, standing, unused_copies
from cerberus.migrate_remove import kept_before
from cerberus.migrate_staging import foreign
from cerberus.migrate_state import ITEMS, Manifest, some
from cerberus.migrate_texts import COMMAND, leftovers, separate_text, undo_hint
from cerberus.models import Tool
from cerberus.store import Store


def _leftovers(work: Path, state_dir: Path, done: Sequence[str] = ()) -> str:
    """Of runs that stopped. What is not Cerberus's own is not one."""
    others = foreign(state_dir, work)
    unused = [path for path in unused_copies(work, done) if path not in others]
    text = ""
    if unused:
        text += (
            f" Unused copies are left in {', '.join(leftovers(unused))}. {COMMAND} "
            "removes them once its questions are answered, if their originals are "
            "all still there. Otherwise it keeps them aside."
        )
    if kept := kept_before(work):
        text += f" Kept aside earlier: {some([short(path) for path in kept])}."
    return text


def _any_leftovers(store: Store) -> str:
    """Without a manifest, any of the accounts can be the work one."""
    homes = [a.home for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    return "".join(_leftovers(home, store.state_folder) for home in homes)


def _separate_text(manifest: Manifest, unfinished: Sequence[str], store: Store) -> str:
    """Of what is in place, with a command for all that can follow."""
    text = f"Separate now: {separate_text(manifest.done)}."
    if unfinished:
        text += f" Not finished: a copy for the {separate_text(unfinished)}."
    text += _leftovers(manifest.work, store.state_folder, manifest.done)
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
            f"{_leftovers(manifest.work, store.state_folder)} To start again: {COMMAND}"
        )
    if shared := shared_again(base):
        return (
            "Separated before, but shared with the personal one again: "
            f"{separate_text(shared)}. What to do: cerberus doctor"
        )
    return _separate_text(base, manifest.pending, store)
