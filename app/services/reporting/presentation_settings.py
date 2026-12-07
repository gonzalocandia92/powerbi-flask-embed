"""How a report is PRESENTED: the standard deterministic HTML (default) or an AI design over a design system.

Pure contract (no DB, no model, no renderer). A definition carries a ``PresentationSettings``; a run freezes it in
its snapshot as the OPTIONAL, versioned ``presentation`` block (like ``period``): snapshots without it are
deterministic runs, which is what every run created before the AI renderer is.

``REPORT_AI_PRESENTATION_ENABLED`` is the global kill switch. ON by default: only an explicit off value (``0``,
``false``, ``no``, ``off``) disables it. Off, no run calls the designer whatever its settings say, and the frozen block
stays in the snapshot untouched. Definitions are deterministic unless they ask for AI, so "on" by itself changes
nothing for a report that did not opt in.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

PRESENTATION_DETERMINISTIC = "deterministic"
PRESENTATION_AI = "ai"
PRESENTATION_MODES = (PRESENTATION_DETERMINISTIC, PRESENTATION_AI)
PRESENTATION_BLOCK_VERSION = 1
KILL_SWITCH = "REPORT_AI_PRESENTATION_ENABLED"
_FALSE = ("0", "false", "no", "off")


@dataclass(frozen=True)
class PresentationSettings:
    mode: str = PRESENTATION_DETERMINISTIC
    design_system_id: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in PRESENTATION_MODES:
            raise ValueError(f"presentation mode must be one of {PRESENTATION_MODES}, got {self.mode!r}")
        if self.mode == PRESENTATION_AI and not (self.design_system_id or "").strip():
            raise ValueError("an AI presentation needs a design_system_id")

    @property
    def is_ai(self) -> bool:
        return self.mode == PRESENTATION_AI

    def to_payload(self) -> dict[str, Any]:
        return {"version": PRESENTATION_BLOCK_VERSION, "mode": self.mode, "design_system_id": self.design_system_id}

    @classmethod
    def from_payload(cls, block: Mapping[str, Any] | None) -> "PresentationSettings":
        if not isinstance(block, Mapping):
            return DETERMINISTIC
        version = block.get("version", PRESENTATION_BLOCK_VERSION)
        if version != PRESENTATION_BLOCK_VERSION:
            raise ValueError(f"Unsupported presentation block version: {version!r}")
        return cls(mode=block.get("mode") or PRESENTATION_DETERMINISTIC,
                   design_system_id=block.get("design_system_id"))


DETERMINISTIC = PresentationSettings()

# Where a definition keeps its settings: ``analytical_report_definitions.config_json["presentation"]`` (the column
# the model reserves for options that must not need a column each). Absent = deterministic.
DEFINITION_CONFIG_KEY = "presentation"


def parse_presentation(raw: Any, *, design_system_ids: Iterable[str]) -> PresentationSettings:
    """A request's ``presentation`` object -> settings, with messages for the person who sent it.

    ``None`` (an old client, or a definition saved before the AI renderer) is deterministic. An AI presentation
    must name one of ``design_system_ids`` (the registry's folders). The kill switch is NOT checked here: a
    definition may be saved in AI mode while it is off, and its runs then record ``ai_presentation_disabled``.
    """
    if raw is None:
        return DETERMINISTIC
    if not isinstance(raw, Mapping):
        raise ValueError("La presentación debe ser un objeto.")
    mode = raw.get("mode") or PRESENTATION_DETERMINISTIC
    if mode not in PRESENTATION_MODES:
        raise ValueError("La presentación debe ser 'deterministic' o 'ai'.")
    if mode == PRESENTATION_DETERMINISTIC:
        return DETERMINISTIC
    design_system_id = raw.get("design_system_id")
    if not isinstance(design_system_id, str) or design_system_id not in set(design_system_ids):
        raise ValueError("Elegí un design system disponible para la presentación con IA.")
    return PresentationSettings(PRESENTATION_AI, design_system_id)


def presentation_from_config(config: Mapping[str, Any] | None) -> PresentationSettings:
    """A definition's stored settings (``config_json``); deterministic when it has none."""
    return PresentationSettings.from_payload((config or {}).get(DEFINITION_CONFIG_KEY))


def config_with_presentation(config: Mapping[str, Any] | None, settings: PresentationSettings | None) -> dict | None:
    """``config`` with ``settings`` stored (an AI block) or removed (deterministic). Other keys are kept."""
    updated = {key: value for key, value in (config or {}).items() if key != DEFINITION_CONFIG_KEY}
    if isinstance(settings, PresentationSettings) and settings.is_ai:
        updated[DEFINITION_CONFIG_KEY] = settings.to_payload()
    return updated or None


def ai_presentation_enabled(config: Mapping[str, Any] | None = None) -> bool:
    """The kill switch, from the app config first and the environment otherwise. ON unless explicitly turned off
    (``0``/``false``/``no``/``off``); unset or empty keeps the default."""
    raw = (config or {}).get(KILL_SWITCH)
    if raw is None:
        raw = os.getenv(KILL_SWITCH)
    value = "" if raw is None else str(raw).strip().lower()
    return value not in _FALSE
