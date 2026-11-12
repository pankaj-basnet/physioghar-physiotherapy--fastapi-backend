"""The template registry and its renderer (pure code, no database)."""

import json

import pytest

from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    NotificationCategory,
    NotificationType,
)
from app.services.notification_templates import (
    DEFAULT_TEMPLATES,
    Audience,
    category_for,
    find_placeholders,
    find_stray_braces,
    render_template,
    validate_placeholders,
)

from .test_notification_copy_snapshot import REMINDER_TYPES, SNAPSHOT_PATH


class TestRenderTemplate:
    def test_replaces_allowed_tokens(self):
        text = render_template("Hi {name}, {n} left", {"name": "Sita", "n": 3}, {"name", "n"})
        assert text == "Hi Sita, 3 left"

    def test_a_missing_value_renders_empty(self):
        assert render_template("a {x} b", {}, {"x"}) == "a b"
        assert render_template("a {x} b", {"x": None}, {"x"}) == "a b"

    def test_a_token_that_is_not_allowed_is_left_alone(self):
        assert render_template("{ok} {nope}", {"ok": "1", "nope": "2"}, {"ok"}) == "1 {nope}"

    @pytest.mark.parametrize(
        "text",
        ["{0}", "{}", "{a.b}", "{a[0]}", "{a!r}", "{a:>5}", "{ a }", "}{"],
    )
    def test_anything_but_a_plain_identifier_token_is_literal(self, text):
        # Not str.format: no attribute or index access, no conversions.
        class Secret:
            token = "leaked"

        assert render_template(text, {"a": Secret(), "0": "x"}, {"a", "0"}) == text.strip()

    def test_a_value_is_never_rendered_again(self):
        assert render_template("{a}", {"a": "{b}", "b": "x"}, {"a", "b"}) == "{b}"

    def test_empty_fragments_do_not_leave_gaps(self):
        text = render_template(
            "Not approved. {reason} You can reapply.", {"reason": ""}, {"reason"}
        )
        assert text == "Not approved. You can reapply."

    def test_a_value_is_not_rewritten_by_the_renderer(self):
        assert render_template("{t}", {"t": "a  b"}, {"t"}) == "a  b"
        assert render_template("New: {t} ready", {"t": "Week  3"}, {"t"}) == "New: Week  3 ready"

    def test_a_gap_in_the_template_itself_is_collapsed(self):
        assert render_template("a   {t}  b", {"t": "x"}, {"t"}) == "a x b"

    def test_consecutive_empty_fragments_leave_one_space(self):
        values = {"x": "", "y": ""}
        assert render_template("a {x} {y} b", values, {"x", "y"}) == "a b"
        assert render_template("a {x}{y} b", values, {"x", "y"}) == "a b"

    def test_an_empty_fragment_next_to_a_filled_one_keeps_the_gaps_around_the_filled_one(self):
        values = {"x": "", "y": "q"}
        assert render_template("a {x} {y} b", values, {"x", "y"}) == "a q b"
        assert render_template("a {y} {x} b", values, {"x", "y"}) == "a q b"

    def test_a_leading_empty_fragment_leaves_no_leading_space(self):
        assert render_template("{x} You can reapply.", {"x": ""}, {"x"}) == "You can reapply."

    def test_trailing_empty_fragment_is_trimmed(self):
        assert render_template("Paid. {extra}", {"extra": ""}, {"extra"}) == "Paid."


class TestPlaceholderHelpers:
    def test_find_lists_each_name_once_in_order(self):
        assert find_placeholders("{b} {a} {b} {{c}} {1}") == ["b", "a", "c"]

    def test_validate_returns_the_unknown_names(self):
        assert validate_placeholders("{a} {x} {y} {x}", ["a"]) == ["x", "y"]

    def test_validate_accepts_text_without_tokens(self):
        assert validate_placeholders("plain 50% {", []) == []


class TestRegistry:
    def test_every_default_uses_only_its_own_placeholders(self):
        for definition in DEFAULT_TEMPLATES.values():
            used = set(find_placeholders(definition.title)) | set(
                find_placeholders(definition.body)
            )
            assert used <= definition.names, (definition.type, definition.audience)

    def test_every_declared_placeholder_is_used(self):
        # An unused placeholder tells admins they can use something that the
        # default copy never shows; it is still allowed, but flag the drift.
        for definition in DEFAULT_TEMPLATES.values():
            used = set(find_placeholders(definition.title)) | set(
                find_placeholders(definition.body)
            )
            assert definition.names <= used, (definition.type, definition.audience)

    def test_placeholder_names_are_unique_within_a_template(self):
        for definition in DEFAULT_TEMPLATES.values():
            names = [p.name for p in definition.placeholders]
            assert len(names) == len(set(names))

    def test_keys_match_the_definitions(self):
        for (type_, audience), definition in DEFAULT_TEMPLATES.items():
            assert (definition.type, definition.audience) == (type_, audience)

    def test_every_producer_variant_has_a_definition(self):
        snapshot = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
        emitted = {
            (NotificationType(row["type"]), Audience(row["recipientRole"]))
            for rows in snapshot.values()
            for row in rows
        }
        reminders = {
            key for key in DEFAULT_TEMPLATES if str(key[0]) in REMINDER_TYPES
        }
        assert emitted | reminders == set(DEFAULT_TEMPLATES)
        assert emitted.isdisjoint(reminders)

    def test_every_notification_type_has_a_definition(self):
        assert {type_ for type_, _ in DEFAULT_TEMPLATES} == set(NotificationType)

    def test_the_examples_render_to_sensible_copy(self):
        for definition in DEFAULT_TEMPLATES.values():
            values = {p.name: p.example for p in definition.placeholders}
            for text in (definition.title, definition.body):
                rendered = render_template(text, values, definition.names)
                assert rendered
                assert "{" not in rendered and "}" not in rendered
                assert "  " not in rendered
                assert 1 <= len(definition.title) <= 120
                assert 1 <= len(definition.body) <= 500

    def test_category_comes_from_the_type_map(self):
        for (type_, _), definition in DEFAULT_TEMPLATES.items():
            assert definition.category is CATEGORY_BY_TYPE[type_]
            assert category_for(type_) is definition.category
        assert category_for("PAYMENT_RECEIVED") is NotificationCategory.PAYMENTS


class TestStrayBraces:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("{ when }", ["{ when }"]),
            ("on {when", ["{when"]),
            ("on {when }", ["{when }"]),
            ("on when}", ["}"]),
            ("{{when}}", ["{", "}"]),
            ("{when} and {nope}", []),
            ("no braces", []),
        ],
    )
    def test_finds_braces_that_are_not_a_plain_token(self, text, expected):
        assert find_stray_braces(text) == expected

    def test_no_default_template_has_a_stray_brace(self):
        for definition in DEFAULT_TEMPLATES.values():
            assert find_stray_braces(definition.title) == []
            assert find_stray_braces(definition.body) == []
