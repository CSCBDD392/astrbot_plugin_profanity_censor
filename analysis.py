"""分析编排：把「某天的原始消息」变成「本日新词 + 严重度 + 成本」。

这一层不依赖 AstrBot，方便离线单测。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from ai import AiAnalyzer, AnalysisOutcome, SEVERITY_NAMES, Snippet
from lexicon import Hit, LexiconEngine
from store import MessageRecord


@dataclass
class DayReport:
    day: str
    total_messages: int = 0
    analyzed_messages: int = 0
    participants: int = 0
    local_hits: int = 0
    snippets_sent: int = 0
    new_terms: list[str] = field(default_factory=list)
    severity: dict[str, int] = field(default_factory=dict)
    already_existing: list[str] = field(default_factory=list)
    dropped_by_ai: list[str] = field(default_factory=list)
    ai_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    local_only: bool = False
    budget_state: str = "ok"
    written_path: str = ""
    backup_path: str = ""
    errors: list[str] = field(default_factory=list)

    def to_summary(self, currency: str = "CNY") -> str:
        lines = [
            f"【脏话巡查报告】{self.day}",
            f"消息 {self.total_messages} 条 / 去重人数 {self.participants}",
            f"本地命中 {self.local_hits} 处，送 AI 片段 {self.snippets_sent} 个",
            f"新增词 {len(self.new_terms)} 个，已存在 {len(self.already_existing)} 个，"
            f"AI 剔除 {len(self.dropped_by_ai)} 个",
        ]
        if self.new_terms:
            preview = "、".join(self.new_terms[:15])
            more = f" 等 {len(self.new_terms)} 个" if len(self.new_terms) > 15 else ""
            lines.append(f"新词：{preview}{more}")
        lines.append(
            f"AI 调用 {self.ai_calls} 次，token 入 {self.input_tokens} / 出 {self.output_tokens}，"
            f"本次花费约 {self.cost:.4f} {currency}"
        )
        if self.local_only:
            lines.append("（本次为本地模式，未调用 AI）")
        if self.budget_state in ("warn", "soft_stop", "hard_stop"):
            lines.append(f"预算状态：{self.budget_state}")
        if self.written_path:
            lines.append(f"已写入：{self.written_path}")
        if self.errors:
            lines.append("异常：" + "；".join(self.errors[:5]))
        return "\n".join(lines)


class DayAnalyzer:
    """把一天的消息按「本地粗筛 → AI 两轮」处理。"""

    def __init__(
        self,
        *,
        engine: LexiconEngine,
        analyzer: AiAnalyzer,
        max_snippets: int = 400,
        max_snippet_len: int = 40,
    ) -> None:
        self.engine = engine
        self.ai = analyzer
        self.max_snippets = max(1, max_snippets)
        self.max_snippet_len = max_snippet_len

    def build_snippets(
        self, records: list[MessageRecord]
    ) -> tuple[list[Snippet], list[str], list[str], int]:
        """粗筛：返回 (片段表, severe 词表, 普通命中词表, 命中总数)。"""
        severe: list[str] = []
        local_terms: list[str] = []
        snippet_map: dict[str, Snippet] = {}
        hit_count = 0
        severe_seen: set[str] = set()
        local_seen: set[str] = set()

        for rec in records:
            hits: list[Hit] = self.engine.scan(rec.text)
            if not hits:
                continue
            hit_count += len(hits)

            for hit in hits:
                if hit.tier == "severe":
                    if hit.term not in severe_seen:
                        severe_seen.add(hit.term)
                        severe.append(hit.term)
                    continue
                if hit.term not in local_seen:
                    local_seen.add(hit.term)
                    local_terms.append(hit.term)

            # severe 词所在的消息整条不送 AI（片段是从原文拼接的，
            # 只要同一句里有 severe 词，拼接结果必然把它带出去）。
            # 这是隐私红线：敏感内容永不外发给第三方模型。
            if any(h.tier == "severe" for h in hits):
                continue

            for text in self.engine.merge_snippets(rec.text, hits, max_snippets=2):
                text = text[: self.max_snippet_len]
                if not text:
                    continue
                terms = [h.term for h in hits]
                existing = snippet_map.get(text)
                if existing:
                    for t in terms:
                        if t not in existing.terms:
                            existing.terms.append(t)
                else:
                    snippet_map[text] = Snippet(text=text, terms=terms)

        snippets = list(snippet_map.values())[: self.max_snippets]
        return snippets, severe, local_terms, hit_count

    async def analyze_day(
        self,
        records: list[MessageRecord],
        *,
        day: date,
        known_terms: set[str],
    ) -> tuple[DayReport, AnalysisOutcome]:
        report = DayReport(day=day.isoformat())
        report.total_messages = len(records)
        report.participants = len({r.sender_id for r in records})
        report.analyzed_messages = sum(1 for r in records if r.text.strip())

        snippets, severe, local_terms, hit_count = self.build_snippets(records)
        report.local_hits = hit_count
        report.snippets_sent = len(snippets)

        outcome = await self.ai.run(snippets, severe_terms=severe, local_terms=local_terms)

        report.ai_calls = outcome.ai_calls
        report.input_tokens = outcome.input_tokens
        report.output_tokens = outcome.output_tokens
        report.cost = outcome.cost
        report.local_only = outcome.local_only
        report.budget_state = outcome.budget_state
        report.errors = list(outcome.errors)
        report.severity = {t: outcome.severity.get(t, 1) for t in outcome.confirmed}
        report.dropped_by_ai = list(outcome.dropped_terms)

        for term in outcome.confirmed:
            if term in known_terms:
                report.already_existing.append(term)
            else:
                report.new_terms.append(term)

        return report, outcome


def write_report(out_dir: Path, report: DayReport) -> Path:
    """把报告落盘为 JSON，便于事后审计。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{report.day}.json"
    payload = {
        "day": report.day,
        "messages": report.total_messages,
        "participants": report.participants,
        "local_hits": report.local_hits,
        "snippets_sent": report.snippets_sent,
        "new_terms": report.new_terms,
        "severity": {k: SEVERITY_NAMES.get(v, str(v)) for k, v in report.severity.items()},
        "already_existing": report.already_existing,
        "dropped_by_ai": report.dropped_by_ai,
        "ai_calls": report.ai_calls,
        "tokens": {"in": report.input_tokens, "out": report.output_tokens},
        "cost": round(report.cost, 6),
        "local_only": report.local_only,
        "budget_state": report.budget_state,
        "written_path": report.written_path,
        "errors": report.errors,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
