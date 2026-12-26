"""What state a migration was left in, and which command goes on from there."""

from pathlib import Path

from cerberus import migrate
from cerberus.migrate_state import ITEMS
from cerberus.migrate_texts import COMMAND, leftovers, separate_text, undo_hint
from cerberus.models import Tool
from cerberus.store import Store


def _leftovers(work: Path) -> str:
    found = ", ".join(leftovers(work))
    if not found:
        return ""
    return (
        f" Unused copies are left in {found}. The next run of {COMMAND} that "
        "changes anything clears them."
    )


def _any_leftovers(store: Store) -> str:
    """Without a manifest, any of the accounts can be the work one."""
    homes = [a.home for a in store.accounts().values() if a.tool is Tool.CLAUDE]
    return "".join(map(_leftovers, homes))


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
    left = _leftovers(manifest.work)
    if manifest.state == "staged":
        return (
            "Nothing was put in place: your Claude data is as it was."
            f"{left} To start again: {COMMAND}"
        )
    text = f"Separate now: {separate_text(manifest.done)}.{left}"
    if len(manifest.done) < len(ITEMS):
        text += f" To separate the rest: {COMMAND}."
    if "projects" in manifest.done:
        text += f" To move originals away: {COMMAND} --archive."
    return f"{text} {undo_hint(manifest)}"
