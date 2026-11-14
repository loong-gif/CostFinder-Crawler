"""抽取质量审计（utils/extraction_quality_audit.py）的问题记录与报告结构。"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping


@dataclass
class TableAuditIssue:
    table: str
    row_id: Any
    severity: str
    issue_type: str
    detail: str
    business_name: str = ""
    label: str = ""

    def as_row(self) -> Dict[str, Any]:
        return {
            "table": self.table,
            "id": self.row_id,
            "severity": self.severity,
            "issue_type": self.issue_type,
            "detail": self.detail,
            "business_name": self.business_name,
            "label": self.label,
        }


@dataclass
class AuditReport:
    issues: List[TableAuditIssue] = field(default_factory=list)
    table_counts: Dict[str, int] = field(default_factory=dict)
    summary: Dict[str, Any] = field(default_factory=dict)
    duplicate_groups: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    @property
    def blocking_count(self) -> int:
        return sum(1 for issue in self.issues if issue.severity == "high")

    def as_summary(self) -> Dict[str, Any]:
        by_table = Counter(issue.table for issue in self.issues)
        by_type = Counter(issue.issue_type for issue in self.issues)
        high = Counter(
            issue.issue_type for issue in self.issues if issue.severity == "high"
        )
        return {
            "table_counts": self.table_counts,
            "total_issues": len(self.issues),
            "blocking_issues": self.blocking_count,
            "issues_by_table": dict(by_table),
            "issues_by_type": dict(by_type),
            "high_severity_by_type": dict(high),
            **self.summary,
        }


def norm_url(value: Any) -> str:
    return str(value or "").strip().lower().rstrip("/")


def business_name(business_id: Any, lookup: Mapping[Any, Mapping[str, Any]]) -> str:
    row = lookup.get(business_id) or {}
    return str(row.get("name") or row.get("business_name") or "").strip()


def add_issue(
    issues: List[TableAuditIssue],
    *,
    table: str,
    row_id: Any,
    severity: str,
    issue_type: str,
    detail: str,
    business_name: str = "",
    label: str = "",
) -> None:
    issues.append(
        TableAuditIssue(
            table=table,
            row_id=row_id,
            severity=severity,
            issue_type=issue_type,
            detail=detail,
            business_name=business_name,
            label=label,
        )
    )
