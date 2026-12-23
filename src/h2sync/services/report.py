from __future__ import annotations

import re

from h2sync.services.formatting import plural


def plan_notes(plan: dict) -> list[str]:
    """What changed on the server side since the device was last synced, in
    words for both the window and the terminal."""
    notes = []
    if plan.get("unreadable_names"):
        notes.append(
            f"{plural(plan['unreadable_names'], 'file name')} on the card can't be read as text, and "
            "songs with accents may be copied twice. Mount the card with the utf8 option before syncing."
        )
    if plan["inherited"]:
        notes.append(
            f"Using the choices saved for {plan['inherited']}. They're saved for this server "
            "when you sync or change them."
        )
    if plan["reidentified"]:
        notes.append(
            f"{plural(plan['reidentified'], 'synced song')} got new ids on this server and "
            "{} matched by {} files; nothing is copied again.".format(
                "was" if plan["reidentified"] == 1 else "were", "its" if plan["reidentified"] == 1 else "their"
            )
        )
    for m in plan["missing_playlists"]:
        where = (
            f"its {plural(m['tracks'], 'song')} and playlist file stay on the device until you untick it"
            if m["on_device"]
            else "untick it to stop looking for it"
        )
        hint = f" It looks like “{m['suggestion']}” now." if m["suggestion"] else ""
        notes.append(f"Chosen playlist “{m['name']}” isn't on the server: {where}.{hint}")
    if plan["repicked"]:
        notes.append(
            f"{plural(plan['repicked'], 'chosen album, track or artist', 'chosen albums, tracks or artists')}"
            " got new ids on the server and "
            "{} found again.".format("was" if plan["repicked"] == 1 else "were")
        )
    if plan["missing_picks"]:
        lost = plan.get("lost_picks") or []
        named = [n for n in lost if not re.fullmatch(r"[\w:.-]{16,}", n)]
        which = f": {', '.join(named[:5])}{'…' if len(named) > 5 else ''}" if named else ""
        notes.append(
            "{} no longer on the server{}.".format(plural(plan["missing_picks"], "choice is", "choices are"), which)
        )
    return notes
