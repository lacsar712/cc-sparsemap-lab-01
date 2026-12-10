# -*- coding: utf-8 -*-
"""越界封口三闸与三面账实一致。

失败测甲：区段正式行不得在边界仍标 LBA-OOB 时增出。
失败测乙：打洞回收不得把越界影子段对账成可打洞假绿、预占回收额度。
争用失败测：两路会话同抢越界/同键分配，串行后只可能一份正式号。
三面：卷册登记、区段分配、打洞回收同读同一套越界现行灯。
"""
from __future__ import annotations

import threading

import pytest

from db import connect
from services import boundary_svc, cutover_svc, extents_svc, punches_svc
from seed import seed_data


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARSEMAP_DATA", str(tmp_path))
    cutover_svc.reset()
    seed_data()
    return tmp_path


def _make_shadow():
    """VOL-A 容量 65536，起点 65536 的区段尾必越界，登记成影子段。"""
    return extents_svc.create_item(
        {
            "ext_code": "EXT-OOB",
            "vol_code": "VOL-A",
            "start_lba": 65536,
            "length_sec": 8,
            "status": "草稿",
            "note": "",
        },
        "tester",
    )


def test_shadow_extent_is_listed_with_reason_but_not_formal(seeded):
    shadow = _make_shadow()
    ledger = boundary_svc.volume_ledger("VOL-A")
    assert ledger["blocked"] is True
    assert ledger["light"] == "红"
    assert "EXT-OOB" in ledger["oob_codes"]
    # 影子段不计正式段计数
    assert ledger["formal_count"] == 2  # 种子里 VOL-A 原有 EXT-A1/EXT-A2
    assert all("LBA-OOB" in r for r in ledger["reasons"] if "EXT-OOB" in r)
    view = next(e for e in ledger["extents"] if e["ext_code"] == "EXT-OOB")
    assert view["boundary_oob"] is True and view["formal"] is False
    assert shadow["status"] in ("草稿", "越界")


def test_failure_jia_oob_row_cannot_be_promoted_to_formal(seeded):
    """失败测甲：越界行不得挂靠已分配，正式主册计数不得上涨。"""
    shadow = _make_shadow()
    before = boundary_svc.volume_ledger("VOL-A")["formal_count"]
    with pytest.raises(ValueError) as exc:
        extents_svc.update_status(shadow["id"], "已分配", "tester")
    assert "LBA-OOB" in str(exc.value) or "越界" in str(exc.value)
    # 直接以正式态插越界段同样被拦
    with pytest.raises(ValueError):
        extents_svc.create_item(
            {
                "ext_code": "EXT-OOB2",
                "vol_code": "VOL-A",
                "start_lba": 70000,
                "length_sec": 8,
                "status": "已分配",
                "note": "",
            },
            "tester",
        )
    after = boundary_svc.volume_ledger("VOL-A")
    assert after["formal_count"] == before
    with connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM extent_alloc WHERE vol_code='VOL-A' AND status='已分配'"
        ).fetchone()["c"]
    assert n == before


def test_failure_yi_punch_on_hollow_map_blocked_and_quota_locked(seeded):
    """失败测乙：越界影子段上的打洞硬拦，不预占回收额度、不亮假绿。"""
    shadow = _make_shadow()
    with pytest.raises(ValueError) as exc:
        punches_svc.create_item(
            {
                "punch_code": "PUN-HOLLOW",
                "ext_code": "EXT-OOB",
                "hole_lba": 65536,
                "hole_len": 8,
                "status": "已打洞",
                "note": "",
            },
            "tester",
        )
    assert "空心映射" in str(exc.value) or "影子" in str(exc.value)
    with connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM punch_hole WHERE punch_code='PUN-HOLLOW'").fetchone()["c"]
    assert n == 0
    ledger = boundary_svc.volume_ledger("VOL-A")
    # 没有落库就不产生额度占用；可回收额度只来自干净正式段上的已打洞
    assert ledger["locked_sectors"] == 0
    assert ledger["reclaimable_sectors"] >= 0


def test_locked_quota_when_shadow_already_has_punch(seeded):
    """若库里已存在挂在影子段上的打洞（历史脏数据），对账必须锁额度、亮拒因。"""
    _make_shadow()
    with connect() as conn:
        conn.execute(
            "INSERT INTO punch_hole(punch_code, ext_code, hole_lba, hole_len, status, note, actor, created_at, updated_at)"
            " VALUES ('PUN-DIRTY','EXT-OOB',65536,8,'已打洞','脏','tester','t','t')"
        )
        conn.commit()
    ledger = boundary_svc.volume_ledger("VOL-A")
    assert ledger["blocked"] is True
    assert ledger["locked_sectors"] == 8
    lock = next(x for x in ledger["locked_punches"] if x["punch_code"] == "PUN-DIRTY")
    assert "越界" in lock["reason"]
    # 假绿不得计入可回收：可回收额只来自干净正式段 EXT-A1 上的 PUN-A1（512 扇区），
    # 挂在影子段上的 8 扇区被额度锁挡下，不进可回收。
    assert ledger["reclaimable_sectors"] == 512
    assert "PUN-DIRTY" in {x["punch_code"] for x in ledger["locked_punches"]}


def test_contention_same_key_single_formal_row(seeded):
    """争用失败测：八路同抢同一正式键，串行后只落一份正式号。"""
    outcomes: list[str] = []

    def worker():
        try:
            extents_svc.create_item(
                {
                    "ext_code": "EXT-RACE",
                    "vol_code": "VOL-A",
                    "start_lba": 30000,
                    "length_sec": 8,
                    "status": "已分配",
                    "note": "",
                },
                "mapper",
            )
            outcomes.append("ok")
        except ValueError:
            outcomes.append("rej")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1
    with connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM extent_alloc WHERE ext_code='EXT-RACE'").fetchone()["c"]
    assert n == 1


