"""``FinalReport`` 1.3.2: 1.3.1 with three more chart variants (``columns``, ``line``, ``waterfall``).

Why a new version: a stored 1.3.1 document must keep meaning what it meant, and html-v3 / html-v4 (which present
1.3.1) do not know the new variants. Only the section's block vocabulary changes (``visual_content_v132``); items,
limits, references and introspection are 1.3.1's. The models SUBCLASS the 1.3.1 ones, so every consumer typed for a
1.3.1 report (presenter, AI designer, composition validation) accepts a 1.3.2 one unchanged; an AI layout shows the
new variants as its bars (same figures) until its design system knows them.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import Field

from .final_report_v13 import MAX_REPORT_ITEMS, AttentionGridItem, MethodologyNotesItem13, NotesItem13
from .final_report_v131 import FinalReportV131, HeroItem131, MetricStripItem131, SectionItem131
from .versions import FINAL_REPORT_SCHEMA_1_3_2
from .visual_content import MAX_BLOCKS_PER_SECTION_13, MAX_SECONDARY_BLOCKS
from .visual_content_v132 import ReportBlock132

SCHEMA_VERSION = FINAL_REPORT_SCHEMA_1_3_2


class SectionItem132(SectionItem131):
    blocks: Annotated[list[ReportBlock132], Field(max_length=MAX_BLOCKS_PER_SECTION_13)] = Field(default_factory=list)
    secondary_blocks: Annotated[list[ReportBlock132], Field(max_length=MAX_SECONDARY_BLOCKS)] = Field(
        default_factory=list)


ReportItem132 = Annotated[
    Union[HeroItem131, MetricStripItem131, SectionItem132, AttentionGridItem, NotesItem13, MethodologyNotesItem13],
    Field(discriminator="type"),
]


class FinalReportV132(FinalReportV131):
    schema_version: Literal["1.3.2"] = SCHEMA_VERSION
    items: Annotated[list[ReportItem132], Field(min_length=1, max_length=MAX_REPORT_ITEMS)]


def final_report_v132_json_schema() -> dict:
    return FinalReportV132.model_json_schema()
