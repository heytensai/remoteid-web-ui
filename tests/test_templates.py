"""Tests for the notification Jinja templates under templates/notifications/.

Issue #196 shipped malformed ``.j2`` templates: ``NotifierService.
_load_templates()`` catches ``TemplateError`` and only logs a warning, so a
broken template is silently skipped and its alerts never fire. These tests
compile every shipped template against the *real* Jinja environment from
``notifier`` (custom filters like ``json_escape`` are resolved at compile
time) and assert the directory layout matches what the runtime expects, so
the silent-skip failure modes fail loudly in the test suite instead.
"""

from pathlib import Path
from typing import List

import pytest

from config import VALID_EVENTS, VALID_NOTIFIER_TYPES
from notifier import TEMPLATE_DIR, _jinja_env

_TEMPLATE_ROOT = Path(TEMPLATE_DIR)


def _all_templates() -> List[Path]:
    """Return every shipped notification template, sorted for stable order."""
    return sorted(_TEMPLATE_ROOT.rglob("*.j2"))


def _template_id(path: Path) -> str:
    """Path of a template relative to the template root, for test ids."""
    return path.relative_to(_TEMPLATE_ROOT).as_posix()


# ---------------------------------------------------------------------------
# Compile check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("template", _all_templates(), ids=_template_id)
def test_template_compiles(template: Path) -> None:
    """Every .j2 file parses against the runtime Jinja environment.

    Raises TemplateSyntaxError (with file/line info) on malformed input,
    which is the #196 failure class.
    """
    _jinja_env.from_string(template.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Layout guards (other silent-skip failure modes in _load_templates)
# ---------------------------------------------------------------------------


def test_templates_found() -> None:
    """Guard: the compile check above must not pass vacuously on an empty glob."""
    assert _all_templates(), f"no templates found under {_TEMPLATE_ROOT}"


def test_template_names_are_valid_events() -> None:
    """A typo'd filename is skipped by _load_templates() with only a warning."""
    bad = [_template_id(p) for p in _all_templates() if p.stem not in VALID_EVENTS]
    assert not bad, f"templates with non-event names: {bad}"


def test_type_dirs_are_valid_notifier_types() -> None:
    """A typo'd directory name means its templates are never found at dispatch."""
    bad = [
        p.name for p in sorted(_TEMPLATE_ROOT.iterdir())
        if p.is_dir() and p.name not in VALID_NOTIFIER_TYPES
    ]
    assert not bad, f"non-notifier-type template directories: {bad}"


def test_every_type_covers_every_event() -> None:
    """A missing event template is skipped at dispatch with only a warning."""
    missing = {
        type_dir.name: sorted(VALID_EVENTS - {p.stem for p in type_dir.glob("*.j2")})
        for type_dir in sorted(_TEMPLATE_ROOT.iterdir())
        if type_dir.is_dir()
    }
    missing = {name: events for name, events in missing.items() if events}
    assert not missing, f"types missing event templates: {missing}"
