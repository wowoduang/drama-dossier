#!/usr/bin/env python3
"""FFmpeg 版本差异的集中处理。

FFmpeg 7.1 引入 `/` 前缀语法，用文件提供 filtergraph：`-/filter_complex 路径`。
之后的版本移除了 `-filter_complex_script`，而这两个选项不会同时存在于同一个构建里。
调用方不该把选项名写死：探测一次，用当前构建支持的那个，FILTER_FILE 占位符不变。

探测方式必须是实际执行而不是查帮助文本：这两个选项都不出现在 `ffmpeg -h full`
的输出里，按字符串判断会永远落到兜底分支。
"""
from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache


def _accepts_option(binary: str, option: str) -> bool:
    """该构建是否认识这个选项：只认「未识别」，其余错误（如读不到文件）都不算。"""
    try:
        result = subprocess.run(
            [binary, "-hide_banner", option, "__probe__", "-f", "null", "-"],
            capture_output=True,
            text=True,
            errors="replace",
        )
    except OSError:
        return False
    message = (result.stdout or "") + (result.stderr or "")
    return "Unrecognized option" not in message and "Option not found" not in message


@lru_cache(maxsize=None)
def filter_script_option(ffmpeg: str | None = None) -> str:
    """返回当前 FFmpeg 构建支持的「从文件读取 filtergraph」选项。

    老构建优先保持原行为；新构建回落到 `/` 前缀语法。两者都不认识时返回旧选项，
    与改动前一致，失败信息仍由调用方原样抛出。
    """
    binary = ffmpeg or shutil.which("ffmpeg")
    if not binary:
        return "-filter_complex_script"
    if _accepts_option(binary, "-filter_complex_script"):
        return "-filter_complex_script"
    if _accepts_option(binary, "-/filter_complex"):
        return "-/filter_complex"
    return "-filter_complex_script"
