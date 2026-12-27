"""Doctor's check that work history and plugins are separate from the personal ones.

It goes by the migration's own record and rules, and by what is there now.
"""

import json
import os
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from cerberus.doctor_checks import Check
from cerberus.migrate import interrupted
from cerberus.migrate_files import MigrationError, short
from cerberus.migrate_places import (
    is_folder,
    is_link,
    link_path,
    shared_again,
    standing,
)
from cerberus.migrate_plan import shares
from cerberus.migrate_registry import REGISTRIES, personal_roots
from cerberus.migrate_state import ITEMS, Manifest, load, manifest_path
from cerberus.migrate_status import state_text
from cerberus.migrate_texts import COMMAND, separate_text
from cerberus.models import Account
from cerberus.store import Store

_SPLIT = "history and plugins"


def _never_separated(account: Account, personal: Account, store: Store) -> Check:
    shared = [item for item in ITEMS if shares(account, item, personal)]
    if not shared:
        return Check(_SPLIT, "ok", f"not shared with {personal.name}")
    record = manifest_path(store.state_folder)
    undone = any(record.parent.glob("claude-undone-*.json"))
    after = "The separation was undone. " if undone else ""
    detail = (
        f"{separate_text(shared)} shared with {personal.name}. {after}"
        f"To separate them: {COMMAND}"
    )
    return Check(_SPLIT, "warn", detail)


def _new_folder(link: Path) -> Path:
    """Where what takes the place of the link is prepared, beside it."""
    return link.with_name(f"{link.name}.cerberus-again")


def _finishing(link: Path) -> str:
    """The last step of _replacing. Harmless once it is done."""
    old, new = shlex.quote(str(link)), shlex.quote(str(_new_folder(link)))
    return f"if test ! -e {old} && test ! -L {old}; then mv {new} {old}; fi"


def _replacing(link: Path, kept: Path, prepare: list[str]) -> str:
    """A line that puts the new folder where the link is.

    It can stop anywhere, or be run again: the link stays until the new folder
    is whole, a folder in its place is left alone, and the rename that is left
    after a stop is done by the next run. The link goes to where the migration
    keeps it.
    """
    old = shlex.quote(str(link))
    away = f"rm {old}" if kept.is_symlink() else f"mv {old} {shlex.quote(str(kept))}"
    steps = " && ".join([*prepare, away])
    return f"if test -L {old}; then {steps}; fi && {_finishing(link)}"


def _as_undoable(manifest: Manifest, item: str) -> list[str]:
    """What makes the shared link the one that undo expects.

    Only while it is a link: once the undo and the next separation are done,
    these would damage what that has made.
    """
    link, kept = manifest.work / item, link_path(manifest.work, item)
    commands = [f"test -L {shlex.quote(str(link))}"]
    if not is_link(link, manifest.links[item]):
        target = shlex.quote(manifest.links[item])
        commands.append(f"ln -sfn {target} {shlex.quote(str(link))}")
    if kept.is_symlink():
        commands.append(f"rm -f {shlex.quote(str(kept))}")
    return commands


def _json_prefix(folder: Path | str) -> str:
    """The JSON-encoded path prefix including its opening quote and trailing slash."""
    return json.dumps(f"{folder}/", ensure_ascii=False)[:-1]


def _renaming(personal: Path, link: Path) -> list[str]:
    """What makes the copied plugin lists name the work folder, if they need it,
    before the copy is put there.

    The lists as they were stay beside them. Everything they name was copied.
    """
    if "\n" in str(link):
        return []
    names = [n for n in REGISTRIES if (personal / "plugins" / n).is_file()]
    try:
        content = [(personal / "plugins" / n).read_bytes() for n in names]
    except OSError:
        return []  # which the check of the plugin lists reports
    text = b"".join(content).decode("utf-8", "replace")
    old = [_json_prefix(root) for root in personal_roots(personal) if "\n" not in root]
    old = [start for start in old if start in text]
    if not old:
        return []
    new = re.sub(r"([\\&#])", r"\\\1", _json_prefix(link))
    scripts = [re.sub(r"([\\.*^$#\[\]])", r"\\\1", start) for start in old]
    edits = " ".join(f"-e {shlex.quote(f's#{each}#{new}#g')}" for each in scripts)
    files = " ".join(shlex.quote(str(_new_folder(link) / name)) for name in names)
    return [f"sed -i.before {edits} {files}"]


