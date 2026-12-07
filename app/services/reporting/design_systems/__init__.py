"""Report design systems (files the AI renderer is guided by). See ``registry`` and ``manifest``."""
from .manifest import (
    LAYOUT_CONTRACT_V1, REFERENCE_TAGS, STRUCTURAL_ELEMENTS, DesignSystemManifest, ManifestComponent, TextStyle,
)
from .registry import (
    DesignExample, DesignSystem, DesignSystemError, DesignSystemRegistry, InvalidDesignSystemError,
    UnknownDesignSystemError, design_systems, load_design_system,
)

DEFAULT_DESIGN_SYSTEM_ID = "aklara-pulso"  # the look chosen for new reports; aklara-editorial stays selectable

__all__ = [
    "DEFAULT_DESIGN_SYSTEM_ID", "LAYOUT_CONTRACT_V1", "REFERENCE_TAGS", "STRUCTURAL_ELEMENTS", "DesignExample",
    "DesignSystem", "DesignSystemError", "DesignSystemManifest", "DesignSystemRegistry", "InvalidDesignSystemError",
    "ManifestComponent", "TextStyle", "UnknownDesignSystemError", "design_systems", "load_design_system",
]
