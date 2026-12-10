# -*- coding: utf-8 -*-
"""在线切流压测第二闸：真实 uvicorn 服务上多会话并发写，零 500、重放不撞主键。

TestClient 的 anyio portal 不是线程安全的，并发压测必须打真实服务。
用后台 uvicorn + urllib 多线程模拟多名映射员同时写。
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
import uuid
from contextlib import closing

import pytest

from services import cutover_svc


def _free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveServer:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def request(self, method: str, path: str, token: str, body=None):
        data = None
        headers = {"X-Sparsemap-Token": token}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARSEMAP_DATA", str(tmp_path))
    monkeypatch.setenv("SPARSEMAP_PORT", "0")
    cutover_svc.reset()

    import uvicorn

    from main import create_app

    port = _free_port()
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    config.load()
    server.lifespan = config.lifespan_class(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % port
    # 等服务起来
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            urllib.request.urlopen(base + "/login", timeout=2)
            break
        except Exception:
            time.sleep(0.2)
    srv = _LiveServer(base)
    status, payload = srv.request(
        "POST", "/api/login", "", {"username": "admin", "password": "admin123"}
    )
    # login 用不到 token 头
    req = urllib.request.Request(
        base + "/api/login",
        data=json.dumps({"username": "admin", "password": "admin123"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        token = json.loads(resp.read().decode("utf-8"))["token"]
    srv.token = token
    try:
        yield srv
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_live_concurrent_writes_zero_failure(live):
    """四会话并发各写 30 条干净区段：全部 200，零服务端失败。"""
    statuses: list[int] = []
    lock = threading.Lock()
    run_id = uuid.uuid4().hex[:6]

    def worker(seq):
        local = []
        for i in range(30):
            code = "EXT-L%s-%02d-%02d" % (run_id, seq, i)
            st, _ = live.request(
                "POST",
                "/api/extents",
                live.token,
                {
                    "ext_code": code,
                    "vol_code": "VOL-E",
                    "start_lba": 60000 + seq * 400 + i * 8,
                    "length_sec": 8,
                    "status": "草稿",
                },
            )
            local.append(st)
        with lock:
            statuses.extend(local)

    threads = [threading.Thread(target=worker, args=(s,)) for s in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(statuses) == 120
    assert statuses.count(200) == 120
    st, light = live.request("GET", "/api/gate/cutover", live.token)
    assert light["server_error"] == 0
    assert light["light"] == "绿"
    assert light["ok_count"] == 120


def test_live_concurrent_same_key_single_winner(live):
    """多会话同抢一个正式键：恰好一条 200，其余干净 400，无 500。"""
    code = "EXT-RACE-" + uuid.uuid4().hex[:8]
    results: list[int] = []
    lock = threading.Lock()

    def worker():
        st, _ = live.request(
            "POST",
            "/api/extents",
            live.token,
            {
                "ext_code": code,
                "vol_code": "VOL-A",
                "start_lba": 30000,
                "length_sec": 8,
                "status": "已分配",
            },
        )
        with lock:
            results.append(st)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1
    assert all(st in (200, 400) for st in results)
    st, light = live.request("GET", "/api/gate/cutover", live.token)
    assert light["server_error"] == 0


def test_live_replay_never_500_and_oob_blocked(live):
    """重放不撞主键 500；越界正式落库与空心打洞都被干净 400 拦。"""
    payload = {
        "ext_code": "EXT-RP-" + uuid.uuid4().hex[:8],
        "vol_code": "VOL-E",
        "start_lba": 50000,
        "length_sec": 8,
        "status": "草稿",
    }
    st1, _ = live.request("POST", "/api/extents", live.token, payload)
    assert st1 == 200
    replay_codes = []
    for _ in range(6):
        st, _ = live.request("POST", "/api/extents", live.token, payload)
        replay_codes.append(st)
    assert replay_codes == [400] * 6

    # 越界正式落库
    st_oob, body_oob = live.request(
        "POST",
        "/api/extents",
        live.token,
        {
            "ext_code": "EXT-OOB-" + uuid.uuid4().hex[:8],
            "vol_code": "VOL-A",
            "start_lba": 999999,
            "length_sec": 8,
            "status": "已分配",
        },
    )
    assert st_oob == 400 and "LBA-OOB" in body_oob["error"]

    # 影子段 + 空心打洞
    sh = "EXT-SH-" + uuid.uuid4().hex[:8]
    st_sh, _ = live.request(
        "POST",
        "/api/extents",
        live.token,
        {"ext_code": sh, "vol_code": "VOL-A", "start_lba": 65536, "length_sec": 8, "status": "草稿"},
    )
    assert st_sh == 200
    st_pun, body_pun = live.request(
        "POST",
        "/api/punches",
        live.token,
        {"punch_code": "PUN-SH-" + uuid.uuid4().hex[:8], "ext_code": sh, "hole_lba": 65536, "hole_len": 8, "status": "已打洞"},
    )
    assert st_pun == 400 and ("影子" in body_pun["error"] or "空心" in body_pun["error"])

    st, light = live.request("GET", "/api/gate/cutover", live.token)
    assert light["server_error"] == 0 and light["light"] == "绿"
    assert light["boundary_reject"] >= 2


def test_live_three_faces_boundary_consistency(live):
    """三面同读同拦：总账接口、门快照、阻断队列对同一越界键结论一致。"""
    sh = "EXT-FACE-" + uuid.uuid4().hex[:8]
    live.request(
        "POST",
        "/api/extents",
        live.token,
        {"ext_code": sh, "vol_code": "VOL-A", "start_lba": 65536, "length_sec": 8, "status": "草稿"},
    )
    st, ledger = live.request("GET", "/api/gate/boundary?ref=VOL-A", live.token)
    assert ledger["blocked"] is True and sh in ledger["oob_codes"]
    assert ledger["light"] == "红"
    st, snap = live.request("GET", "/api/gate/snapshot?ref=VOL-A", live.token)
    assert snap["boundary"]["blocked"] is True
    assert snap["boundary"]["light"] == "红"
    # 同一套切流健康灯
    assert snap["cutover"]["light"] == ledger["cutover"]["light"]
