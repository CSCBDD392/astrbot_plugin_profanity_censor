"""AstrBot 插件：脏话巡查与词库归档。

功能：
1. 采集私聊与群聊消息（默认 OneBot 11，可配置为任意平台），按日落盘。
2. 每天定时把当日消息用「本地规则粗筛 + AI 两轮识别」处理。
3. 按目标 JSON 文件现有结构把新词写回桌面词库文件。

成本控制：本地粗筛只送疑似片段；第一轮只回编号；第二轮只回等级；
两轮都限制 max_tokens；滚动 7 天预算超限自动降级为纯本地模式。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star

_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from ai import AiAnalyzer, AiCallResult, CostTracker  # noqa: E402
from analysis import DayAnalyzer, write_report  # noqa: E402
from json_store import JsonWriteError, existing_terms, load_plan, write_result  # noqa: E402
from lexicon import (  # noqa: E402
    LexiconEngine,
    dedup_keep_order,
    load_bundled_lexicon,
    load_external_wordlist,
    normalize_text,
)
from paths import desktop_dir, resolve_path  # noqa: E402
from store import MessageRecord, MessageStore  # noqa: E402

PLUGIN_NAME = "astrbot_plugin_profanity_censor"
MAX_TEXT_LEN = 500
"""单条消息入库的最大长度，避免超长消息拖垮分析。"""


class ProfanityCensorPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        self._day = ""  # 当前调度对应的日期
        self._last_tick = 0.0
        self._task: asyncio.Task | None = None
        self._running_analysis = False
        self._lock = asyncio.Lock()

        self.store: MessageStore | None = None
        self.cost: CostTracker | None = None
        self.engine: LexiconEngine = LexiconEngine()
        self._capture_enabled = True
        self._state_dir = ""
        self._init_paths()

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------

    def _init_paths(self) -> None:
        raw = str(self.config.get("state_dir", "") or "").strip()
        if raw:
            root = resolve_path(raw, _PLUGIN_DIR)
        else:
            root = _PLUGIN_DIR / "data"
            # AstrBot 提供了 data/plugin_data/<插件名> 目录，优先使用
            with contextlib.suppress(Exception):
                from astrbot.core.star.star_tools import StarTools

                root = StarTools.get_data_dir(PLUGIN_NAME)
        self._state_dir = str(root)
        self.store = MessageStore(root, keep_days=int(self.config.get("keep_days", 30) or 30))
        self.cost = CostTracker(
            path=root / "cost.json",
            price_in_per_1k=float(self.config.get("price_per_1k_input", 0.002) or 0.002),
            price_out_per_1k=float(self.config.get("price_per_1k_output", 0.008) or 0.008),
            weekly_budget=float(self.config.get("weekly_budget", 10) or 10),
            weekly_hard=float(self.config.get("weekly_budget_hard", 20) or 20),
        )
        self.cost.load()
        self._build_engine()

    @property
    def _has_data_dir(self) -> bool:
        """兼容旧版 AstrBot（无 StarTools.get_data_dir）。"""
        return True

    def _build_engine(self) -> None:
        severe, seed, ambiguous = load_bundled_lexicon()

        extra_words = self.config.get("extra_words", [])
        if isinstance(extra_words, list):
            seed = list(seed) + [str(w).strip() for w in extra_words if str(w).strip()]

        external = str(self.config.get("external_wordlist_path", "") or "").strip()
        if external:
            path = resolve_path(external, _PLUGIN_DIR)
            words = load_external_wordlist(path)
            if words:
                logger.info(f"[{PLUGIN_NAME}] 载入外部词库 {len(words)} 条：{path}")
                # 外部词库的词同样视为候选，仍需 AI 复核
                seed = list(seed) + words

        whitelist = self.config.get("whitelist_words", [])
        self.engine = LexiconEngine(
            severe_terms=severe,
            seed_terms=seed,
            ambiguous_terms=ambiguous,
            whitelist=[str(w) for w in whitelist] if isinstance(whitelist, list) else [],
        )

    async def initialize(self) -> None:
        # 检查外部词库是否比插件内置更新，刷新引擎
        self._build_engine()
        self._capture_enabled = bool(self.config.get("enable_capture", True))

        self._task = asyncio.create_task(self._scheduler_loop(), name="profanity_censor_scheduler")
        logger.info(
            f"[{PLUGIN_NAME}] 已启动。数据目录={self._state_dir}，"
            f"结果文件={self._output_path()}"
        )

        # 启动时补跑最近漏掉的日期
        asyncio.create_task(self._catchup(), name="profanity_censor_catchup")

    async def terminate(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        logger.info(f"[{PLUGIN_NAME}] 已停止。")

    # ------------------------------------------------------------------
    # 配置辅助
    # ------------------------------------------------------------------

    def _output_path(self) -> Path:
        base = str(self.config.get("output_json_path", "") or "").strip()
        path = resolve_path(base, _PLUGIN_DIR)
        # 只给了目录：补默认文件名
        if path.exists() and path.is_dir():
            path = path / "SensitiveLexicon.json"
        return path

    def _analysis_time(self) -> tuple[int, int]:
        raw = str(self.config.get("analysis_time", "03:30") or "03:30").strip()
        try:
            hh, mm = raw.replace("：", ":").split(":")
            hour, minute = int(hh), int(mm)
            if 0 <= hour < 24 and 0 <= minute < 60:
                return hour, minute
        except (ValueError, AttributeError):
            pass
        logger.warning(f"[{PLUGIN_NAME}] analysis_time 配置非法（{raw}），回退 03:30")
        return 3, 30

    def _target_day(self, now: datetime | None = None) -> date:
        now = now or datetime.now()
        mode = str(self.config.get("analysis_target_day", "yesterday") or "yesterday")
        return now.date() if mode == "today" else (now.date() - timedelta(days=1))

    # ------------------------------------------------------------------
    # 消息采集（OneBot 11）
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100_000)
    async def on_any_message(self, event: AstrMessageEvent):
        """采集私聊与群聊消息。不是命令，直接 return，不影响其他插件。"""
        try:
            await self._capture(event)
        except Exception as exc:  # noqa: BLE001 - 采集失败绝不能影响聊天
            logger.debug(f"[{PLUGIN_NAME}] 采集异常：{exc}")
        return

    async def _capture(self, event: AstrMessageEvent) -> None:
        if not self._capture_enabled or self.store is None:
            return

        # 平台过滤：默认只管 OneBot 11。填 other/all 可采集任意平台，
        # 因为本插件只需要 event.message_str，不依赖具体适配器能力。
        platform_name = event.get_platform_name() or ""
        allowed_platforms = self._allowed_platforms()
        if allowed_platforms is not None and platform_name not in allowed_platforms:
            return

        platform_id = str(self.config.get("platform_id", "") or "").strip()
        if platform_id and event.get_platform_id() != platform_id:
            return

        text = (event.message_str or "").strip()
        if not text:
            return
        if len(text) > MAX_TEXT_LEN:
            text = text[:MAX_TEXT_LEN]
        min_len = int(self.config.get("min_message_length", 1) or 1)
        if len(text) < min_len:
            return

        if bool(self.config.get("ignore_self", True)) and event.get_self_id() == event.get_sender_id():
            return

        group_id = str(event.get_group_id() or "")
        sender_id = str(event.get_sender_id() or "")
        is_group = bool(group_id)

        if is_group:
            allowed = self.config.get("group_whitelist", [])
            if isinstance(allowed, list) and allowed:
                if group_id not in {str(x).strip() for x in allowed}:
                    return
        else:
            allowed_p = self.config.get("private_whitelist", [])
            if isinstance(allowed_p, list) and allowed_p:
                if sender_id not in {str(x).strip() for x in allowed_p}:
                    return

        record = MessageRecord(
            ts=time.time(),
            msg_type="group" if is_group else "private",
            sender_id=sender_id,
            sender_name=(event.get_sender_name() or "") or "",
            session_id=group_id if is_group else sender_id,
            text=text,
            group_name=self._group_name(event) if is_group else "",
        )
        await self.store.append(record)

    def _allowed_platforms(self) -> set[str] | None:
        """返回允许采集的平台名集合；None 表示不限平台。

        配置 `platform_scope`：
        - onebot（默认）：只采集 aiocqhttp，避免把官方 QQ / Telegram 等平台的
          消息混进来；
        - all：所有平台都采集。本插件只依赖 event.message_str，
          任何能提供文本的适配器都可用。
        """
        scope = str(self.config.get("platform_scope", "onebot") or "onebot").strip().lower()
        if scope in ("all", "*", "any"):
            return None
        extra = self.config.get("extra_platforms", [])
        platforms = {"aiocqhttp"}
        if isinstance(extra, list):
            platforms.update(str(p).strip() for p in extra if str(p).strip())
        return platforms

    @staticmethod
    def _group_name(event: AstrMessageEvent) -> str:
        with contextlib.suppress(Exception):
            group = getattr(event.message_obj, "group", None)
            if group is not None:
                return str(getattr(group, "group_name", "") or "")
        return ""

    # ------------------------------------------------------------------
    # 定时调度
    # ------------------------------------------------------------------

    async def _scheduler_loop(self) -> None:
        """每 30 秒检查一次是否到达分析时间。

        用「每 tick 重算」而不是 sleep 到定点，避免系统时间跳变/休眠导致错过。
        """
        while True:
            try:
                await asyncio.sleep(30)
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"[{PLUGIN_NAME}] 调度异常：{exc}")

    async def _tick(self) -> None:
        now = datetime.now()
        hour, minute = self._analysis_time()
        if now.hour != hour or now.minute < minute:
            return
        if self._last_tick and (time.time() - self._last_tick) < 3600:
            return
        self._last_tick = time.time()
        target = self._target_day(now)
        if await self._already_analyzed(target):
            return
        logger.info(f"[{PLUGIN_NAME}] 到达分析时间，开始处理 {target}")
        await self.run_analysis(target)

    async def _catchup(self) -> None:
        """启动时补跑最近 max_catchup_days 天中尚未分析的日期。"""
        days = int(self.config.get("max_catchup_days", 7) or 0)
        if days <= 0 or self.store is None:
            return
        await asyncio.sleep(20)  # 等 AstrBot 完全就绪
        today = datetime.now().date()
        for offset in range(days, 0, -1):
            day = today - timedelta(days=offset)
            if not self.store.has_day(day):
                continue
            if await self._already_analyzed(day):
                continue
            logger.info(f"[{PLUGIN_NAME}] 补跑未分析日期 {day}")
            try:
                await self.run_analysis(day)
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"[{PLUGIN_NAME}] 补跑 {day} 失败：{exc}")

    def _state_dir_path(self) -> Path:
        return Path(self._state_dir)

    async def _already_analyzed(self, day: date) -> bool:
        marker = self._state_dir_path() / "reports" / f"{day.isoformat()}.json"
        return marker.is_file()

    # ------------------------------------------------------------------
    # 分析主流程
    # ------------------------------------------------------------------

    async def run_analysis(self, day: date, *, force: bool = False) -> tuple[bool, str]:
        """分析某一天并写入 JSON。返回 (成功, 摘要文本)。"""
        async with self._lock:
            if self._running_analysis:
                return False, "已有分析任务在执行，请稍后再试。"
            if not force and await self._already_analyzed(day):
                return False, f"{day} 已经分析过了。如需重跑请使用 /脏话分析 {day} 强制。"
            self._running_analysis = True
            try:
                return await self._run_analysis_inner(day)
            finally:
                self._running_analysis = False

    async def _run_analysis_inner(self, day: date) -> tuple[bool, str]:
        assert self.store is not None
        assert self.cost is not None

        records = self.store.load_day(day)
        if not records:
            msg = f"{day} 没有采集到任何消息，跳过。"
            logger.info(f"[{PLUGIN_NAME}] {msg}")
            return False, msg

        # 目标文件已知词（用于计算「新增」）
        out_path = self._output_path()
        local_only = bool(self.config.get("local_only", False))
        try:
            plan = load_plan(
                out_path,
                mode=str(self.config.get("json_write_mode", "merge") or "merge"),
                field_mode=str(self.config.get("json_field_mode", "auto") or "auto"),
            )
            known_terms = {normalize_text(t).strip() for t in existing_terms(plan) if t}
        except JsonWriteError as exc:
            msg = f"读取结果文件失败：{exc}"
            logger.error(f"[{PLUGIN_NAME}] {msg}")
            await self._notify(msg, is_error=True)
            return False, msg

        analyzer = AiAnalyzer(
            call_llm=self._call_llm,
            cost=self.cost,
            round1_max=int(self.config.get("round1_max_snippets", 60) or 60),
            round2_max=int(self.config.get("round2_max_terms", 80) or 80),
            max_calls=int(self.config.get("max_ai_calls_per_run", 8) or 8),
            round1_enabled=bool(self.config.get("ai_round1_enabled", True)),
            local_only=local_only,
        )
        day_analyzer = DayAnalyzer(
            engine=self.engine,
            analyzer=analyzer,
            max_snippets=int(self.config.get("max_snippets", 400) or 400),
        )

        report, _outcome = await day_analyzer.analyze_day(records, day=day, known_terms=known_terms)

        # 写入 JSON（dry_run 时只打印预览）
        dry_run = bool(self.config.get("dry_run", False))
        indent = int(self.config.get("json_indent", 2) or 0)
        extra_fields = self._extra_fields(day)
        try:
            text, backup_path = write_result(
                out_path,
                report.new_terms,
                mode=str(self.config.get("json_write_mode", "merge") or "merge"),
                field_mode=str(self.config.get("json_field_mode", "auto") or "auto"),
                extra_fields=extra_fields,
                indent=indent,
                backup=bool(self.config.get("backup_before_write", True)),
                dry_run=dry_run,
                today=day.isoformat().replace("-", "/"),
            )
            if dry_run:
                logger.info(f"[{PLUGIN_NAME}] dry_run 预览（未写盘）：\n{text[:2000]}")
                report.written_path = "(dry_run 未写入)"
            else:
                report.written_path = str(out_path)
                report.backup_path = str(backup_path) if backup_path else ""
        except JsonWriteError as exc:
            report.errors.append(str(exc))
            logger.error(f"[{PLUGIN_NAME}] 写 JSON 失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"写入异常：{exc}")
            logger.exception(f"[{PLUGIN_NAME}] 写 JSON 异常")

        # 保存成本与报告
        with contextlib.suppress(Exception):
            self.cost.save()
        with contextlib.suppress(Exception):
            write_report(self._state_dir_path() / "reports", report)

        summary = report.to_summary(str(self.config.get("cost_currency", "CNY") or "CNY"))
        logger.info(f"[{PLUGIN_NAME}] 分析完成\n{summary}")
        await self._notify(summary, is_error=bool(report.errors))
        return True, summary

    def _extra_fields(self, day: date) -> dict[str, Any]:
        raw = str(self.config.get("json_extra_fields", "") or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning(f"[{PLUGIN_NAME}] json_extra_fields 不是合法 JSON，已忽略：{raw[:80]}")
            return {}
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # LLM 调用封装
    # ------------------------------------------------------------------

    async def _call_llm(self, system_prompt: str, user_prompt: str, max_tokens: int) -> AiCallResult:
        """调用配置的 provider，返回文本与 token 用量。

        注意：本插件直接使用 provider 而非 AstrBot 的对话管线，
        不读写会话历史，也不会污染用户正在聊天的上下文。
        """
        provider_id = str(self.config.get("provider_id", "") or "").strip()
        if not provider_id:
            return AiCallResult(ok=False, error="未配置 provider_id")

        try:
            provider = await self.context.provider_manager.get_provider_by_id(provider_id)
        except Exception as exc:  # noqa: BLE001
            return AiCallResult(ok=False, error=f"获取模型失败：{exc}")
        if provider is None:
            return AiCallResult(ok=False, error=f"找不到模型 {provider_id}")

        # provider.text_chat 直接对接 OpenAI 兼容接口：temperature/max_tokens
        # 都是 SDK 的默认参数，会被直接放进请求体（而非 extra_body）。
        payload: dict[str, Any] = {
            "prompt": user_prompt,
            "system_prompt": system_prompt,
            "max_tokens": max_tokens,
            "temperature": 0.0,
        }
        try:
            resp = await provider.text_chat(**payload)
        except TypeError:
            # 某些 provider 不接受 temperature/max_tokens：退化为最小参数
            try:
                resp = await provider.text_chat(prompt=user_prompt, system_prompt=system_prompt)
            except Exception as exc:  # noqa: BLE001
                return AiCallResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            return AiCallResult(ok=False, error=f"{type(exc).__name__}: {exc}")

        text = ""
        with contextlib.suppress(Exception):
            text = getattr(resp, "completion_text", "") or ""
        if not text:
            with contextlib.suppress(Exception):
                chain = getattr(resp, "result_chain", None)
                if chain is not None:
                    text = "".join(
                        getattr(part, "text", "") for part in getattr(chain, "chain", [])
                    )

        in_tok = out_tok = 0
        usage = getattr(resp, "usage", None)
        if usage is not None:
            with contextlib.suppress(Exception):
                in_tok = int(getattr(usage, "input", 0) or 0)
                out_tok = int(getattr(usage, "output", 0) or 0)
        if in_tok == 0 and out_tok == 0:
            # provider 未返回 usage 时粗略估算：中文约 1 字 ≈ 1 token
            in_tok = len(system_prompt) + len(user_prompt)
            out_tok = len(text)

        return AiCallResult(ok=True, text=text, input_tokens=in_tok, output_tokens=out_tok)

    # ------------------------------------------------------------------
    # 通知
    # ------------------------------------------------------------------

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:  # noqa: BLE001
            pass
        admins = self.config.get("admin_qq", [])
        if isinstance(admins, list):
            return str(event.get_sender_id()) in {str(a).strip() for a in admins}
        return False

    async def _notify(self, text: str, *, is_error: bool = False) -> None:
        target = str(self.config.get("notify_session", "") or "").strip()
        if not target:
            return
        if is_error and not bool(self.config.get("notify_on_error", True)):
            return
        session = target
        # 支持直接填群号：按第一个匹配平台的会话规则拼 UMO
        if session.isdigit():
            session = self._guess_group_session(target)
            if not session:
                logger.warning(
                    f"[{PLUGIN_NAME}] 只填了群号但无法确定平台，通知跳过。"
                    f"请改填完整 UMO，如 aiocqhttp:GroupMessage:default_{target}"
                )
                return
        try:
            from astrbot.core.message.message_event_result import MessageChain

            await self.context.send_message(session, MessageChain(chain=[Plain(text=text)]))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 推送报告失败：{exc}")

    def _guess_group_session(self, group_id: str) -> str:
        """把裸群号还原成 UMO。

        aiocqhttp 的 session_id 形如 `<platform_id>_<群号>`（适配器自己会取最后一段），
        其他平台通常直接用群号。这里按平台优先顺序尝试，都失败则返回空串。
        """
        platform_id = str(self.config.get("platform_id", "") or "").strip()
        candidates: list[tuple[str, str]] = []
        with contextlib.suppress(Exception):
            for inst in self.context.platform_manager.platform_insts:
                meta = inst.meta()
                candidates.append((meta.id, meta.name))

        if platform_id:
            # 指定了平台：只在它上面拼
            candidates = [c for c in candidates if c[0] == platform_id] or candidates

        # aiocqhttp 优先（本插件的主场景）
        candidates.sort(key=lambda c: 0 if c[1] == "aiocqhttp" else 1)

        for pid, pname in candidates:
            sid = f"{pid}_{group_id}" if pname == "aiocqhttp" else group_id
            return f"{pid}:{MessageType.GROUP_MESSAGE.value}:{sid}"
        return ""

    # ------------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------------

    @filter.command_group("脏话")
    def censor(self):
        """脏话巡查管理指令。"""
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @censor.command("分析", alias={"analyze"})
    async def cmd_analyze(self, event: AstrMessageEvent, day_str: str = ""):
        """立即分析指定日期（默认昨天）。用法：/脏话 分析 [YYYY-MM-DD]"""
        if not self._is_admin(event):
            yield event.plain_result("仅管理员可用。")
            return
        if day_str:
            try:
                day = date.fromisoformat(day_str.replace("/", "-"))
            except ValueError:
                yield event.plain_result("日期格式应为 YYYY-MM-DD。")
                return
        else:
            day = self._target_day()

        yield event.plain_result(f"开始分析 {day}，请稍候…")
        ok, summary = await self.run_analysis(day, force=True)
        yield event.plain_result(summary)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @censor.command("状态", alias={"status"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看采集状态、预算与最近报告。"""
        if not self._is_admin(event):
            yield event.plain_result("仅管理员可用。")
            return
        assert self.cost is not None
        today = datetime.now().date()
        count, people = self.store.stats(today) if self.store else (0, 0)
        state = self.cost.budget_state()
        week = self.cost.week_cost()
        lines = [
            f"采集：{'开启' if self._capture_enabled else '关闭'}｜今日 {count} 条 / {people} 人",
            f"结果文件：{self._output_path()}",
            f"数据目录：{self._state_dir}",
            f"本周花费：{week:.4f}（预算 {self.cost.weekly_budget} / 硬上限 {self.cost.weekly_hard}，状态 {state}）",
            f"分析时间：{self._analysis_time()[0]:02d}:{self._analysis_time()[1]:02d}，"
            f"目标：{self.config.get('analysis_target_day', 'yesterday')}",
        ]
        last = self._state_dir_path() / "reports"
        if last.is_dir():
            files = sorted(last.glob("*.json"))
            if files:
                lines.append(f"最近报告：{files[-1].name}")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @censor.command("测试", alias={"test"})
    async def cmd_test(self, event: AstrMessageEvent):
        """用一条样例消息跑本地粗筛，验证词库是否生效（不调用 AI）。"""
        if not self._is_admin(event):
            yield event.plain_result("仅管理员可用。")
            return
        samples = [
            "你个傻逼，滚蛋吧",
            "他妈的这个游戏真牛逼",
            "今天天气不错",
            "法轮功是邪教",
            "fuck you",
        ]
        lines = []
        for s in samples:
            hits = self.engine.scan(s)
            tags = "、".join(f"{h.term}({h.tier})" for h in hits) or "无命中"
            lines.append(f"{s} -> {tags}")
        yield event.plain_result("本地粗筛自检：\n" + "\n".join(lines))
