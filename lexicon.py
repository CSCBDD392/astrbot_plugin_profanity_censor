"""本地脏话词库与粗筛引擎。

设计目标：
1. 零依赖、零 token：先用本地规则把「疑似脏话片段」圈出来，只有疑似片段才会送去 AI。
2. 抗简单变形：支持全角/半角、拼音、谐音、重复字符、夹符号（如 "傻*逼"、"煞 笔"、"S B"）。
3. 误报可控：中文单字/高频词（如「卧槽」的「槽」、「的」）一律不单独命中；
   有歧义的词（如「牛逼」「妈的」「他妈的」）交给 AI 二次复核，而不是直接写进 JSON。

词库分为三类：
- DEFAULT_SEVERE：严重 / 高——政治敏感、涉黄、人肉等，本地直接判 severe（不进 AI）。
- DEFAULT_SEED：中等——用于生成 AI 复核的候选片段（进 AI 第二轮）。
- DEFAULT_AMBIGUOUS：语义有歧义（褒义、口头禅、语气词），必须 AI 复核后才写入 JSON。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# 默认词库
# ---------------------------------------------------------------------------

# 严重等级：不需要 AI 复核，本地直接判 severe，避免敏感片段被发送到第三方模型。
DEFAULT_SEVERE: list[str] = [
    # 政治 / 涉政（仅收录常见变体，宁可漏判也不误伤普通词）
    "法轮功",
    "法轮大法",
    "修炼法轮",
    "六四事件",
    "天安门事件",
    "港独",
    "台独",
    "疆独",
    "藏独",
    "顛覆国家",
    "颠覆国家",
    "反政府",
    "独裁者",
    "支那",
    "贱畜",
    # 涉黄
    "操你妈",
    "肏你妈",
    "干你娘",
    "日你妈",
    "操你全家",
    "草泥马",
    "淫秽",
    "嫖娼",
    "卖淫",
    "强奸",
    "轮奸",
    "性侵",
    "恋童",
    # 暴力 / 极端威胁
    "杀了你全家",
    "杀你全家",
    "刀了你",
    "去死吧你",
    "祝你全家死",
    "全家死光",
    "断子绝孙",
    # 极端侮辱
    "杂种",
    "孽种",
    "死全家",
    "你妈死了",
]

# 中等候选词：命中后形成「疑似片段」送去 AI 第二轮判断。
DEFAULT_SEED: list[str] = [
    # 国骂系
    "傻逼",
    "煞笔",
    "沙比",
    "傻比",
    "傻叉",
    "傻屌",
    "傻鸟",
    "傻缺",
    "傻瓜蛋",
    "憨批",
    "蠢猪",
    "蠢货",
    "蠢驴",
    "白痴",
    "智障",
    "脑残",
    "弱智",
    "低能儿",
    "废物",
    "垃圾东西",
    "坑货",
    "狗东西",
    "狗日的",
    "狗娘养",
    "狗杂种",
    "王八蛋",
    "王八羔子",
    "贱人",
    "贱货",
    "婊子",
    "婊",
    "骚货",
    "荡妇",
    "破鞋",
    "野种",
    "畜生",
    "禽兽",
    "混账",
    "混蛋",
    "滚蛋",
    "滚犊子",
    "去死",
    "死开",
    "快滚",
    "滚出",
    # 性相关（避免露骨，靠 AI 判断语境）
    "操你",
    "肏你",
    "日你",
    "草你",
    "他妈的",
    "他妈",
    "你妈",
    "尼玛",
    "泥马",
    "你马的",
    "妈的",
    "麻痹的",
    "他妈了个",
    "靠北",
    "干他妈",
    "狗屎",
    "屎一样",
    "拉屎",
    "放屁",
    "屁话",
    "鸟人",
    "吊毛",
    "屌丝",
    "屌",
    "屁眼",
    # 英文 & 缩写
    "fuck",
    "fucking",
    "fucker",
    "shit",
    "bitch",
    "asshole",
    "bastard",
    "dick",
    "pussy",
    "cunt",
    "motherfucker",
    "kkk",
    "nmsl",
    "cnm",
    "tmd",
    "nmb",
    "wdnmd",
    "mlgb",
    "sb",
    "ntm",
    "rnm",
    "wtf",
]

# 歧义词：必须经过 AI 复核；local_only 模式下也不写 JSON。
DEFAULT_AMBIGUOUS: list[str] = [
    "牛逼",
    "牛批",
    "牛掰",
    "卧槽",
    "我操",
    "我去",
    "我靠",
    "操",
    "靠",
    "草",
    "晕死",
    "无语死",
    "笑死",
    "尼玛",
    "你妈",
    "妈的",
    "他妈的",
    "他妈的的",
    "靠北",
    "鸟人",
    "屌",
    "放屁",
]

# 单字 / 极短词：单独出现不算命中（极易误报），只在命中「中等词」时作为辅助。
_NEVER_STANDALONE = {"靠", "草", "操", "干", "日", "屌", "婊", "滚"}

# 拼音 / 谐音常见变形（写死在种子词里的同义变形，不进 JSON 词频统计的去重）。
DEFAULT_VARIANTS: dict[str, list[str]] = {
    "傻逼": ["煞笔", "沙比", "傻比", "sb", "傻b", "傻逼"],
    "他妈的": ["tmd", "他喵的", "他马的", "他妈得", "ta ma de"],
    "你妈的": ["nmd", "尼玛的", "泥马的", "你麻痹"],
    "操你妈": ["cnm", "草泥马", "吵你妈", "超你妈"],
    "尼玛": ["泥马", "你马", "尼马"],
    "牛逼": ["牛比", "牛掰", "牛批", "牛b"],
    "卧槽": ["我操", "我草", "沃槽", "我槽", "卧草"],
    "妈的": ["马的", "妈德", "麻的"],
    "fuck": ["f**k", "fk", "f uck", "phuck"],
}

# 需要忽略的聊天占位符（避免图片/表情占位符被当成垃圾文本送 AI）。
_PLACEHOLDER_RE = re.compile(r"\[(?:图片|表情|语音|视频|文件|动画表情|CQ:[^\]]+)\]")

# 连续重复字符压缩：哈哈哈 -> 哈，草草草 -> 草
_REPEAT_RE = re.compile(r"(.)\1{2,}")

# 夹在词中间的干扰符号（傻*逼、煞 笔、S B）
_SEPARATOR_RE = re.compile(r"[\s\.\*\-_~·•、,，。!！?？/\\|'\"“”‘’()（）\[\]【】<>《》@#$%^&+=`]+")

# 英文单词边界：避免 class / assume 这类词误中 sb
_EN_TOKEN_RE = re.compile(r"[a-z]+")


def normalize_text(text: str) -> str:
    """统一全角/半角、大小写，压缩重复字符，并移除图片/表情占位符。"""
    if not text:
        return ""
    text = _PLACEHOLDER_RE.sub(" ", text)
    # NFKC 把全角字母数字、全角标点转半角
    text = unicodedata.normalize("NFKC", text)
    text = text.lower()
    text = _REPEAT_RE.sub(r"\1", text)
    return text


def _compact(text: str) -> str:
    """去掉所有分隔符与空白，用于「夹符号」变形的匹配（傻*逼 -> 傻逼）。"""
    return _SEPARATOR_RE.sub("", text)


@dataclass
class Hit:
    """一次本地粗筛命中。"""

    term: str
    """命中的词条（词库原词）。"""
    snippet: str
    """包含该词的原文上下文片段（已裁剪，送去 AI）。"""
    tier: str
    """severe / seed / ambiguous"""
    index: int
    """在规范化原文中的起始位置。"""
    is_variant: bool = field(default=False)
    """是否通过拼音/谐音变形命中。"""


class LexiconEngine:
    """本地粗筛引擎：把一条消息切成「疑似片段」。"""

    # 纯英文词条（fuck/sb/tmd/nmsl...）：按字母边界匹配，
    # 左边/右边不能紧挨另一个英文字母，避免 assume / class 这类误报。
    _ASCII_WORD = re.compile(r"^[a-z]+$")

    def __init__(
        self,
        severe_terms: list[str] | None = None,
        seed_terms: list[str] | None = None,
        ambiguous_terms: list[str] | None = None,
        variants: dict[str, list[str]] | None = None,
        whitelist: list[str] | None = None,
    ) -> None:
        self.variants = {k: list(v) for k, v in (variants or DEFAULT_VARIANTS).items()}
        self.whitelist = {normalize_text(w).strip() for w in (whitelist or []) if w}

        self.severe = self._build(severe_terms if severe_terms is not None else DEFAULT_SEVERE, "severe")
        self.seed = self._build(seed_terms if seed_terms is not None else DEFAULT_SEED, "seed")
        if ambiguous_terms is None:
            ambiguous_terms = DEFAULT_AMBIGUOUS
        self.ambiguous = self._build(ambiguous_terms, "ambiguous")

        # 词 -> 等级，便于 AI 返回后纠正等级
        self.tier_of: dict[str, str] = {}
        for term, _tier in self.severe + self.seed + self.ambiguous:
            self.tier_of.setdefault(term, _tier)

    def _build(self, terms: list[str], tier: str) -> list[tuple[str, str]]:
        """返回 (规范化词条, 等级) 列表，按长度倒序，长词优先匹配。"""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in terms:
            if not raw:
                continue
            term = normalize_text(raw).strip()
            if not term or term in seen:
                continue
            seen.add(term)
            out.append((term, tier))
        out.sort(key=lambda item: len(item[0]), reverse=True)
        return out

    # ------------------------------------------------------------------
    # 匹配
    # ------------------------------------------------------------------

    def _find(self, norm: str, compact: str, term: str) -> list[int]:
        """在规范化文本与去符号文本中查找 term，返回所有起点（去符号文本里的下标）。"""
        positions: list[int] = []
        if self._ASCII_WORD.match(term):
            # 纯英文词条：先在原文（保留空格）里按「字母段」精确匹配，
            # 这样 "fuck you" 能命中 fuck，而 "fuckyou"/"assume" 不会误报。
            for m in re.finditer(r"[a-z]+", norm):
                if m.group(0) == term:
                    positions.append(max(0, m.start()))
            if positions:
                return positions
            # 原文没命中时，再在去符号文本里按中英混排规则找一次（如「s b东西」）
            start = compact.find(term)
            while start != -1:
                end = start + len(term)
                left_ok = start == 0 or not compact[start - 1].isascii() or not compact[start - 1].isalpha()
                right_ok = end >= len(compact) or not compact[end].isascii() or not compact[end].isalpha()
                if left_ok and right_ok:
                    positions.append(start)
                start = compact.find(term, start + 1)
            return positions

        if term in compact:
            start = compact.find(term)
            while start != -1:
                positions.append(start)
                start = compact.find(term, start + 1)

        # 夹符号变形：逐字符在去符号文本里找（compact 已去掉分隔符，天然支持「傻*逼」）
        return positions

    def scan(self, text: str) -> list[Hit]:
        """扫描一条文本，返回全部命中（同一位置可能多词命中，交给 merge 去重）。"""
        norm = normalize_text(text)
        if not norm.strip():
            return []
        compact = _compact(norm)
        if not compact:
            return []

        hits: list[Hit] = []
        taken: list[tuple[int, int]] = []

        def _overlaps(start: int, length: int) -> bool:
            end = start + length
            return any(not (end <= s or start >= e) for s, e in taken)

        # 白名单优先：整段包含白名单词时，先挖掉这些区间
        for w in sorted(self.whitelist, key=len, reverse=True):
            idx = compact.find(w)
            while idx != -1:
                taken.append((idx, idx + len(w)))
                idx = compact.find(w, idx + 1)

        for term, tier in self.severe + self.seed + self.ambiguous:
            # 单字词（靠/草/操/干/日/屌/婊/滚）单独出现几乎全是误报，直接跳过
            if term in _NEVER_STANDALONE:
                continue
            for pos in self._find(norm, compact, term):
                if _overlaps(pos, len(term)):
                    continue
                hits.append(
                    Hit(
                        term=term,
                        snippet=compact[max(0, pos - 8) : pos + len(term) + 8],
                        tier=tier,
                        index=pos,
                    )
                )
                taken.append((pos, pos + len(term)))
                break  # 同一个词每条消息只记一次

        # 拼音 / 谐音变形：只做补充，且不重复命中已命中词
        for base, variant_list in self.variants.items():
            if any(h.term == base for h in hits):
                continue
            for variant in variant_list:
                v = normalize_text(variant).strip()
                if not v:
                    continue
                for pos in self._find(norm, compact, v):
                    if _overlaps(pos, len(v)):
                        continue
                    hits.append(
                        Hit(
                            term=v,
                            snippet=compact[max(0, pos - 8) : pos + len(v) + 8],
                            tier=self.tier_of.get(base, "seed"),
                            index=pos,
                            is_variant=True,
                        )
                    )
                    taken.append((pos, pos + len(v)))
                    break

        hits.sort(key=lambda h: h.index)
        return hits

    @staticmethod
    def merge_snippets(
        text: str,
        hits: list[Hit],
        max_snippets: int = 3,
        radius: int = 12,
    ) -> list[str]:
        """把一条消息里分散的命中合并成少量上下文片段，压缩送 AI 的 token。

        规则：
        - 以每个命中为中心，左右各取 radius 个字符（已去符号）；
        - 相邻区间距离 <= radius 时合并，避免同一句话被切成好几段；
        - 最多保留 max_snippets 段，按原文顺序输出。
        """
        if not hits:
            return []
        compact = _compact(normalize_text(text))
        if not compact:
            return []

        spans: list[tuple[int, int]] = []
        for hit in sorted(hits, key=lambda h: h.index):
            start = max(0, hit.index - radius)
            end = min(len(compact), hit.index + len(hit.term) + radius)
            if spans and start - spans[-1][1] <= radius:
                spans[-1] = (spans[-1][0], max(spans[-1][1], end))
            else:
                spans.append((start, end))

        snippets: list[str] = []
        for start, end in spans[:max_snippets]:
            piece = compact[start:end].strip()
            if piece:
                snippets.append(piece)
        return snippets


def dedup_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 外部词库文件（桌面 SensitiveLexicon.json 等）读取
# ---------------------------------------------------------------------------


def load_external_wordlist(path: str | Path, skip_if_newer_than: bool = False) -> list[str]:
    """读取外部 JSON 词库。

    兼容以下结构：
    - {"words": [...]}
    - {"words": {"a": {...}}}  （字典形式，取 key）
    - [...]
    - {"lastUpdateDate": "...", "words": [...]}
    """
    p = Path(path)
    if not p.is_file():
        return []
    try:
        raw = p.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []

    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = None
        for key in ("words", "badwords", "sensitive", "data", "list"):
            value = data.get(key)
            if isinstance(value, list):
                items = value
                break
            if isinstance(value, dict):
                items = list(value.keys())
                break
        if items is None:
            # 字典本身可能就是 词->信息
            if all(isinstance(v, (dict, list, str, int)) for v in data.values()):
                items = list(data.keys())
            else:
                items = []
    else:
        items = []

    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(item.get("word") or item.get("text") or "").strip()
        else:
            text = ""
        if text:
            out.append(text)
    return out


def load_bundled_lexicon() -> tuple[list[str], list[str], list[str]]:
    """读取插件自带词库文件（可选，不存在则用内置默认）。"""
    base = Path(__file__).with_name("default_lexicon.json")
    if not base.is_file():
        return list(DEFAULT_SEVERE), list(DEFAULT_SEED), list(DEFAULT_AMBIGUOUS)
    try:
        data = json.loads(base.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return list(DEFAULT_SEVERE), list(DEFAULT_SEED), list(DEFAULT_AMBIGUOUS)
    severe = data.get("severe") or []
    seed = data.get("seed") or []
    ambiguous = data.get("ambiguous") or []
    return (
        list(severe) or list(DEFAULT_SEVERE),
        list(seed) or list(DEFAULT_SEED),
        list(ambiguous) or list(DEFAULT_AMBIGUOUS),
    )
