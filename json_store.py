"""结果 JSON 的安全写入与结构识别。

核心约束（用户明确要求）：
- 不得擅自改动已有文件结构；
- 只按文件现有格式追加新词，不重建文件；
- 写入前备份，写入后校验，校验失败自动回滚。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 可能是「词条数组」的字段名候选，按优先级排列
WORD_ARRAY_KEYS = ("words", "badwords", "sensitive", "sensitiveWords", "list", "data", "词库", "词表")


class JsonWriteError(Exception):
    """JSON 写入失败。"""


@dataclass
class JsonPlan:
    """描述「要写到哪、按什么结构写」。"""

    mode: str = "merge"
    """merge / overwrite"""
    field_key: str = "words"
    """词条所在的顶层字段名。"""
    container_kind: str = "dict"
    """根结构：dict / list"""
    original_text: str = ""
    """写入前文件原文（用于回滚与 diff）。"""
    existed: bool = False
    """文件在写入前是否存在。"""
    original_data: Any = None
    """解析后的原数据。"""
    extra_fields: dict[str, Any] = field(default_factory=dict)
    """需要额外写入/更新的顶层字段。"""


def detect_structure(data: Any, forced_field: str = "auto") -> tuple[str, str]:
    """识别根结构与词条数组字段。

    Returns:
        (容器类型, 字段名)。容器类型为 dict / list。
    """
    if isinstance(data, list):
        return "list", ""

    if not isinstance(data, dict):
        # 空文件或无法识别：退回默认结构 {"words": [...]}
        return "dict", "words"

    if forced_field and forced_field not in ("auto", ""):
        return "dict", forced_field

    # 优先匹配已知字段名
    for key in WORD_ARRAY_KEYS:
        if isinstance(data.get(key), list):
            return "dict", key

    # 再找「元素都是字符串的数组」字段（如 {"foo": ["a", "b"]}）
    for key, value in data.items():
        if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
            return "dict", key

    # 找不到任何数组字段：用已知字段名，或第一个字段
    if data:
        return "dict", WORD_ARRAY_KEYS[0]
    return "dict", "words"


def load_plan(
    path: Path,
    *,
    mode: str = "merge",
    field_mode: str = "auto",
    extra_fields: dict[str, Any] | None = None,
) -> JsonPlan:
    """读取目标文件并生成写入计划；文件不存在时给出安全默认结构。"""
    plan = JsonPlan(mode=mode, extra_fields=dict(extra_fields or {}))

    if path.is_file():
        try:
            plan.original_text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise JsonWriteError(f"读取 {path} 失败：{exc}") from exc
        plan.existed = True
        try:
            plan.original_data = json.loads(plan.original_text) if plan.original_text.strip() else None
        except json.JSONDecodeError as exc:
            raise JsonWriteError(
                f"{path} 不是合法 JSON（第 {exc.lineno} 行）：拒绝写入以免破坏文件。"
            ) from exc
        plan.container_kind, plan.field_key = detect_structure(plan.original_data, field_mode)
    else:
        plan.existed = False
        plan.original_data = {}
        plan.container_kind = "dict"
        plan.field_key = field_mode if field_mode not in ("auto", "") else WORD_ARRAY_KEYS[0]

    return plan


def existing_terms(plan: JsonPlan) -> list[str]:
    """读取目标文件中已有的词条（仅字符串数组）。"""
    data = plan.original_data
    if plan.container_kind == "list":
        return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []
    if not isinstance(data, dict):
        return []
    value = data.get(plan.field_key)
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                for k in ("word", "text", "name"):
                    if isinstance(item.get(k), str):
                        out.append(item[k])
                        break
        return out
    if isinstance(value, dict):
        return [k for k in value]
    return []


def apply_plan(plan: JsonPlan, new_terms: list[str], *, indent: int = 2, today: str = "") -> str:
    """生成最终写盘文本（不落盘），保证原有字段、顺序、类型不被破坏。"""
    if plan.mode == "overwrite":
        root: Any = {} if plan.container_kind == "dict" else []
    else:
        # merge：在原数据上原地修改副本
        root = json.loads(json.dumps(plan.original_data)) if plan.original_data is not None else ({} if plan.container_kind == "dict" else [])

    if plan.container_kind == "list":
        if not isinstance(root, list):
            root = []
        seen = {t for t in root if isinstance(t, str)}
        for term in new_terms:
            if term not in seen:
                root.append(term)
                seen.add(term)
    else:
        if not isinstance(root, dict):
            # 原文件是非法根类型（如字符串/数字）：拒绝覆盖，交给上层报错
            raise JsonWriteError("目标 JSON 根节点类型不受支持（既不是对象也不是数组）。")
        key = plan.field_key or WORD_ARRAY_KEYS[0]
        current = root.get(key)
        if isinstance(current, dict):
            for term in new_terms:
                if term not in current:
                    current[term] = ""
        elif isinstance(current, list):
            seen: set[str] = set()
            for item in current:
                if isinstance(item, str):
                    seen.add(item)
                elif isinstance(item, dict):
                    for k in ("word", "text", "name"):
                        if isinstance(item.get(k), str):
                            seen.add(item[k])
                            break
            for term in new_terms:
                if term not in seen:
                    current.append(term)
                    seen.add(term)
        elif current is None and plan.mode == "merge":
            # 字段不存在：不擅自新增字段，除非是新建文件
            if plan.existed:
                raise JsonWriteError(
                    f"目标文件中没有可识别的词条数组字段「{key}」，为避免改动结构已中止写入。"
                    "请在插件配置中把「新词写入字段」设为确切的字段名。"
                )
            root[key] = list(new_terms)
        else:
            root[key] = list(new_terms)

        for field_name, value in plan.extra_fields.items():
            real = today if value == "auto" else value
            if field_name in root and plan.mode == "merge" and root[field_name] != real:
                # merge 模式下不擅自改写已有字段，除非调用方明确要求
                continue
            root[field_name] = real

    return json.dumps(root, ensure_ascii=False, indent=indent if indent > 0 else None)


def atomic_write(path: Path, text: str, *, backup: bool = True) -> Path | None:
    """原子写入：先写临时文件再替换，失败不留半个文件。返回备份路径（若有）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None

    if backup and path.is_file():
        bak_dir = path.parent / ".bak"
        bak_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup_path = bak_dir / f"{path.stem}_{stamp}{path.suffix}"
        try:
            shutil.copy2(path, backup_path)
        except OSError:
            backup_path = None

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        # 校验临时文件确实是合法 JSON
        json.loads(tmp_path.read_text(encoding="utf-8"))
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return backup_path


def write_result(
    path: Path,
    new_terms: list[str],
    *,
    mode: str = "merge",
    field_mode: str = "auto",
    extra_fields: dict[str, Any] | None = None,
    indent: int = 2,
    backup: bool = True,
    dry_run: bool = False,
    today: str = "",
) -> tuple[str, Path | None]:
    """完整流程：读 → 计划 → 生成 → 备份 → 原子写 → 校验。"""
    plan = load_plan(path, mode=mode, field_mode=field_mode, extra_fields=extra_fields)
    text = apply_plan(plan, new_terms, indent=indent, today=today)
    if dry_run:
        return text, None
    backup_path = atomic_write(path, text, backup=backup)
    # 写后复读校验
    check = json.loads(path.read_text(encoding="utf-8"))
    if plan.container_kind == "dict" and isinstance(plan.original_data, dict):
        missing = [k for k in plan.original_data if k not in check and plan.mode == "merge"]
        if missing:
            if backup_path:
                shutil.copy2(backup_path, path)
            raise JsonWriteError(f"写入校验失败，已回滚（缺失字段：{missing}）。")
    return text, backup_path
