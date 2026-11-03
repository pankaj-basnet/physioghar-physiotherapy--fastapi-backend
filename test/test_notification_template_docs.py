"""The placeholder table in docs/push_notifications.md is generated from the registry."""

from pathlib import Path

from app.services.notification_templates import DEFAULT_TEMPLATES

DOC = Path(__file__).parent.parent / "docs" / "push_notifications.md"
START = "<!-- placeholders:start -->"
END = "<!-- placeholders:end -->"


def expected_table() -> str:
    lines = ["| Type | Audience | Placeholders |", "|---|---|---|"]
    for definition in DEFAULT_TEMPLATES.values():
        names = ", ".join("`{%s}`" % p.name for p in definition.placeholders)
        lines.append(f"| `{definition.type}` | {definition.audience} | {names} |")
    return "\n".join(lines)


def test_the_documented_placeholders_match_the_registry():
    text = DOC.read_text(encoding="utf-8").replace("\r\n", "\n")
    documented = text.split(START)[1].split(END)[0].strip()

    assert documented == expected_table(), (
        "docs/push_notifications.md is out of date; replace the block between "
        f"the placeholder markers with:\n{expected_table()}"
    )