def _separate_again(manifest: Manifest, shared: list[str], personal: Account) -> str:
    """One line for a shell, whose steps only go on if the one before went well.

    Undoing and starting again sorts what was added meanwhile. It is not
    possible for a history whose originals were archived, and not needed for
    the plugins alone.
    """
    if "projects" in shared and not manifest.archive_begun:
        commands = [c for item in shared for c in _as_undoable(manifest, item)]
        return " && ".join([*commands, f"{COMMAND} --undo", COMMAND])
    lines = []
    for item in shared:
        link = manifest.work / item
        folder = shlex.quote(str(_new_folder(link)))
        if item == "plugins":
            source = shlex.quote(f"{personal.home / item}/.")
            # -f, as a copy that stopped can hold files that are read-only.
            prepare = [f"cp -af {source} {folder}", *_renaming(personal.home, link)]
        else:
            prepare = [f"mkdir -p -m 700 {folder}"]
        lines.append(_replacing(link, link_path(manifest.work, item), prepare))
    return " && ".join(lines)


def _shared_again(manifest: Manifest, shared: list[str], personal: Account) -> Check:
    effect, note = "both accounts use the same plugins", ""
    if "projects" in shared:
        effect = "work sessions go into the personal history"
        place = short(manifest.work / "projects")
        note = (
            " What was added to the work history before that is not in the shared "
            f"one: if you moved it aside, move its project folders into {place} "
            "afterwards, without replacing what is there."
        )
        if manifest.archive_begun:
            note += " Work sessions made meanwhile stay in the personal history."
    detail = (
        f"separated before, but shared with {personal.name} again: "
        f"{separate_text(shared)}. So {effect}.{note} To separate again, with Claude "
        f"closed: {_separate_again(manifest, shared, personal)}"
    )
    return Check(_SPLIT, "warn", detail)


def _leads_to_work(items: Sequence[str], personal: Account) -> Check:
    """The other way round, which no command here can put right."""
    places = " and ".join(short(personal.home / item) for item in items)
    verb = "leads" if len(items) == 1 else "lead"
    detail = (
        f"separated before, but {places} {verb} to the work folder now, so both "
        "accounts use that. Remove what leads there, and put the personal folder back "
        "in its place"
    )
    return Check(_SPLIT, "warn", detail)


def _is_unfinished(folder: Path) -> bool:
    """Whether only the last step of _replacing is left."""
    return not os.path.lexists(folder) and is_folder(_new_folder(folder))


def _not_a_folder(folder: Path) -> str:
    if _is_unfinished(folder):
        return (
            f"{short(folder)} is missing, as a repair stopped before its last step. "
            f"Its new copy is {short(_new_folder(folder))}"
        )
    if not os.path.lexists(folder):
        return f"there is no such folder any more: {short(folder)}"
    if folder.is_symlink():
        return f"{short(folder)} is now a link that Cerberus did not make"
    return f"{short(folder)} is no longer a folder"


def _separated(
    manifest: Manifest, account: Account, personal: Account, store: Store
) -> Check:
    """Whether what the migration recorded is still so."""
    if manifest.undo or interrupted(manifest):
        return Check(_SPLIT, "warn", state_text(store))
    base = standing(manifest)
    done = base.done if base else ()
    if shared := [item for item in done if shares(account, item, personal)]:
        return _shared_again(base, shared, personal)
    if base and (linked := shared_again(base)):
        return _leads_to_work(linked, personal)
    if gone := [i for i in done if not is_folder(account.home / i)]:
        folders = [account.home / item for item in gone]
        detail = f"were separated, but {'; '.join(map(_not_a_folder, folders))}"
        if lines := [_finishing(each) for each in folders if _is_unfinished(each)]:
            detail += f". To finish it, with Claude closed: {' && '.join(lines)}"
        return Check(_SPLIT, "warn", detail)
    if set(done) != set(ITEMS):
        return Check(_SPLIT, "warn", state_text(store))
    return Check(_SPLIT, "ok", f"separate from {personal.name}")


def split(account: Account, personal: Account, store: Store) -> Check:
    """What the migration has done, by its own record of it."""
    if account.label is personal.label:
        return Check(_SPLIT, "ok", f"{personal.name} has the same label")
    try:
        manifest = load(store.state_folder)
        if manifest is None or manifest.work != account.home:
            return _never_separated(account, personal, store)
        return _separated(manifest, account, personal, store)
    except MigrationError:
        record = short(manifest_path(store.state_folder))
        detail = (
            f"cannot tell what was separated: {record} cannot be used. Do not delete "
            f"it, as undoing needs it. More about it: {COMMAND}"
        )
        return Check(_SPLIT, "fail", detail)
