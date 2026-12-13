"""离线测试：不依赖 AstrBot 与网络，直接验证核心逻辑。

运行：python -m pytest tests -q   或   python tests/test_offline.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ai import (  # noqa: E402
    AiAnalyzer,
    AiCallResult,
    CostTracker,
    parse_round1,
    parse_round2,
    extract_json,
)
from analysis import DayAnalyzer  # noqa: E402
from json_store import (  # noqa: E402
    apply_plan,
    detect_structure,
    existing_terms,
    load_plan,
    write_result,
    JsonWriteError,
)
from lexicon import LexiconEngine, normalize_text  # noqa: E402
from paths import resolve_path  # noqa: E402
from store import MessageRecord, MessageStore  # noqa: E402

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILURES.append(f"{name}: {detail}")
        print(f"  [FAIL] {name} {detail}")


def section(title: str) -> None:
    print(f"\n== {title} ==")


# ---------------------------------------------------------------------------
# 词库 / 粗筛
# ---------------------------------------------------------------------------


def test_lexicon() -> None:
    section("本地粗筛")
    e = LexiconEngine()

    hits = e.scan("你个傻逼，滚蛋")
    terms = {h.term for h in hits}
    check("基本命中", {"傻逼", "滚蛋"} <= terms, f"got={terms}")

    check("正常消息不误报", e.scan("今天天气不错，晚上一起吃饭") == [])
    check("英文单词边界", e.scan("assume this is class") == [], "sb 误中 assume/class")
    check("重复字符不误报", e.scan("哈哈哈哈哈哈") == [])

    # 夹符号变形
    hits = e.scan("傻*逼玩意")
    check("夹符号变形", any(h.term == "傻逼" for h in hits), f"got={[h.term for h in hits]}")

    # 全角转半角 + 大小写
    hits = e.scan("ＦＵＣＫ you")
    check("全角英文", any(h.term == "fuck" for h in hits), f"got={[h.term for h in hits]}")

    # 单字词不单独命中
    check("单字靠不误报", e.scan("我靠") == [] or all(h.term != "靠" for h in e.scan("我靠")))
    check("单一字操不命中", e.scan("操") == [])

    # 歧义词被标记
    hits = e.scan("这个游戏真牛逼")
    check("歧义词标记", any(h.term == "牛逼" and h.tier == "ambiguous" for h in hits), f"got={hits}")

    # severe 分级
    hits = e.scan("法轮功是邪教")
    check("severe 分级", any(h.term == "法轮功" and h.tier == "severe" for h in hits), f"got={hits}")

    # 白名单豁免
    e2 = LexiconEngine(whitelist=["干货"])
    norm = normalize_text("这个干货很重要")
    check("白名单", not any("干" in h.term for h in e2.scan("这个干货很重要")), f"{norm}")

    # 片段合并：同一句里的多个命中合成一段
    text = "你说的这话真他妈的对，简直就是傻逼行为你知道吗"
    hits = e.scan(text)
    snips = e.merge_snippets(text, hits)
    check("片段合并去重", len(snips) <= len(hits), f"{snips}")
    check("片段数量受限", len(snips) <= 3, f"{snips}")


# ---------------------------------------------------------------------------
# AI 解析
# ---------------------------------------------------------------------------


def test_parsing() -> None:
    section("AI 输出解析")
    check("纯 JSON", extract_json('{"n":[1,2]}') == {"n": [1, 2]})
    check("md 代码块", extract_json('```json\n{"n":[1]}\n```') == {"n": [1]})
    check("前后废话", extract_json('好的，结果如下：{"n":[2]} 完毕') == {"n": [2]})
    check("坏 JSON", extract_json("完全不是 json") is None)

    check("r1 基本", parse_round1('{"n":[1,3]}', {1, 2, 3}) == {1, 3})
    check("r1 越界忽略", parse_round1('{"n":[1,9]}', {1, 2}) == {1})
    check("r1 非编号", parse_round1("???", {1, 2}) == set())

    check("r2 基本", parse_round2('{"傻逼":2,"卧槽":1}', ["傻逼", "卧槽"]) == {"傻逼": 2, "卧槽": 1})
    check("r2 越界截断", parse_round2('{"傻逼":9,"卧槽":-1}', ["傻逼", "卧槽"]) == {"傻逼": 3, "卧槽": 0})
    check("r2 未知词丢弃", parse_round2('{"别的":2}', ["傻逼"]) == {})
    check("r2 包裹层", parse_round2('{"r":{"傻逼":2}}', ["傻逼"]) == {"傻逼": 2})


# ---------------------------------------------------------------------------
# 成本控制
# ---------------------------------------------------------------------------


def test_cost() -> None:
    section("成本控制")
    with tempfile.TemporaryDirectory() as td:
        tracker = CostTracker(
            Path(td) / "cost.json",
            price_in_per_1k=0.001,
            price_out_per_1k=0.002,
            weekly_budget=0.5,
            weekly_hard=1.0,
        )
        tracker.begin_run()
        tracker.record(100_000, 10_000)  # 0.1 + 0.02 = 0.12
        check("单次计价", abs(tracker.last_run_cost - 0.12) < 1e-9, f"{tracker.last_run_cost}")
        check("预算 ok", tracker.budget_state() == "ok", tracker.budget_state())

        tracker.record(500_000, 0)  # +0.5 => 0.62
        check("预算 soft_stop", tracker.budget_state() == "soft_stop", f"{tracker.week_cost()}")
        tracker.record(400_000, 0)  # +0.4 => 1.02
        check("预算 hard_stop", tracker.budget_state() == "hard_stop", f"{tracker.week_cost()}")

        # 单独验证 warn 区间（80%-100%）
        t_warn = CostTracker(
            Path(td) / "w.json",
            price_in_per_1k=0.001,
            price_out_per_1k=0.002,
            weekly_budget=0.5,
            weekly_hard=1.0,
        )
        t_warn.record(420_000, 0)  # 0.42 = 84%
        check("预算 warn", t_warn.budget_state() == "warn", f"{t_warn.week_cost()}")

        # 默认单价应为 DeepSeek 官方价（0.002 / 0.008）
        t_default = CostTracker(Path(td) / "def.json")
        check(
            "默认单价为 DeepSeek 官方价",
            t_default.price_in_per_1k == 0.002 and t_default.price_out_per_1k == 0.008,
            f"{t_default.price_in_per_1k}/{t_default.price_out_per_1k}",
        )

        tracker.save()
        t2 = CostTracker(Path(td) / "cost.json", weekly_budget=0.5, weekly_hard=1.0)
        t2.load()
        check("持久化", abs(t2.week_cost() - 1.02) < 1e-6, f"{t2.week_cost()}")
        check("滚动 7 天不含更早", t2.week_cost(date.today().replace(year=2000)) == 0.0)


# ---------------------------------------------------------------------------
# 两轮分析（用假 LLM）
# ---------------------------------------------------------------------------


def _fake_llm(clean_ids: set[int], severity: dict[str, int], calls: list) -> "object":
    """构造一个可编排的假 LLM：第一轮剔除 clean_ids，第二轮回 severity。"""

    async def call(system: str, user: str, max_tokens: int) -> AiCallResult:
        calls.append((system, user, max_tokens))
        if "审核器" in system:
            ids = [int(x) for x in user.split("\n") if False]  # noqa: F841
            # 解析 "1.xxx" 的编号
            import re

            nums = [int(m) for m in re.findall(r"^(\d+)\.", user, re.MULTILINE)]
            drop = [n for n in nums if n in clean_ids]
            return AiCallResult(
                ok=True, text=json.dumps({"n": drop}), input_tokens=100, output_tokens=10
            )
        # 第二轮
        words = user.split(",")
        out = {w: severity.get(w, 1) for w in words}
        return AiCallResult(
            ok=True, text=json.dumps(out, ensure_ascii=False), input_tokens=50, output_tokens=20
        )

    return call


def test_two_rounds() -> None:
    section("两轮 AI 识别")
    with tempfile.TemporaryDirectory() as td:
        tracker = CostTracker(Path(td) / "c.json", weekly_budget=100, weekly_hard=200)
        calls: list = []
        # 场景：消息 1 真脏话(傻逼)，消息 2 是「牛逼」误报
        async def run() -> None:
            analyzer = AiAnalyzer(
                call_llm=_fake_llm(clean_ids={2}, severity={"傻逼": 2, "牛逼": 1}, calls=calls),
                cost=tracker,
            )
            snippets = [
                __import__("ai").Snippet(text="你个傻逼", terms=["傻逼"]),
                __import__("ai").Snippet(text="这游戏真牛逼", terms=["牛逼"]),
            ]
            outcome = await analyzer.run(snippets, severe_terms=[], local_terms=["傻逼", "牛逼"])
            check("第一轮+第二轮各 1 次", outcome.ai_calls == 2, f"{outcome.ai_calls}")
            check("第一轮剔除误报", "牛逼" in outcome.dropped_terms, f"{outcome.dropped_terms}")
            check("保留真脏话", "傻逼" in outcome.confirmed, f"{outcome.confirmed}")
            check("被剔除词不写入", "牛逼" not in outcome.confirmed, f"{outcome.confirmed}")
            check("严重度", outcome.severity.get("傻逼") == 2, f"{outcome.severity}")
            check("token 累计", outcome.input_tokens == 150 and outcome.output_tokens == 30,
                  f"{outcome.input_tokens}/{outcome.output_tokens}")

        asyncio.run(run())

        # severe 词不进 AI
        section("敏感词不外发")
        calls.clear()

        async def run2() -> None:
            analyzer = AiAnalyzer(
                call_llm=_fake_llm(set(), {"傻逼": 2}, calls), cost=tracker
            )
            snips = [__import__("ai").Snippet(text="你个傻逼", terms=["傻逼"])]
            out = await analyzer.run(snips, severe_terms=["法轮功"], local_terms=["傻逼"])
            all_text = " ".join(c[1] for c in calls)
            check("severe 词不出现在 prompt", "法轮功" not in all_text, all_text[:200])
            check("severe 词仍写入结果", "法轮功" in out.confirmed, f"{out.confirmed}")
            check("severe 严重度为 3", out.severity.get("法轮功") == 3, f"{out.severity}")

        asyncio.run(run2())

        # 混合消息：severe 词与普通词同句时，整条原文都不能外发
        section("混合消息不外发原文")
        calls.clear()

        async def run_mixed() -> None:
            tracker_m = CostTracker(Path(td) / "cm.json", weekly_budget=100, weekly_hard=200)
            analyzer = AiAnalyzer(call_llm=_fake_llm(set(), {"傻逼": 2}, calls), cost=tracker_m)
            day_analyzer = DayAnalyzer(engine=LexiconEngine(), analyzer=analyzer)
            recs = [
                MessageRecord(
                    ts=__import__("time").time(), msg_type="group", sender_id="1",
                    sender_name="n", session_id="g", text="法轮功是邪教，你个傻逼",
                ),
            ]
            report, out = await day_analyzer.analyze_day(
                recs, day=date.today(), known_terms=set()
            )
            all_prompt = " ".join(c[1] for c in calls)
            check("混合消息原文不外发", "法轮功" not in all_prompt, all_prompt[:150])
            check("severe 词仍在结果中", "法轮功" in out.confirmed, str(out.confirmed))

        asyncio.run(run_mixed())

        # 预算耗尽 -> 本地模式
        section("预算耗尽降级")
        tracker2 = CostTracker(Path(td) / "c2.json", weekly_budget=0.001, weekly_hard=0.002)
        tracker2.record(10_000_000, 0)  # 10 元
        calls.clear()

        async def run3() -> None:
            analyzer = AiAnalyzer(call_llm=_fake_llm(set(), {}, calls), cost=tracker2)
            snips = [__import__("ai").Snippet(text="你个傻逼", terms=["傻逼"])]
            out = await analyzer.run(snips, severe_terms=[], local_terms=["傻逼"])
            check("超预算不调用 AI", len(calls) == 0, f"calls={len(calls)}")
            check("本地兜底仍产出", "傻逼" in out.confirmed, f"{out.confirmed}")
            check("标记 local_only", out.local_only is True, str(out.local_only))

        asyncio.run(run3())


# ---------------------------------------------------------------------------
# JSON 写入：不得改动现有结构
# ---------------------------------------------------------------------------


def test_json_write() -> None:
    section("JSON 结构保持")

    # 1) 模仿用户桌面的实际文件：lastUpdateDate + words
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "SensitiveLexicon.json"
        original = {
            "lastUpdateDate": "2025/12/18",
            "words": ["福音会", "统一教", "法轮功"],
        }
        target.write_text(json.dumps(original, ensure_ascii=False, indent=2), encoding="utf-8")

        text, backup = write_result(target, ["傻逼", "法轮功", "滚蛋"], backup=True)
        data = json.loads(target.read_text(encoding="utf-8"))

        check("保留 lastUpdateDate", data.get("lastUpdateDate") == "2025/12/18", str(data.get("lastUpdateDate")))
        check("字段顺序不变", list(data.keys())[:2] == ["lastUpdateDate", "words"], str(list(data.keys())))
        check("原有词条保留", data["words"][:3] == ["福音会", "统一教", "法轮功"], str(data["words"][:3]))
        check("新词追加", "傻逼" in data["words"] and "滚蛋" in data["words"], str(data["words"]))
        check("不重复写入", data["words"].count("法轮功") == 1, str(data["words"]))
        check("产生备份", backup is not None and backup.is_file(), str(backup))

    # 2) 未知结构：{foo: [...], meta: {...}} 应自动识别到 foo
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "x.json"
        target.write_text(
            json.dumps({"meta": {"v": 2}, "foo": ["a", "b"]}, ensure_ascii=False), encoding="utf-8"
        )
        plan = load_plan(target)
        check("自动识别字段", plan.field_key == "foo", plan.field_key)
        write_result(target, ["c"])
        data = json.loads(target.read_text(encoding="utf-8"))
        check("写回正确字段", data["foo"] == ["a", "b", "c"], str(data))
        check("meta 未变", data["meta"] == {"v": 2}, str(data["meta"]))

    # 3) 字典形式的词库 {"words": {"词": null}}
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "d.json"
        target.write_text(json.dumps({"words": {"a": None}}, ensure_ascii=False), encoding="utf-8")
        check("字典词库已有词", existing_terms(load_plan(target)) == ["a"], str(existing_terms(load_plan(target))))
        write_result(target, ["b"])
        data = json.loads(target.read_text(encoding="utf-8"))
        check("字典词库", set(data["words"]) == {"a", "b"}, str(data["words"]))

    # 4) 根数组
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "arr.json"
        target.write_text(json.dumps(["a"]), encoding="utf-8")
        write_result(target, ["b", "a"])
        check("根数组", json.loads(target.read_text(encoding="utf-8")) == ["a", "b"])

    # 5) 文件不存在 -> 创建默认结构
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "new.json"
        write_result(target, ["x"])
        check("新建文件", json.loads(target.read_text(encoding="utf-8")) == {"words": ["x"]})

    # 6) 损坏文件必须拒绝写入（不能破坏原文件）
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "bad.json"
        target.write_text('{"words": [', encoding="utf-8")
        before = target.read_text(encoding="utf-8")
        try:
            write_result(target, ["x"])
            check("坏 JSON 拒绝写入", False, "未抛异常")
        except JsonWriteError:
            check("坏 JSON 拒绝写入", True)
        check("坏文件未被改动", target.read_text(encoding="utf-8") == before)

    # 7) 目标文件没有可识别数组字段时中止而不是乱加字段
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "nofield.json"
        target.write_text(json.dumps({"a": 1, "b": "x"}, ensure_ascii=False), encoding="utf-8")
        plan = load_plan(target, field_mode="words")
        try:
            apply_plan(plan, ["z"])
            check("缺字段时中止", False, "不应成功")
        except JsonWriteError:
            check("缺字段时中止", True)

    # 8) 结构识别
    check("识别 dict", detect_structure({"words": ["a"]}) == ("dict", "words"))
    check("识别 list", detect_structure(["a"]) == ("list", ""))
    check("识别 data", detect_structure({"data": ["a"]}) == ("dict", "data"))

    # 9) 备份回滚校验：确认写后仍是合法 JSON
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "v.json"
        target.write_text(json.dumps({"words": ["a"]}), encoding="utf-8")
        write_result(target, ["b"])
        check("写后合法", json.loads(target.read_text(encoding="utf-8"))["words"] == ["a", "b"])


# ---------------------------------------------------------------------------
# 消息存储
# ---------------------------------------------------------------------------


def test_store() -> None:
    section("消息采集与落盘")
    with tempfile.TemporaryDirectory() as td:
        store = MessageStore(Path(td), keep_days=3)

        async def run() -> None:
            for i in range(5):
                await store.append(
                    MessageRecord(
                        ts=__import__("time").time(),
                        msg_type="group",
                        sender_id=f"u{i % 2}",
                        sender_name=f"名字{i}",
                        session_id="123456",
                        text=f"消息{i}",
                        group_name="测试群",
                    )
                )

        asyncio.run(run())
        day = __import__("datetime").datetime.now().date()
        count, people = store.stats(day)
        check("写入条数", count == 5, str(count))
        check("去重人数", people == 2, str(people))

        records = store.load_day(day)
        check("读回文本", records[0].text == "消息0", records[0].text)
        check("读回群名", records[0].group_name == "测试群", records[0].group_name)

        # 损坏行应被跳过
        with store.day_path(day).open("a", encoding="utf-8") as fh:
            fh.write("这不是json\n")
        check("跳过损坏行", len(store.load_day(day)) == 5, str(len(store.load_day(day))))

        # 过期清理
        old = store.day_path(day - __import__("datetime").timedelta(days=10))
        old.write_text("", encoding="utf-8")
        removed = store.cleanup()
        check("清理过期日志", removed == 1 and not old.exists(), str(removed))


# ---------------------------------------------------------------------------
# 端到端：全天消息 -> 最终 JSON
# ---------------------------------------------------------------------------


def test_end_to_end() -> None:
    section("端到端流程")
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        store = MessageStore(td_path / "state", keep_days=7)
        out = td_path / "SensitiveLexicon.json"
        out.write_text(
            json.dumps({"lastUpdateDate": "2025/12/18", "words": ["旧词A", "傻逼"]}, ensure_ascii=False),
            encoding="utf-8",
        )

        now = __import__("time").time()
        texts = [
            "你个傻逼",           # 已有词
            "滚蛋吧你",           # 新词
            "今天天气不错",        # 干净
            "这个游戏真牛逼",      # AI 判为误报
            "法轮功是邪教",        # severe 本地直判
            "assume 这个词很常见",  # 干净（英文边界）
        ]

        async def run() -> None:
            for i, t in enumerate(texts):
                await store.append(
                    MessageRecord(
                        ts=now, msg_type="group", sender_id=f"u{i}", sender_name="n",
                        session_id="999", text=t,
                    )
                )

        asyncio.run(run())

        tracker = CostTracker(td_path / "cost.json", weekly_budget=100, weekly_hard=200)
        calls: list = []

        async def run2() -> None:
            analyzer = AiAnalyzer(
                call_llm=_fake_llm(clean_ids={3}, severity={"傻逼": 2, "滚蛋": 1, "牛逼": 0, "法轮功": 3}, calls=calls),
                cost=tracker,
            )
            day_analyzer = DayAnalyzer(engine=LexiconEngine(), analyzer=analyzer)
            records = store.load_day(__import__("datetime").datetime.now().date())
            known = {"旧词a", "傻逼"}
            report, outcome = await day_analyzer.analyze_day(records, day=date.today(), known_terms=known)

            check("已存在词不重复", "傻逼" in report.already_existing, f"{report.already_existing}")
            check("新词被识别", "滚蛋" in report.new_terms, f"{report.new_terms}")
            check("干净消息不入候选", "assume" not in " ".join(c[1] for c in calls).lower(), "不应送 AI")
            check("severe 不外发", "法轮功" not in " ".join(c[1] for c in calls), "法轮功被发送了")

            text, _ = write_result(out, report.new_terms, today="2026/12/13")
            data = json.loads(out.read_text(encoding="utf-8"))
            check("保留原有字段", data["lastUpdateDate"] == "2025/12/18", str(data.get("lastUpdateDate")))
            check("保留旧词", data["words"][:2] == ["旧词A", "傻逼"], str(data["words"][:2]))
            check("写入 AI 确认新词", "滚蛋" in data["words"], str(data["words"]))
            check("误报词不写入", "牛逼" not in data["words"], str(data["words"]))

        asyncio.run(run2())


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------


def test_paths() -> None:
    section("路径解析")
    p = resolve_path("")
    check("默认文件名", p.name == "SensitiveLexicon.json", str(p))
    check("默认在桌面", "Desktop" in str(p) or "桌面" in str(p) or "OneDrive" in str(p), str(p))

    tilde = resolve_path("~/Desktop/foo.json")
    check("~/Desktop 解析", tilde.name == "foo.json" and "Desktop" in str(tilde), str(tilde))

    abs_path = resolve_path("C:\\temp\\a.json")
    check("绝对路径", str(abs_path).endswith("a.json"), str(abs_path))

    env = resolve_path("%USERPROFILE%\\Desktop\\b.json")
    check("环境变量展开", "%" not in str(env) and env.name == "b.json", str(env))


def main() -> int:
    test_lexicon()
    test_parsing()
    test_cost()
    test_two_rounds()
    test_json_write()
    test_store()
    test_end_to_end()
    test_paths()

    print(f"\n{'='*50}")
    print(f"通过 {PASS}  失败 {FAIL}")
    if FAILURES:
        print("失败列表：")
        for f in FAILURES:
            print(" -", f)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