def test_contention_same_span_overlap_single_winner(seeded):
    """同卷同区间不同键：重叠闸在写锁内复核，只允许一条正式段。"""
    outcomes: list[str] = []

    def worker(i):
        try:
            extents_svc.create_item(
                {
                    "ext_code": "EXT-OV%02d" % i,
                    "vol_code": "VOL-A",
                    "start_lba": 40000,
                    "length_sec": 8,
                    "status": "已分配",
                    "note": "",
                },
                "mapper",
            )
            outcomes.append("ok")
        except ValueError:
            outcomes.append("rej")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1


def test_contention_extent_and_punch_writers_no_dup(seeded):
    """区段写口与打洞写口双会话顶撞：不双写、不抛意外错误。"""
    errors: list[Exception] = []

    def write_extents():
        try:
            for i in range(20):
                extents_svc.create_item(
                    {
                        "ext_code": "EXT-RC%02d" % i,
                        "vol_code": "VOL-E",
                        "start_lba": 8192 + i * 8,
                        "length_sec": 8,
                        "status": "草稿",
                        "note": "",
                    },
                    "mapper",
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def write_punches():
        try:
            for i in range(20):
                punches_svc.create_item(
                    {
                        "punch_code": "PUN-RC%02d" % i,
                        "ext_code": "EXT-E1",
                        "hole_lba": (i * 8) % 8192,
                        "hole_len": 8,
                        "status": "草稿",
                        "note": "",
                    },
                    "mapper",
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=write_extents), threading.Thread(target=write_punches)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with connect() as conn:
        ce = conn.execute("SELECT COUNT(*) AS c FROM extent_alloc WHERE ext_code LIKE 'EXT-RC%'").fetchone()["c"]
        cp = conn.execute("SELECT COUNT(*) AS c FROM punch_hole WHERE punch_code LIKE 'PUN-RC%'").fetchone()["c"]
    assert ce == 20 and cp == 20


def test_three_faces_share_one_light_and_clearing_restores_green(seeded):
    """同一键现行灯只能亮一套；清界后三面只亮绿灯，越界意图不再冒头。"""
    _make_shadow()
    overview = boundary_svc.boundary_overview()
    assert overview["global_light"] == "红"
    assert "VOL-A" in overview["blocked_volumes"]
    # 三面读的是同一个 volume_ledger 口径
    for vol in overview["volumes"]:
        again = boundary_svc.volume_ledger(vol["vol_code"])
        assert again["blocked"] == vol["blocked"]
        assert again["light"] == vol["light"]

    # 清界：删掉越界影子段
    with connect() as conn:
        conn.execute("DELETE FROM extent_alloc WHERE ext_code='EXT-OOB'")
        conn.commit()
    cleared = boundary_svc.volume_ledger("VOL-A")
    assert cleared["blocked"] is False
    assert cleared["light"] == "绿"
    assert cleared["oob_codes"] == []
    # 同一套灯：VOL-A 已离开全局阻断名单（全局是否仍红取决于别的卷，如种子里的 VOL-C）
    overview2 = boundary_svc.boundary_overview()
    assert "VOL-A" not in overview2["blocked_volumes"]
    vol_a = next(v for v in overview2["volumes"] if v["vol_code"] == "VOL-A")
    assert vol_a["light"] == "绿"


def test_oob_badge_and_formal_badge_never_coexist(seeded):
    """越界徽与已分配徽禁并写：挂越界徽的行不能被改成已分配。"""
    shadow = extents_svc.create_item(
        {
            "ext_code": "EXT-BADGE",
            "vol_code": "VOL-A",
            "start_lba": 65536,
            "length_sec": 8,
            "status": "越界",
            "note": "",
        },
        "tester",
    )
    assert shadow["status"] == "越界"
    with pytest.raises(ValueError):
        extents_svc.update_status(shadow["id"], "已分配", "tester")


def test_clean_geometry_with_oob_badge_still_blocked_until_cleared(seeded):
    """几何干净但挂越界徽：同样禁并写；撤掉越界意图（转草稿）后才可升正式。"""
    row = extents_svc.create_item(
        {
            "ext_code": "EXT-BADGE2",
            "vol_code": "VOL-A",
            "start_lba": 24000,
            "length_sec": 8,
            "status": "越界",
            "note": "",
        },
        "tester",
    )
    # 几何其实合法，但徽记未清
    with pytest.raises(ValueError) as exc:
        extents_svc.update_status(row["id"], "已分配", "tester")
    assert "禁并写" in str(exc.value) or "越界徽" in str(exc.value)
    # 清界：撤掉越界徽转草稿，再升正式成功
    extents_svc.update_status(row["id"], "草稿", "tester")
    cleared = extents_svc.update_status(row["id"], "已分配", "tester")
    assert cleared["status"] == "已分配"


def test_clean_formal_extent_and_punch_still_allowed(seeded):
    """封口不误伤：干净正式段与其上的打洞照常推进。"""
    ext = extents_svc.create_item(
        {
            "ext_code": "EXT-OK",
            "vol_code": "VOL-A",
            "start_lba": 20000,
            "length_sec": 16,
            "status": "已分配",
            "note": "",
        },
        "tester",
    )
    pun = punches_svc.create_item(
        {
            "punch_code": "PUN-OK",
            "ext_code": "EXT-OK",
            "hole_lba": 20000,
            "hole_len": 8,
            "status": "已打洞",
            "note": "",
        },
        "tester",
    )
    assert ext["status"] == "已分配" and pun["status"] == "已打洞"
    ledger = boundary_svc.volume_ledger("VOL-A")
    assert ledger["reclaimable_sectors"] >= 8
