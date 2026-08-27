"""Defect ledger — the ground truth for what is wrong with the seed data.

Every generator records the defects it injects. Phase 2's readiness assessment
is graded against this file: if the assessment misses a defect class that the
ledger contains, the assessment was not thorough enough.
"""

from collections import Counter
from dataclasses import dataclass, field, asdict


@dataclass
class Defect:
    defect_type: str   # e.g. STATUS_ENUM_DRIFT
    system: str        # dynamodb | rds | s3 | ticketing
    record_id: str
    detail: str
    blocks: str        # what agent capability this breaks


@dataclass
class Ledger:
    defects: list[Defect] = field(default_factory=list)

    def add(self, defect_type: str, system: str, record_id: str, detail: str, blocks: str) -> None:
        self.defects.append(Defect(defect_type, system, record_id, detail, blocks))

    def summary(self) -> dict[str, int]:
        return dict(sorted(Counter(d.defect_type for d in self.defects).items()))

    def by_system(self) -> dict[str, int]:
        return dict(sorted(Counter(d.system for d in self.defects).items()))

    def to_dict(self) -> dict:
        return {
            "total_defects": len(self.defects),
            "by_type": self.summary(),
            "by_system": self.by_system(),
            "defects": [asdict(d) for d in self.defects],
        }
