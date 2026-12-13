"""消息采集与按日落盘。

存储设计：
- 每条消息写一行 JSONL：data/messages/YYYY-MM-DD.jsonl
- 追加写（O(1)），不随消息量增长而变慢；
- 同一秒内并发写入用文件锁串行化；
- 只保留最近 keep_days 天，避免磁盘无限增长。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class MessageRecord:
    """一条被采集的消息。"""

    ts: float
    """Unix 时间戳（秒）。"""
    msg_type: str
    """private / group"""
    sender_id: str
    sender_name: str
    session_id: str
    """群号或对方 QQ 号。"""
    text: str
    group_name: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "t": round(self.ts, 3),
                "ty": self.msg_type,
                "u": self.sender_id,
                "n": self.sender_name,
                "s": self.session_id,
                "g": self.group_name,
                "x": self.text,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_obj(cls, obj: dict[str, Any]) -> MessageRecord | None:
        try:
            return cls(
                ts=float(obj["t"]),
                msg_type=str(obj.get("ty", "")),
                sender_id=str(obj.get("u", "")),
                sender_name=str(obj.get("n", "")),
                session_id=str(obj.get("s", "")),
                text=str(obj.get("x", "")),
                group_name=str(obj.get("g", "")),
            )
        except (KeyError, TypeError, ValueError):
            return None


class MessageStore:
    """按日存放的原始消息库。"""

    def __init__(self, root: Path, keep_days: int = 30) -> None:
        self.root = Path(root)
        self.msg_dir = self.root / "messages"
        self.keep_days = max(1, int(keep_days))
        self._lock = asyncio.Lock()
        self.msg_dir.mkdir(parents=True, exist_ok=True)

    def day_path(self, day: date) -> Path:
        return self.msg_dir / f"{day.isoformat()}.jsonl"

    def today_path(self) -> Path:
        return self.day_path(datetime.now().date())

    async def append(self, record: MessageRecord) -> None:
        """追加一条消息。写失败不应该影响机器人正常聊天。"""
        path = self.day_path(datetime.fromtimestamp(record.ts).date())
        line = record.to_json() + "\n"
        async with self._lock:
            try:
                with path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
            except OSError:
                # 目录被删/磁盘只读时尝试重建一次
                self.msg_dir.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)

    async def flush(self) -> None:
        """空实现：append 已即时落盘，保留接口便于将来切换缓冲写。"""
        return None

    def load_day(self, day: date) -> list[MessageRecord]:
        """读取某天的全部消息（跳过损坏行）。"""
        path = self.day_path(day)
        if not path.is_file():
            return []
        out: list[MessageRecord] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rec = MessageRecord.from_obj(obj)
                    if rec is not None:
                        out.append(rec)
        except OSError:
            return []
        return out

    def has_day(self, day: date) -> bool:
        return self.day_path(day).is_file()

    def stats(self, day: date) -> tuple[int, int]:
        """返回 (消息条数, 去重发言人数)。"""
        records = self.load_day(day)
        return len(records), len({r.sender_id for r in records})

    def cleanup(self) -> int:
        """删除超过 keep_days 的原始日志，返回删除数量。"""
        cutoff = datetime.now().date() - timedelta(days=self.keep_days)
        removed = 0
        for path in self.msg_dir.glob("*.jsonl"):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff:
                with contextlib.suppress(OSError):
                    path.unlink()
                    removed += 1
        return removed


def now_ts() -> float:
    return time.time()
