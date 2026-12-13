"""AI 两轮识别 + 成本控制。

流程：
1. 本地粗筛把整天消息压成「疑似片段」列表，每个片段携带它命中的词。
2. 第一轮：片段按编号批量送入 AI，判断哪些片段确实含脏话（去掉误报）。
   输出仅 {n:[干净编号]}，一行 JSON。
3. 第二轮：只对「第一轮确认」且「非 severe」的去重候选词做 severity 分级，
   输出仅 {"词":0-3}，一行 JSON。
4. 累计 token 并按配置单价估算花费；超周预算自动降级为纯本地模式。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Prompt（尽量短，节省 token）
# ---------------------------------------------------------------------------

ROUND1_SYSTEM = (
    "你是中文脏话审核器。输入是带编号的用户聊天片段（已去标点）。"
    "判断每个片段是否含侮辱/辱骂/性暗示/歧视/威胁类脏话。"
    "只输出一行JSON：{\"n\":[不含脏话的编号]}，不要解释。"
)

ROUND2_SYSTEM = (
    "脏话严重度评级。对每个词给等级："
    "3极端(涉政/涉黄/暴力威胁) 2严重侮辱 1轻度或口头禅或玩笑 0非脏话。"
    "只输出一行JSON：{\"词\":等级}，不要解释。"
)

SEVERITY_NAMES = {3: "severe", 2: "high", 1: "low", 0: "none"}


@dataclass
class AiCallResult:
    ok: bool
    text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    error: str = ""


@dataclass
class Snippet:
    """送 AI 的一个疑似片段（已合并去重）。"""

    text: str
    terms: list[str] = field(default_factory=list)
    """该片段命中的本地词条。"""


# ---------------------------------------------------------------------------
# 成本控制
# ---------------------------------------------------------------------------


@dataclass
class CostTracker:
    """累加 token 与花费，并按滚动 7 天预算拦截调用。"""

    path: Path
    price_in_per_1k: float = 0.002
    price_out_per_1k: float = 0.008
    weekly_budget: float = 10.0
    weekly_hard: float = 20.0

    daily_out: dict[str, float] = field(default_factory=dict)
    last_run_cost: float = 0.0
    last_run_in: int = 0
    last_run_out: int = 0

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        raw = data.get("daily", {})
        if isinstance(raw, dict):
            for k, v in raw.items():
                with contextlib.suppress(TypeError, ValueError):
                    self.daily_out[str(k)] = float(v)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "daily": self.daily_out,
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "prices": {
                "in_per_1k": self.price_in_per_1k,
                "out_per_1k": self.price_out_per_1k,
            },
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def week_cost(self, ref: date | None = None) -> float:
        ref = ref or date.today()
        total = 0.0
        for i in range(7):
            total += self.daily_out.get(date.fromordinal(ref.toordinal() - i).isoformat(), 0.0)
        return total

    def budget_state(self, ref: date | None = None) -> str:
        """ok / warn / soft_stop / hard_stop"""
        cost = self.week_cost(ref)
        if cost >= self.weekly_hard:
            return "hard_stop"
        if cost >= self.weekly_budget:
            return "soft_stop"
        if cost >= self.weekly_budget * 0.8:
            return "warn"
        return "ok"

    def record(self, input_tokens: int, output_tokens: int, ref: date | None = None) -> float:
        ref = ref or date.today()
        cost = (input_tokens / 1000.0) * self.price_in_per_1k + (
            output_tokens / 1000.0
        ) * self.price_out_per_1k
        key = ref.isoformat()
        self.daily_out[key] = round(self.daily_out.get(key, 0.0) + cost, 6)
        self.last_run_cost += cost
        self.last_run_in += input_tokens
        self.last_run_out += output_tokens
        return cost

    def begin_run(self) -> None:
        self.last_run_cost = 0.0
        self.last_run_in = 0
        self.last_run_out = 0


# ---------------------------------------------------------------------------
# 响应解析
# ---------------------------------------------------------------------------

_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


def extract_json(text: str) -> dict[str, Any] | list[Any] | None:
    """从模型输出里挖出第一个 JSON 对象/数组，容忍 ```json 包裹和前后废话。"""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    with contextlib.suppress(json.JSONDecodeError):
        obj = json.loads(cleaned)
        if isinstance(obj, (dict, list)):
            return obj
    m = _JSON_BLOCK.search(cleaned)
    if m:
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(m.group(0))
            if isinstance(obj, (dict, list)):
                return obj
    return None


def parse_round1(text: str, valid_ids: set[int]) -> set[int]:
    """解析第一轮：返回「不含脏话」的编号集合。解析失败返回空集（全部保留，偏保守）。"""
    obj = extract_json(text)
    ids: set[int] = set()
    raw: Any = None
    if isinstance(obj, dict):
        for key in ("n", "clean", "drop", "ok"):
            if key in obj:
                raw = obj[key]
                break
    elif isinstance(obj, list):
        raw = obj
    if isinstance(raw, list):
        for item in raw:
            with contextlib.suppress(TypeError, ValueError):
                i = int(item)
                if i in valid_ids:
                    ids.add(i)
    elif isinstance(raw, (int, str)) and not isinstance(raw, bool):
        with contextlib.suppress(TypeError, ValueError):
            i = int(raw)
            if i in valid_ids:
                ids.add(i)
    return ids


def parse_round2(text: str, candidates: list[str]) -> dict[str, int]:
    """解析第二轮：返回 {词: 0-3}，词必须在候选表内，等级截断到 0-3。"""
    obj = extract_json(text)
    if not isinstance(obj, dict):
        return {}
    # 兼容被包了一层 {"r": {...}} 的情况
    for wrapper in ("r", "res", "result", "data"):
        inner = obj.get(wrapper)
        if isinstance(inner, dict) and not any(k in obj for k in candidates):
            obj = inner
            break

    allowed = set(candidates)
    out: dict[str, int] = {}
    for key, value in obj.items():
        if key not in allowed:
            continue
        if isinstance(value, bool):
            continue
        try:
            level = int(value)
        except (TypeError, ValueError):
            continue
        out[key] = max(0, min(3, level))
    return out


# ---------------------------------------------------------------------------
# 两轮调用
# ---------------------------------------------------------------------------


@dataclass
class AnalysisOutcome:
    confirmed: list[str] = field(default_factory=list)
    """最终确认的脏话词（按首次出现顺序）。"""
    severity: dict[str, int] = field(default_factory=dict)
    dropped_terms: list[str] = field(default_factory=list)
    """第一轮判定为非脏话而被剔除的词。"""
    ai_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    local_only: bool = False
    budget_state: str = "ok"
    errors: list[str] = field(default_factory=list)


class AiAnalyzer:
    """封装两轮 AI 调用，所有额度/预算检查集中在这里。"""

    def __init__(
        self,
        *,
        call_llm: Callable[[str, str, int], Any],
        cost: CostTracker,
        round1_max: int = 60,
        round2_max: int = 80,
        max_calls: int = 8,
        round1_enabled: bool = True,
        local_only: bool = False,
        timeout: float = 120.0,
    ) -> None:
        self.call_llm = call_llm
        """async (system_prompt, user_prompt, max_tokens) -> AiCallResult"""
        self.cost = cost
        self.round1_max = max(1, round1_max)
        self.round2_max = max(1, round2_max)
        self.max_calls = max(0, max_calls)
        self.round1_enabled = round1_enabled
        self.local_only = local_only
        self.timeout = timeout

    async def _one(self, system: str, user: str, max_tokens: int) -> AiCallResult:
        try:
            result = await asyncio.wait_for(
                self.call_llm(system, user, max_tokens), timeout=self.timeout
            )
        except asyncio.TimeoutError:
            return AiCallResult(ok=False, error="LLM 调用超时")
        except Exception as exc:  # noqa: BLE001 - 任何异常都不能中断整轮分析
            return AiCallResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if not isinstance(result, AiCallResult):
            return AiCallResult(ok=False, error="LLM 返回类型异常")
        return result

    def _can_call(self) -> tuple[bool, str]:
        if self.local_only:
            return False, "纯本地模式"
        state = self.cost.budget_state()
        if state in ("soft_stop", "hard_stop"):
            return False, "周预算已用尽"
        return True, ""

    @staticmethod
    def _chunks(items: list[Any], size: int) -> list[list[Any]]:
        return [items[i : i + size] for i in range(0, len(items), size)]

    async def _accumulate(self, outcome: AnalysisOutcome, res: AiCallResult) -> None:
        outcome.ai_calls += 1
        outcome.input_tokens += res.input_tokens
        outcome.output_tokens += res.output_tokens
        self.cost.record(res.input_tokens, res.output_tokens)

    async def run(
        self,
        snippets: list[Snippet],
        severe_terms: list[str],
        local_terms: list[str] | None = None,
    ) -> AnalysisOutcome:
        """执行两轮分析。

        Args:
            snippets: 本地粗筛出的疑似片段（带命中词，已去重）。
            severe_terms: 本地直接判 severe 的词，**永不**发送给 AI（敏感内容不外发）。
            local_terms: 除 severe 外、本地已确认的脏话词。它们仍需经第一轮
                确认其所在片段，但不重复去重。
        """
        outcome = AnalysisOutcome(local_only=self.local_only)
        self.cost.begin_run()
        outcome.budget_state = self.cost.budget_state()
        if outcome.budget_state in ("soft_stop", "hard_stop"):
            outcome.local_only = True
            outcome.errors.append(
                f"周预算已用尽（{self.cost.week_cost():.2f} 元），本次仅用本地规则。"
            )
        local_terms = local_terms or []

        # severe 词直接采信本地结论，不送 AI
        confirmed: list[str] = []
        seen: set[str] = set()
        for term in [*severe_terms, *local_terms]:
            if term not in seen:
                seen.add(term)
                confirmed.append(term)

        # ---------- 第一轮 ----------
        if snippets and not outcome.local_only:
            # 所有非 severe 的候选词都要经过第一轮片段复核
            pending_terms = {t for t in confirmed if t not in set(severe_terms)}
            calls = 0
            kept_snippets: set[str] = set()
            for batch in self._chunks(snippets, self.round1_max):
                if calls >= self.max_calls:
                    outcome.errors.append(
                        f"第一轮达到调用上限（{self.max_calls} 次），其余片段按本地结果保留。"
                    )
                    kept_snippets.update(s.text for s in batch)
                    continue
                ok, why = self._can_call()
                if not ok:
                    if why:
                        outcome.errors.append(f"第一轮提前结束：{why}")
                    kept_snippets.update(s.text for s in batch)
                    continue
                payload = "\n".join(f"{i+1}.{s.text}" for i, s in enumerate(batch))
                res = await self._one(
                    ROUND1_SYSTEM,
                    payload,
                    max_tokens=min(320, 20 + len(batch) * 4),
                )
                calls += 1
                await self._accumulate(outcome, res)
                if not res.ok:
                    outcome.errors.append(f"第一轮失败：{res.error}")
                    kept_snippets.update(s.text for s in batch)
                    continue
                clean_idx = parse_round1(res.text, set(range(1, len(batch) + 1)))
                for i, snip in enumerate(batch, start=1):
                    if i not in clean_idx:
                        kept_snippets.add(snip.text)

            # 按「词所在片段是否被保留」收敛候选词
            surviving: set[str] = set()
            for snip in snippets:
                if snip.text in kept_snippets:
                    surviving.update(snip.terms)
            dropped = [t for t in confirmed if t in pending_terms and t not in surviving]
            confirmed = [t for t in confirmed if t not in set(dropped)]
            outcome.dropped_terms = dropped

        # ---------- 第二轮（只对非 severe 词分级） ----------
        candidates = [t for t in confirmed if t not in set(severe_terms)]
        if candidates and not outcome.local_only:
            calls = 0
            for batch in self._chunks(candidates, self.round2_max):
                if calls >= self.max_calls:
                    outcome.errors.append(f"第二轮达到调用上限（{self.max_calls} 次）。")
                    break
                ok, why = self._can_call()
                if not ok:
                    if why:
                        outcome.errors.append(f"第二轮提前结束：{why}")
                    break
                res = await self._one(
                    ROUND2_SYSTEM,
                    ",".join(batch),
                    max_tokens=min(1024, 24 + len(batch) * 6),
                )
                calls += 1
                await self._accumulate(outcome, res)
                if not res.ok:
                    outcome.errors.append(f"第二轮失败：{res.error}")
                    continue
                outcome.severity.update(parse_round2(res.text, batch))

        # 兜底：拿不到 AI 等级时用本地默认等级，避免把「没判」当成「不是脏话」
        for term in candidates:
            outcome.severity.setdefault(term, 1)
        for term in severe_terms:
            outcome.severity[term] = 3

        # 第二轮判 0 的词剔除（AI 明确说不是脏话）
        outcome.confirmed = [t for t in confirmed if outcome.severity.get(t, 1) > 0]
        outcome.cost = self.cost.last_run_cost
        outcome.budget_state = self.cost.budget_state()
        return outcome
