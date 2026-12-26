"""What state a migration was left in, and which command goes on from there."""

from cerberus import migrate
from cerberus.migrate_files import scan, short
from cerberus.migrate_places import staging_path
from cerberus.migrate_plan import tree_size
from cerberus.migrate_state import ITEMS, Manifest
from cerberus.migrate_texts import COMMAND, size_text
from cerberus.models import Tool
from cerberus.store import Store


def _leftovers(store: Store) -> str:
    """The unused copies that a stopped run left, if any."""
    found = []
    for account in store.accounts().values():
        if account.tool is not Tool.CLAUDE:
            continue
        for item in ITEMS:
            staging = staging_path(account.home, item)
            if staging.is_dir():
                size = size_text(tree_size(scan(staging)[0]))
                found.append(f"{short(staging)} ({size})")
    if not found:
        return ""
    return (
        f" Unused copies are left in {', '.join(found)}. Running it again clears them."
    )


def _parts_text(manifest: Manifest) -> str:
    names = {"projects": "history", "plugins": "plugins"}
    separate = " and ".join(names[item] for item in manifest.done)
    return f"Separate now: {separate}"


def state_text(store: Store) -> str:
    """What state things are in, and the command to run next."""
    manifest = migrate.load(store.state_folder)
    if manifest is None:
        return (
            "Nothing was changed: your Claude data is as it was."
            f"{_leftovers(store)} Next: {COMMAND}"
        )
    if manifest.undo:
        return f"An undo is half done. Go on with: {COMMAND} --undo"
    if migrate.interrupted(manifest):
        return (
            "The separation is half done, so do not start Claude on work yet. "
            f"To finish it: {COMMAND}. To go back: {COMMAND} --undo"
        )
    if manifest.state == "staged":
        return (
            "Nothing was put in place: your Claude data is as it was."
            f"{_leftovers(store)} To start again: {COMMAND}"
        )
    if "projects" in manifest.done:
        return f"{_parts_text(manifest)}. To move originals away: {COMMAND} --archive"
    return f"{_parts_text(manifest)}. To separate the rest: {COMMAND}"
