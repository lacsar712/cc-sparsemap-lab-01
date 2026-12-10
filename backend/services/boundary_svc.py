# -*- coding: utf-8 -*-
"""越界总账：卷册登记、区段分配、打洞回收三面同读同拦的唯一事实来源。

口径（同一套灯，三面共用）：
- 越界影子段：起点/长度/对齐或卷内容量任一不过的区段，或状态已标“越界”。
  影子段不得冒充正式：不计正式段计数，不产生打洞回收额度。
- 正式段：几何落在卷内且状态为“已分配”的区段。
- 回收额度锁：挂在越界影子段上的打洞一律记为锁定（假绿），额度不计可回收。
- 卷边界状态 blocked：存在任何越界影子段；cleared：全部干净。
  blocked 时三面写口灰死并亮拒因；cleared 时只亮可推进绿灯。
"""
from __future__ import annotations

from typing import Any

from db import connect
from services.map_core import as_int, validate_lba_range, validate_punch

EXTENT_GRAIN = 8
PUNCH_GRAIN = 8
FORMAL_EXTENT_STATUS = "已分配"
OOB_EXTENT_STATUS = "越界"


def extent_geometry(row: dict[str, Any], capacity: Any) -> dict[str, Any]:
    """重算一条区段相对卷内容量的几何结论，带越界拒因。"""
    res = validate_lba_range(row.get("start_lba"), row.get("length_sec"), capacity)
    return {
        "ok": bool(res.get("ok")),
        "reason": "" if res.get("ok") else str(res.get("reason") or "区段越界"),
        "start": res.get("start"),
        "length": res.get("length"),
        "end": res.get("end"),
    }


def is_oob_extent(row: dict[str, Any], capacity: Any) -> bool:
    """影子段判定：几何越界，或状态已经挂着越界徽。两者任一成立即影子。"""
    if str(row.get("status") or "") == OOB_EXTENT_STATUS:
        return True
    return not extent_geometry(row, capacity)["ok"]


def _volume_map(conn) -> dict[str, dict[str, Any]]:
    vols = conn.execute("SELECT * FROM volume_book").fetchall()
    return {str(r["vol_code"]): dict(r) for r in vols}


def volume_ledger(vol_code: str) -> dict[str, Any]:
    """单卷越界总账：拒因、正式段计数、回收额度锁、现行灯。"""
    code = str(vol_code or "")
    with connect() as conn:
        vol_row = conn.execute(
            "SELECT * FROM volume_book WHERE vol_code=?",
            (code,),
        ).fetchone()
        ext_rows = conn.execute(
            "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id",
            (code,),
        ).fetchall()
        punch_rows = conn.execute(
            "SELECT p.* FROM punch_hole p JOIN extent_alloc e ON p.ext_code = e.ext_code WHERE e.vol_code=?",
            (code,),
        ).fetchall()

    if not vol_row:
        return {
            "vol_code": code,
            "found": False,
            "blocked": True,
            "light": "红",
            "reasons": ["卷册不存在"],
            "formal_count": 0,
            "extent_total": 0,
            "oob_count": 0,
            "oob_codes": [],
            "reclaimable_sectors": 0,
            "locked_sectors": 0,
            "locked_punches": [],
            "extents": [],
            "cutover": None,
        }

    vol = dict(vol_row)
    cap = vol.get("capacity_lba")
    ext_view: list[dict[str, Any]] = []
    oob_codes: list[str] = []
    reasons: list[str] = []
    formal_count = 0
    formal_codes: set[str] = set()

    for row in ext_rows:
        item = dict(row)
        geo = extent_geometry(item, cap)
        oob = is_oob_extent(item, cap)
        item["boundary_oob"] = oob
        item["boundary_reason"] = geo["reason"]
        item["formal"] = (not oob) and str(item.get("status") or "") == FORMAL_EXTENT_STATUS
        if oob:
            oob_codes.append(str(item.get("ext_code") or ""))
            reasons.append(
                "区段 " + str(item.get("ext_code") or "") + " 判 LBA-OOB：" + (geo["reason"] or "状态挂越界徽")
            )
        elif item["formal"]:
            formal_count += 1
            formal_codes.add(str(item.get("ext_code") or ""))
        ext_view.append(item)

    locked_punches: list[dict[str, Any]] = []
    locked_sectors = 0
    reclaimable_sectors = 0
    for prow in punch_rows:
        p = dict(prow)
        host = next((e for e in ext_view if str(e.get("ext_code")) == str(p.get("ext_code"))), None)
        host_oob = bool(host and host.get("boundary_oob"))
        hl, err = as_int(p.get("hole_len"), "打洞长度")
        secs = int(hl) if (not err and hl is not None and hl > 0) else 0
        # 打洞自身几何也要复核，避免未对齐/越出区段的洞被算成可回收
        host_geo_ok = False
        punch_geo_reason = ""
        if host is not None:
            pres = validate_punch(
                p.get("hole_lba"),
                p.get("hole_len"),
                host.get("start_lba"),
                host.get("length_sec"),
            )
            host_geo_ok = bool(pres.get("ok"))
            if not host_geo_ok:
                punch_geo_reason = str(pres.get("reason") or "打洞无效")
        if host_oob:
            p["quota_locked"] = True
            p["lock_reason"] = "宿主区段 " + str(p.get("ext_code") or "") + " 越界，打洞落在空心映射上"
            locked_punches.append(p)
            locked_sectors += secs
            reasons.append(
                "打洞 " + str(p.get("punch_code") or "") + " 挂越界宿主 " + str(p.get("ext_code") or "") + "，回收额度锁定"
            )
        elif not host_geo_ok:
            p["quota_locked"] = True
            p["lock_reason"] = punch_geo_reason
            locked_punches.append(p)
            locked_sectors += secs
            reasons.append(
                "打洞 " + str(p.get("punch_code") or "") + " 几何无效（" + punch_geo_reason + "），回收额度锁定"
            )
        else:
            p["quota_locked"] = False
            p["lock_reason"] = ""
            if str(p.get("status") or "") == "已打洞":
                reclaimable_sectors += secs

    blocked = bool(oob_codes or locked_punches)
    from services.cutover_svc import traffic_light

    return {
        "vol_code": code,
        "found": True,
        "blocked": blocked,
        "light": "红" if blocked else "绿",
        "reasons": reasons,
        "formal_count": formal_count,
        "extent_total": len(ext_rows),
        "oob_count": len(oob_codes),
        "oob_codes": oob_codes,
        "reclaimable_sectors": reclaimable_sectors,
        "locked_sectors": locked_sectors,
        "locked_punches": [
            {"punch_code": x.get("punch_code"), "ext_code": x.get("ext_code"), "reason": x.get("lock_reason")}
            for x in locked_punches
        ],
        "extents": [
            {
                "ext_code": e.get("ext_code"),
                "status": e.get("status"),
                "start_lba": e.get("start_lba"),
                "length_sec": e.get("length_sec"),
                "boundary_oob": e.get("boundary_oob"),
                "boundary_reason": e.get("boundary_reason"),
                "formal": e.get("formal"),
            }
            for e in ext_view
        ],
        "cutover": traffic_light(),
    }


