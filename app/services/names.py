def short_name(full_name: str | None) -> str:
    """``"Asha Rai"`` -> ``"Asha R."``: a first name and the initial of the last.

    How a person appears on something other people read, a review. The
    therapist who was reviewed knows who it is; nobody else needs the surname.
    A single name stays as it is, and a blank one becomes "Patient".
    """
    parts = (full_name or "").split()
    if not parts:
        return "Patient"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0].upper()}."
