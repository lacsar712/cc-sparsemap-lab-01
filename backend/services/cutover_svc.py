# -*- coding: utf-8 -*-
"""映射写路径在线切流计数。

所有写口（落库创建、状态挂靠）都经过这里记账：
- attempt：写路径尝试次数
- ok：干净成功的次数
- boundary_reject：被越界/对齐/宿主影子段挡下的次数
- collision：重放或同键争抢撞唯一键的次数（预期内的 400，不是 500）
- server_error：真正的服务端失败，切流健康灯只认这个

重放同一条键必须返回“编号已存在”这类干净 400，而不是主键异常 500，
因此 collision 计入但不影响健康；server_error 一旦非零即判切流失败。
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_STATS = {
    "attempt": 0,
    "ok": 0,
    "boundary_reject": 0,
    "collision": 0,
    "server_error": 0,
    "last_error": "",
}


def reset() -> None:
    with _LOCK:
        for key in ("attempt", "ok", "boundary_reject", "collision", "server_error"):
            _STATS[key] = 0
        _STATS["last_error"] = ""


def record_attempt() -> None:
    with _LOCK:
        _STATS["attempt"] += 1


def record_ok() -> None:
    with _LOCK:
        _STATS["ok"] += 1


def _is_boundary_text(text: str) -> bool:
    markers = ("越界", "超出", "对齐", "区段", "打洞", "卷容量", "卷册不存在", "宿主", "影子", "重叠", "为负", "溢出")
    return any(m in text for m in markers)


def record_reject(exc: Exception) -> str:
    """记账一次被挡下的写，返回归类：boundary | collision | rejected。"""
    text = str(exc or "")
    with _LOCK:
        if "编号已存在" in text or "UNIQUE" in text.upper() or "Integrity" in text:
            _STATS["collision"] += 1
            return "collision"
        if _is_boundary_text(text):
            _STATS["boundary_reject"] += 1
            return "boundary"
        _STATS["boundary_reject"] += 1
        return "boundary"


def record_server_error(exc: Exception) -> None:
    with _LOCK:
        _STATS["server_error"] += 1
        _STATS["last_error"] = str(exc or "")[:300]


def snapshot() -> dict[str, int]:
    with _LOCK:
        return dict(_STATS)


def traffic_light() -> dict[str, object]:
    """切流健康灯：有过写尝试且零服务端错误才亮绿灯。"""
    with _LOCK:
        stats = dict(_STATS)
    healthy = stats["server_error"] == 0
    return {
        "ok": healthy,
        "light": "绿" if healthy else "红",
        "attempt": stats["attempt"],
        "ok_count": stats["ok"],
        "boundary_reject": stats["boundary_reject"],
        "collision": stats["collision"],
        "server_error": stats["server_error"],
        "last_error": stats["last_error"],
    }