def boundary_overview() -> dict[str, Any]:
    """三面顶部共用的现行灯：逐卷总账 + 全局切流健康。"""
    with connect() as conn:
        vols = conn.execute("SELECT vol_code FROM volume_book ORDER BY id").fetchall()
    ledgers = [volume_ledger(str(r["vol_code"])) for r in vols]
    any_blocked = any(bool(x.get("blocked")) for x in ledgers)
    from services.cutover_svc import traffic_light

    return {
        "global_light": "红" if any_blocked else "绿",
        "blocked_volumes": [x["vol_code"] for x in ledgers if x.get("blocked")],
        "volumes": ledgers,
        "cutover": traffic_light(),
    }


def assert_volume_clear(vol_code: str) -> None:
    """写口硬拦：卷上越界键未清时，任何正式挂靠/打洞都拒绝。"""
    ledger = volume_ledger(vol_code)
    if not ledger.get("found"):
        raise ValueError("卷册不存在")
    if ledger.get("blocked"):
        detail = "；".join(ledger.get("reasons") or []) or "卷存在越界键"
        raise ValueError("LBA-OOB未清，写口灰死：" + detail)


def assert_extent_host_clear(ext_code: str) -> dict[str, Any]:
    """打洞写口硬拦：宿主区段必须存在、几何干净且非越界影子，返回宿主行。"""
    code = str(ext_code or "")
    with connect() as conn:
        ext = conn.execute(
            "SELECT * FROM extent_alloc WHERE ext_code=?",
            (code,),
        ).fetchone()
        if not ext:
            raise ValueError("区段不存在")
        vol = conn.execute(
            "SELECT capacity_lba FROM volume_book WHERE vol_code=?",
            (str(ext["vol_code"]),),
        ).fetchone()
    if not vol:
        raise ValueError("卷册不存在")
    host = dict(ext)
    geo = extent_geometry(host, vol["capacity_lba"])
    if not geo["ok"] or str(host.get("status") or "") == OOB_EXTENT_STATUS:
        raise ValueError(
            "宿主区段 " + code + " 属越界影子段（" + (geo["reason"] or "状态挂越界徽") + "），禁止打洞落到空心映射"
        )
    return host
