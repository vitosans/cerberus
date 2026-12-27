"""Doctor's checks of the briefs that Cerberus keeps.

Only names, sizes, dates and permissions are looked at: no brief is opened.
"""

import time

from cerberus.brief_store import KEPT_DAYS, Kept, briefs_folder, look_at_kept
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


def _count(kept: Kept) -> Check:
    if not kept.count:
        return Check(_NAME, "ok", "none kept")
    detail = f"{count_text(kept.count, 'brief')} kept, {size_text(kept.size)}"
    if not kept.old:
        return Check(_NAME, "ok", detail)
    are = "is" if kept.old == 1 else "are"
    detail += (
        f". {kept.old} of them {are} older than {KEPT_DAYS} days, to be cleared on "
        "the next handoff"
    )
    return Check(_NAME, "note", detail)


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
    try:
        kept = look_at_kept(store, time.time())
    except OSError as error:
        detail = f"cannot look at them: {reason(error)}"
        return [private, Check(_NAME, "warn", detail), records]
    return [private, _count(kept), *_edits(kept), records]
