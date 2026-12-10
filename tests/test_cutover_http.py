# -*- coding: utf-8 -*-
"""映射写路径在线切流压测：零服务端失败，重放不撞主键 500。

收工双闸之一：切流压测必须绿。干净写全 200；越界/重放是预期内干净 400，
health light 只在出现真正 server_error 时转红。
"""
from __future__ import annotations

import threading

import pytest

from services import cutover_svc
from seed import seed_data


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARSEMAP_DATA", str(tmp_path))
    cutover_svc.reset()
    seed_data()
    from fastapi.testclient import TestClient

    from main import create_app

    c = TestClient(create_app())
    tok = c.post("/api/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    c.headers.update({"X-Sparsemap-Token": tok})
    return c


def test_cutover_clean_writes_zero_server_error(client):
    fails = []
    for i in range(80):
        r = client.post(
            "/api/extents",
            json={
                "ext_code": "EXT-ST%03d" % i,
                "vol_code": "VOL-E",
                "start_lba": 16384 + i * 8,
                "length_sec": 8,
                "status": "草稿",
            },
        )
        if r.status_code != 200:
            fails.append((r.status_code, r.text[:80]))
    assert fails == []
    light = client.get("/api/gate/cutover").json()
    assert light["server_error"] == 0
    assert light["light"] == "绿"
    assert light["ok_count"] == 80


def test_cutover_oob_is_clean_reject_not_server_error(client):
    r = client.post(
        "/api/extents",
        json={
            "ext_code": "EXT-BAD",
            "vol_code": "VOL-A",
            "start_lba": 999999,
            "length_sec": 8,
            "status": "已分配",
        },
    )
    assert r.status_code == 400
    light = client.get("/api/gate/cutover").json()
    assert light["server_error"] == 0 and light["light"] == "绿"
    assert light["boundary_reject"] >= 1


def test_cutover_replay_never_primary_key_500(client):
    payload = {
        "ext_code": "EXT-RP",
        "vol_code": "VOL-E",
        "start_lba": 50000,
        "length_sec": 8,
        "status": "草稿",
    }
    first = client.post("/api/extents", json=payload)
    # 原样重放：必须是干净 400（重叠/编号），绝不能是 500 主键异常
    for _ in range(5):
        again = client.post("/api/extents", json=payload)
        assert again.status_code == 400
    assert first.status_code == 200
    light = client.get("/api/gate/cutover").json()
    assert light["server_error"] == 0


def test_cutover_unique_key_collision_classified(client):
    body = {
        "vol_code": "VOL-RP",
        "label": "重放卷",
        "sector_bytes": 512,
        "capacity_lba": 4096,
        "status": "草稿",
    }
    assert client.post("/api/volumes", json=body).status_code == 200
    dup = client.post("/api/volumes", json=body)
    assert dup.status_code == 400 and "编号已存在" in dup.json()["error"]
    light = client.get("/api/gate/cutover").json()
    assert light["collision"] >= 1 and light["server_error"] == 0


def test_boundary_endpoint_serves_three_faces(client):
    # 先造越界影子段
    client.post(
        "/api/extents",
        json={
            "ext_code": "EXT-SH",
            "vol_code": "VOL-A",
            "start_lba": 65536,
            "length_sec": 8,
            "status": "草稿",
        },
    )
    ledger = client.get("/api/gate/boundary?ref=VOL-A").json()
    assert ledger["blocked"] is True and ledger["light"] == "红"
    assert "EXT-SH" in ledger["oob_codes"]
    assert "formal_count" in ledger and "locked_sectors" in ledger
    overview = client.get("/api/gate/boundary").json()
    assert overview["global_light"] == "红"
    assert "cutover" in overview and overview["cutover"]["light"] == "绿"
    # 打洞写口在影子段上被干净拦下
    r = client.post(
        "/api/punches",
        json={"punch_code": "PUN-SH", "ext_code": "EXT-SH", "hole_lba": 65536, "hole_len": 8, "status": "已打洞"},
    )
    assert r.status_code == 400


def test_cutover_reset_endpoint(client):
    client.post(
        "/api/extents",
        json={"ext_code": "EXT-X", "vol_code": "VOL-E", "start_lba": 55000, "length_sec": 8, "status": "草稿"},
    )
    assert client.get("/api/gate/cutover").json()["attempt"] >= 1
    client.post("/api/gate/cutover/reset")
    light = client.get("/api/gate/cutover").json()
    assert light["attempt"] == 0 and light["server_error"] == 0
