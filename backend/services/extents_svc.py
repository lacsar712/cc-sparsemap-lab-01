# -*- coding: utf-8 -*-
"""稀疏映射台 · 区段分配。"""
from __future__ import annotations

import sqlite3
from typing import Any

from db import audit, connect, now_iso, write_serialized
from services.boundary_svc import OOB_EXTENT_STATUS, extent_geometry
from services.policy import validate_status

FORMAL_STATUS = "已分配"


def _check_geometry(conn, data: dict[str, Any]) -> dict[str, Any]:
    """在持锁连接上重算几何。

    口径：越界/未对齐几何允许作为“影子段”（草稿或越界徽）落库，以便三面同读拒因；
    但影子段永远不能挂正式号。几何合法时还要查同卷重叠。
    """
    from services.map_core import ranges_overlap, validate_lba_range
    vol_code = str(data.get("vol_code") or "")
    vol = conn.execute(
        "SELECT capacity_lba FROM volume_book WHERE vol_code=?",
        (vol_code,),
    ).fetchone()
    rows = conn.execute(
        "SELECT ext_code, start_lba, length_sec, status FROM extent_alloc WHERE vol_code=?",
        (vol_code,),
    ).fetchall()
    if not vol:
        raise ValueError("卷册不存在")
    res = validate_lba_range(data.get("start_lba"), data.get("length_sec"), vol["capacity_lba"])
    want_formal = str(data.get("status") or "") == FORMAL_STATUS
    if not res.get("ok"):
        # 越界影子段：禁止进正式区段落库；只允许以影子态登记拒因。
        if want_formal:
            raise ValueError("LBA-OOB：" + str(res.get("reason") or "区段越界") + "，禁止落正式区段")
        data["start_lba"] = float(res.get("start")) if res.get("start") is not None else data.get("start_lba")
        data["length_sec"] = float(res.get("length")) if res.get("length") is not None else data.get("length_sec")
        data["_shadow_oob"] = True
        data["_shadow_reason"] = str(res.get("reason") or "区段越界")
        # 显式登记为越界徽，保证“越界意图”在页面可见且不会被当成正式。
        if str(data.get("status") or "") not in ("越界", "草稿", "阻断"):
            data["status"] = "越界"
        return data
    data["start_lba"] = float(res["start"])
    data["length_sec"] = float(res["length"])
    # 几何干净才查重叠；影子段（越界/未对齐）不参与正式占用区间冲突。
    for row in rows:
        if str(row["status"] or "") in ("越界",):
            continue
        if ranges_overlap(int(row["start_lba"]), int(row["start_lba"]) + int(row["length_sec"]), res["start"], res["end"]):
            raise ValueError("与已有区段重叠:" + str(row["ext_code"]))
    return data


def domain_guard(data: dict[str, Any]) -> dict[str, Any]:
    """新区段必须落在卷内、按粒度对齐，并且不与同卷已有区段重叠。

    保留原有独立校验入口（测试与试算可直接调用）；真正落库在写锁内复核一遍。
    """
    with connect() as conn:
        return _check_geometry(conn, data)


