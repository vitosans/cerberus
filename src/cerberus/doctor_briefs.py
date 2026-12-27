"""Doctor's checks of the briefs that Cerberus keeps.

Only names, sizes, dates and permissions are looked at: no brief is opened.
"""

import time

from cerberus.brief_store import KEPT_DAYS, Kept, briefs_folder, clear_old, look_at_kept
from cerberus.doctor_checks import Check, reason
from cerberus.doctor_files import own_paths, private_check
from cerberus.migrate_files import short
from cerberus.migrate_state import some
from cerberus.migrate_texts import count_text, size_text
from cerberus.output import one_line
from cerberus.store import Store, StoreError

_NAME = "briefs"


def _records(store: Store) -> Check:
    """Of the labels that the briefs were issued with, which are kept for good."""
    try:
        count = store.brief_count()
    except StoreError:
        # The check of all records says what is wrong and what to do.
        detail = "briefs.json cannot be used, or has a wrong ID in it. See records"
        return Check(_NAME, "fail", detail)
    return Check(_NAME, "ok", f"{count_text(count, 'recorded label')} can be read")


def _clear(store: Store, now: float) -> None:
    clear_old(store, now)
    if look_at_kept(store, now).old:
        raise OSError("some of them could not be deleted")


def _what_goes(store: Store, kept: Kept) -> tuple[str, ...]:
    """What _clear deletes."""
    folder = one_line(short(briefs_folder(store)))
    briefs = count_text(kept.old, "brief")
    labels = "Its label stays" if kept.old == 1 else "Their labels stay"
    lines = [
        f"{folder}: {briefs} older than {KEPT_DAYS} days: deleted. {labels} recorded"
    ]
    if kept.old_folders:
        folders = count_text(kept.old_folders, "folder")
        lines.append(
            f"{folder}: {folders} left behind by an edit or an answer, as old: "
            "deleted, with what is in it"
        )
    return tuple(lines)


def _count(store: Store, kept: Kept, now: float) -> Check:
    if not kept.count:
        return Check(_NAME, "ok", "none kept")
    detail = f"{count_text(kept.count, 'brief')} kept, {size_text(kept.size)}"
    if not kept.old:
        return Check(_NAME, "ok", detail)
    are = "is" if kept.old == 1 else "are"
    detail += (
        f". {kept.old} of them {are} older than {KEPT_DAYS} days, to be cleared on "
        "the next handoff. To clear now: cerberus doctor --fix"
    )
    return Check(
        _NAME,
        "note",
        detail,
        fix=lambda: _clear(store, now),
        change=_what_goes(store, kept),
    )


def _edits(kept: Kept) -> list[Check]:
    if not kept.edits:
        return []
    names = some([one_line(short(path)) for path in kept.edits])
    detail = f"left behind by an edit, and can be deleted if not needed: {names}"
    return [Check(_NAME, "note", detail)]


def briefs(store: Store) -> list[Check]:
    folder, records = briefs_folder(store), _records(store)
    linked = [each for each in (store.state_folder, folder) if each.is_symlink()]
    if linked:
        detail = f"{one_line(short(linked[0]))} is a link, so it was not checked"
        return [Check(_NAME, "warn", detail), records]
    if not folder.exists():
        unusable = [records] if records.status != "ok" else []
        return [Check(_NAME, "ok", "none kept"), *unusable]
    private = private_check(_NAME, *own_paths(store, only=folder))
    now = time.time()
    try:
        kept = look_at_kept(store, now)
    except OSError as error:
        detail = f"cannot look at them: {reason(error)}"
        return [private, Check(_NAME, "warn", detail), records]
    return [private, _count(store, kept, now), *_edits(kept), records]
