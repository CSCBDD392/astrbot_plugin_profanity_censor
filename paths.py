"""路径解析：把配置里的可读路径（~/Desktop、%USERPROFILE% 等）转成真实路径。"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def desktop_dir() -> Path:
    """尽力找到真实桌面目录。

    Windows 桌面常被 OneDrive 重定向，%~DP 不可靠；
    优先查询注册表（Shell Folders\\Desktop），其次回退到 ~/Desktop、~/桌面。
    """
    candidates: list[Path] = []

    home = Path.home()
    candidates.extend([home / "Desktop", home / "桌面"])

    if sys.platform == "win32":
        try:
            import winreg

            values = {}
            for root_key in (winreg.HKEY_CURRENT_USER,):
                for sub in (
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                ):
                    try:
                        with winreg.OpenKey(root_key, sub) as key:
                            value, _ = winreg.QueryValueEx(key, "Desktop")
                            values[sub] = os.path.expandvars(str(value))
                    except OSError:
                        continue
            # User Shell Folders 更权威，放后面覆盖
            for path_str in values.values():
                candidates.insert(0, Path(path_str))
        except Exception:  # noqa: BLE001 - 非 Windows 或权限问题都回退
            pass

    # OneDrive 重定向的常见路径
    onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if onedrive:
        candidates.insert(0, Path(onedrive) / "Desktop")
        candidates.insert(0, Path(onedrive) / "桌面")

    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue

    # 都找不到（如无图形界面）：回退到 home/Desktop 并让调用方自行创建
    return home / "Desktop"


def resolve_path(raw: str, base_dir: Path | None = None) -> Path:
    """解析配置中的路径。

    支持：
    - 空串 -> 桌面 / SensitiveLexicon.json
    - ~ / ~/Desktop
    - %USERPROFILE% / $HOME 等环境变量
    - 绝对路径
    - 相对路径（相对 AstrBot 根目录）
    """
    text = (raw or "").strip()

    if not text:
        return desktop_dir() / "SensitiveLexicon.json"

    # 展开环境变量（Windows %VAR%、POSIX $VAR 都支持）
    text = os.path.expandvars(text)

    # 以 ~ 开头：手工展开，避免 expanduser 在 Windows 上的奇怪行为
    if text.startswith("~"):
        rest = text[1:].lstrip("\\/")
        if not rest:
            return Path.home()
        # ~/Desktop 与 ~/桌面 都映射到真实桌面
        lowered = rest.lower().replace("\\", "/")
        if lowered in ("desktop", "桌面") or lowered.startswith(("desktop/", "桌面/")):
            remainder = lowered.split("/", 1)[1] if "/" in lowered else ""
            return desktop_dir() / remainder if remainder else desktop_dir()
        return Path.home() / rest

    p = Path(text)
    if p.is_absolute():
        return p

    # 相对路径：优先 AstrBot 根目录
    if base_dir:
        return (base_dir / p).resolve()
    return p.resolve()