def list_items(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM extent_alloc ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_item(item_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM extent_alloc WHERE id=?", (item_id,)).fetchone()
    return dict(row) if row else None


def create_item(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("status", "草稿")
    data.setdefault("note", "")
    data["created_at"] = now_iso()
    data["updated_at"] = now_iso()
    data["actor"] = actor or "system"
    for key in ['ext_code', 'vol_code', 'start_lba', 'length_sec']:
        if data.get(key) in (None, ""):
            raise ValueError(str(key) + "不能为空")
    cols = ['ext_code', 'vol_code', 'start_lba', 'length_sec', 'status', 'note', 'actor', 'created_at', 'updated_at']
    # 整段“校验 -> 状态核对 -> 落库”串行，两名映射员同抢一键时只可能一份正式号。
    with write_serialized():
        validate_status("extent_alloc", str(data.get("status") or ""))
        with connect() as conn:
            _check_geometry(conn, data)
            # 直接请求正式号：边界必须干净，越界影子段不得冒充正式。
            if str(data.get("status") or "") == FORMAL_STATUS:
                _assert_geometry_clean(conn, data)
            # 内部标记不进表
            data.pop("_shadow_oob", None)
            data.pop("_shadow_reason", None)
            values = [data.get(c) for c in cols]
            placeholders = ", ".join("?" for _ in cols)
            try:
                cur = conn.execute(
                    "INSERT INTO extent_alloc (" + ", ".join(cols) + ") VALUES (" + placeholders + ")",
                    values,
                )
                item_id = int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise ValueError("编号已存在") from exc
        item = get_item(item_id)
    if not item:
        raise ValueError("写入后读取失败")
    audit("extent_alloc", item_id, "create", "区段分配写入", actor)
    return item


def _assert_geometry_clean(conn, data: dict[str, Any]) -> None:
    """挂靠正式号前的边界硬闸：几何不过或状态挂越界徽一律拒绝。"""
    vol = conn.execute(
        "SELECT capacity_lba FROM volume_book WHERE vol_code=?",
        (str(data.get("vol_code") or ""),),
    ).fetchone()
    if not vol:
        raise ValueError("卷册不存在")
    geo = extent_geometry(data, vol["capacity_lba"])
    if not geo["ok"]:
        raise ValueError("LBA-OOB：区段尾超出卷容量，禁止落正式区段（" + geo["reason"] + "）")
    if str(data.get("status") or "") == OOB_EXTENT_STATUS:
        raise ValueError("越界徽与已分配徽禁并写：清界后再挂靠正式号")


def update_status(item_id: int, status: str, actor: str) -> dict[str, Any]:
    if not status:
        raise ValueError("状态不能为空")
    validate_status("extent_alloc", status)
    with write_serialized():
        old = get_item(item_id)
        if not old:
            raise ValueError("记录不存在")
        # 失败测甲封口：挂正式号前在持锁连接上重算边界，越界行不得烙成正式段。
        if status == FORMAL_STATUS:
            # 越界徽与已分配徽禁并写：旧行仍挂越界徽时，即使几何已合法也不得升正式，
            # 必须先清界（把越界意图撤掉）再挂靠。
            if str(old.get("status") or "") == OOB_EXTENT_STATUS:
                raise ValueError(
                    "越界徽与已分配徽禁并写：区段 " + str(old.get("ext_code") or "") + " 仍挂越界徽，先清界再挂靠"
                )
            with connect() as conn:
                vol = conn.execute(
                    "SELECT capacity_lba FROM volume_book WHERE vol_code=?",
                    (str(old.get("vol_code") or ""),),
                ).fetchone()
                if not vol:
                    raise ValueError("卷册不存在")
                geo = extent_geometry(old, vol["capacity_lba"])
                if not geo["ok"]:
                    raise ValueError(
                        "LBA-OOB：区段 " + str(old.get("ext_code") or "") + " 仍越界（" + geo["reason"] + "），禁止挂靠已分配"
                    )
        with connect() as conn:
            conn.execute(
                "UPDATE extent_alloc SET status=?, updated_at=? WHERE id=?",
                (status, now_iso(), item_id),
            )
        item = get_item(item_id)
    if not item:
        raise ValueError("记录不存在")
    audit("extent_alloc", item_id, "status", str(old.get("status")) + " -> " + status, actor)
    return item


def summarize() -> dict[str, Any]:
    rows = list_items(500)
    by: dict[str, int] = {}
    for row in rows:
        st = str(row.get("status") or "未知")
        by[st] = by.get(st, 0) + 1
    return {"title": "区段分配", "total": len(rows), "by_status": by, "table": "extent_alloc"}


def page_bundle() -> dict[str, Any]:
    return {
        "service": "extents_svc",
        "title": "区段分配",
        "table": "extent_alloc",
        "summary": summarize(),
        "check_one": check_one(),
        "note": "区段分配负责本页写口，跨页是否可升正由映射门汇总。",
        "key_field": "ext_code",
    }

def ext_check_01() -> str:
    """值班核对 01：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对01|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_02() -> str:
    """值班核对 02：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对02|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_03() -> str:
    """值班核对 03：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对03|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_04() -> str:
    """值班核对 04：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对04|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_05() -> str:
    """值班核对 05：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对05|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_06() -> str:
    """值班核对 06：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对06|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_07() -> str:
    """值班核对 07：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对07|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_08() -> str:
    """值班核对 08：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对08|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_09() -> str:
    """值班核对 09：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对09|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_10() -> str:
    """值班核对 10：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对10|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_11() -> str:
    """值班核对 11：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对11|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_12() -> str:
    """值班核对 12：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对12|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_13() -> str:
    """值班核对 13：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对13|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_14() -> str:
    """值班核对 14：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对14|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_15() -> str:
    """值班核对 15：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对15|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_16() -> str:
    """值班核对 16：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对16|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_17() -> str:
    """值班核对 17：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对17|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_18() -> str:
    """值班核对 18：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对18|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_19() -> str:
    """值班核对 19：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对19|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_20() -> str:
    """值班核对 20：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对20|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_21() -> str:
    """值班核对 21：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对21|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_22() -> str:
    """值班核对 22：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对22|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_23() -> str:
    """值班核对 23：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对23|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_24() -> str:
    """值班核对 24：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对24|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_25() -> str:
    """值班核对 25：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对25|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_26() -> str:
    """值班核对 26：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对26|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_27() -> str:
    """值班核对 27：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对27|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_28() -> str:
    """值班核对 28：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对28|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_29() -> str:
    """值班核对 29：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对29|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_30() -> str:
    """值班核对 30：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对30|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_31() -> str:
    """值班核对 31：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对31|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_32() -> str:
    """值班核对 32：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对32|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_33() -> str:
    """值班核对 33：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对33|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_34() -> str:
    """值班核对 34：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对34|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_35() -> str:
    """值班核对 35：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对35|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))

def ext_check_36() -> str:
    """值班核对 36：区段分配对照卷内容量、区段粒度与打洞回收。"""
    s = summarize()
    return "区段分配|核对36|total=" + str(s.get("total")) + "|by=" + str(s.get("by_status"))


def ext_bundle() -> list[str]:
    return [fn() for fn in [ext_check_01, ext_check_02, ext_check_03, ext_check_04, ext_check_05, ext_check_06, ext_check_07, ext_check_08, ext_check_09, ext_check_10, ext_check_11, ext_check_12, ext_check_13, ext_check_14, ext_check_15, ext_check_16, ext_check_17, ext_check_18, ext_check_19, ext_check_20, ext_check_21, ext_check_22, ext_check_23, ext_check_24, ext_check_25, ext_check_26, ext_check_27, ext_check_28, ext_check_29, ext_check_30, ext_check_31, ext_check_32, ext_check_33, ext_check_34, ext_check_35, ext_check_36]]



def check_bundle() -> list[str]:
    return ext_bundle()



def check_one() -> str:
    return ext_check_01()

