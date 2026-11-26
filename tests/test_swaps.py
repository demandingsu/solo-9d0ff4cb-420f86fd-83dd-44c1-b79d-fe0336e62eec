"""志愿裁判换班：赛程初始化、成圈检测、三人换班确认、
重叠/陈旧申请/已有比分三类整组退回、成功后清扫申请。"""
import pytest

from app import create_app
from app.swaps import find_cycles


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "DB_PATH": str(tmp_path / "swap_test.db")})
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def schedule_form_data(refs=None, times=None):
    refs = refs or {i: f"裁判{i}" for i in range(1, 7)}
    times = times or {}
    data = {}
    for i in range(1, 7):
        start, end = times.get(i, ("09:00", f"{9 + i:02d}:00"))
        data[f"start_{i}"] = start
        data[f"end_{i}"] = end
        data[f"referee_{i}"] = refs.get(i, f"裁判{i}")
    return data


def save_schedule(client, **kw):
    return client.post("/swaps/schedule", data=schedule_form_data(**kw))


def board(client):
    return client.get("/api/swaps").get_json()["board"]


def add_request(client, s, t):
    return client.post("/api/swaps/requests",
                       json={"source_match_id": s, "target_match_id": t})


def find_cycle(board_data, nodes):
    target = sorted(nodes)
    for c in board_data["cycles"]:
        if sorted(c["nodes"]) == target:
            return c
    raise AssertionError(f"未找到圈 {nodes}，现有 {board_data['cycles']}")


def confirm_cycle(client, board_data, nodes, *, token=None):
    c = find_cycle(board_data, nodes)
    return client.post("/api/swaps/confirm", json={
        "nodes": c["nodes"], "token": c["token"] if token is None else token,
    })


def refs_by_match(board_data):
    return {m["match_id"]: (m["referee"] or "") for m in board_data["matches"]}


# --------------------------------------------------------------------------- #
# 页面 / 赛程初始化
# --------------------------------------------------------------------------- #

def test_swap_page_renders_six_rows(client):
    resp = client.get("/swaps")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'data-testid="swap-page"' in html
    assert 'data-testid="schedule-form"' in html
    for i in range(1, 7):
        assert f'name="start_{i}"' in html
        assert f'name="referee_{i}"' in html
        assert f'data-testid="request-form-{i}"' in html
    # 导航入口存在
    assert "/swaps" in client.get("/").get_data(as_text=True)


def test_schedule_form_validates_and_is_atomic(client):
    data = schedule_form_data()
    data["end_3"] = "08:00"  # 结束早于开始
    resp = client.post("/swaps/schedule", data=data)
    assert resp.status_code == 400
    assert "结束时间必须晚于开始时间" in resp.get_data(as_text=True)
    # 整表原子：没有任何一场被写入
    assert board(client)["schedule_complete"] is False
    assert all(not m["referee"] for m in board(client)["matches"])


def test_schedule_saved_then_listed(client):
    assert save_schedule(client).status_code == 302
    b = board(client)
    assert b["schedule_complete"] is True
    assert refs_by_match(b)[1] == "裁判1"
    page = client.get("/swaps").get_data(as_text=True)
    assert "裁判1" in page and 'value="09:00"' in page


def test_schedule_json_partial_upsert(client):
    resp = client.post("/api/swaps/schedule", json={"schedule": {
        "1": {"start": "09:00", "end": "10:00", "referee": "张裁"},
    }})
    assert resp.status_code == 200
    b = board(client)
    assert refs_by_match(b)[1] == "张裁"
    assert b["schedule_complete"] is False  # 只填了一场


# --------------------------------------------------------------------------- #
# 纯算法：成圈检测
# --------------------------------------------------------------------------- #

def test_find_cycles_functional_graph():
    # 1<->2 与 3->4->5->3 两个圈；6->1 是挂向 1 圈的尾巴，不入圈
    edges = {1: 2, 2: 1, 3: 4, 4: 5, 5: 3, 6: 1}
    cycles = find_cycles(edges)
    assert [sorted(c) for c in cycles] == [[1, 2], [3, 4, 5]]
    three = next(c for c in cycles if sorted(c) == [3, 4, 5])
    # 方向：3->4->5->3，规范旋转后最小 id 3 在首位
    assert three == [3, 4, 5]
    assert find_cycles({1: 1}) == []  # 自环不算


# --------------------------------------------------------------------------- #
# 三人换班 happy path
# --------------------------------------------------------------------------- #

def test_three_person_cycle_listing_and_confirmation(client):
    save_schedule(client)
    # 1->3, 3->5, 5->1
    assert add_request(client, 1, 3).status_code == 200
    assert add_request(client, 3, 5).status_code == 200
    assert add_request(client, 5, 1).status_code == 200
    # 圈外一条指向圈内场次的申请 2->3（成功后应被一并撤下）
    assert add_request(client, 2, 3).status_code == 200

    b = board(client)
    assert len(b["cycles"]) == 1
    cyc = b["cycles"][0]
    assert cyc["nodes"] == [1, 3, 5]
    assert len(cyc["token"]) >= 16

    # 谁接哪场：第3场由裁判1接，第5场由裁判3接，第1场由裁判5接
    assign = {a["match_id"]: a["referee"] for a in cyc["post_assignment"]}
    assert assign == {3: "裁判1", 5: "裁判3", 1: "裁判5"}

    page = client.get("/swaps").get_data(as_text=True)
    assert "3 人换班圈" in page
    assert 'data-testid="confirm-cycle-1-3-5"' in page
    assert "裁判1" in page and "接" in page

    resp = confirm_cycle(client, b, [1, 3, 5])
    assert resp.status_code == 200, resp.get_data(as_text=True)
    result = resp.get_json()["result"]
    assert result["withdrawn_requests"] == 4

    b = board(client)
    refs = refs_by_match(b)
    assert refs[1] == "裁判5"
    assert refs[3] == "裁判1"
    assert refs[5] == "裁判3"
    # 圈外三场不变
    assert refs[2] == "裁判2" and refs[4] == "裁判4" and refs[6] == "裁判6"
    # 所有现行申请都被撤下（4 条全部以 1/3/5 为换出或换入）
    assert b["active_requests"] == []
    assert {r["status"] for r in b["requests"]} == {"withdrawn"}
    assert all(r["withdraw_reason"] == "cycle_confirmed" for r in b["requests"])
    assert b["cycles"] == []


def test_confirm_via_html_form_redirects(client):
    save_schedule(client)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    token = find_cycle(board(client), [1, 3, 5])["token"]

    resp = client.post("/swaps/confirm",
                       data={"nodes": "1,3,5", "token": token})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/swaps#cycles")
    assert refs_by_match(board(client))[3] == "裁判1"


def test_two_person_cycle_swaps_referees(client):
    save_schedule(client)
    add_request(client, 2, 4)
    add_request(client, 4, 2)
    b = board(client)
    assert find_cycle(b, [2, 4])["length"] == 2
    assert confirm_cycle(client, b, [2, 4]).status_code == 200
    refs = refs_by_match(board(client))
    assert refs[2] == "裁判4" and refs[4] == "裁判2"


def test_upsert_updates_existing_request(client):
    save_schedule(client)
    add_request(client, 1, 3)
    add_request(client, 1, 5)  # 同场更新
    b = board(client)
    assert len(b["active_requests"]) == 1
    assert b["active_requests"][0]["target_match_id"] == 5
    assert b["active_requests"][0]["version"] == 2

    # 自指被拒
    bad = add_request(client, 2, 2)
    assert bad.status_code == 400


# --------------------------------------------------------------------------- #
# 退回条件 1：组内申请自页面列出后改过（令牌/并发核对）
# --------------------------------------------------------------------------- #

def test_wrong_token_is_rejected_stale(client):
    save_schedule(client)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    b = board(client)
    resp = confirm_cycle(client, b, [1, 3, 5], token="deadbeef")
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "swap_cycle_stale"
    # 原分工与申请都保留
    assert refs_by_match(board(client))[3] == "裁判3"
    assert len(board(client)["cycles"]) == 1


def test_updated_application_since_listing_rejects(client):
    save_schedule(client)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    old_token = find_cycle(board(client), [1, 3, 5])["token"]

    # 页面列出后，第 1 场申请被改向
    assert add_request(client, 1, 4).status_code == 200
    resp = client.post("/api/swaps/confirm",
                       json={"nodes": [1, 3, 5], "token": old_token})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "swap_cycle_stale"
    assert refs_by_match(board(client))[1] == "裁判1"  # 分工未动

    # 即使改回原目标，version 已增加，旧令牌仍然失效
    add_request(client, 1, 3)
    resp = client.post("/api/swaps/confirm",
                       json={"nodes": [1, 3, 5], "token": old_token})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "swap_cycle_stale"

    # 用刷新后的新令牌可以成功
    new_b = board(client)
    assert confirm_cycle(client, new_b, [1, 3, 5]).status_code == 200


def test_cancel_makes_listed_token_stale(client):
    save_schedule(client)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    token = find_cycle(board(client), [1, 3, 5])["token"]

    assert client.post("/swaps/requests/5/cancel").status_code == 302
    resp = client.post("/api/swaps/confirm",
                       json={"nodes": [1, 3, 5], "token": token})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "swap_cycle_stale"


# --------------------------------------------------------------------------- #
# 退回条件 2：组内已有场次录了比分
# --------------------------------------------------------------------------- #

def test_score_recorded_before_confirm_rejects_group(client):
    save_schedule(client)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    b = board(client)
    token = find_cycle(b, [1, 3, 5])["token"]

    # 确认前，第 3 场通过现有小组比分接口录了比分
    score_resp = client.post("/api/groups/scores",
                             json={"scores": {"3": [3, 1]}})
    assert score_resp.status_code == 200

    # JSON：409 group_has_score
    resp = client.post("/api/swaps/confirm",
                       json={"nodes": [1, 3, 5], "token": token})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "group_has_score"
    assert body["detail"]["scored_match_ids"] == [3]

    # 原分工保留
    refs = refs_by_match(board(client))
    assert refs[1] == "裁判1" and refs[3] == "裁判3" and refs[5] == "裁判5"
    # 申请没有被撤下，圈仍在
    b2 = board(client)
    assert len(b2["cycles"]) == 1
    assert len(b2["active_requests"]) == 3

    # HTML 表单：同样 409 渲染退回提示
    html_resp = client.post("/swaps/confirm",
                            data={"nodes": "1,3,5", "token": token})
    assert html_resp.status_code == 409
    html = html_resp.get_data(as_text=True)
    assert 'data-testid="swap-error"' in html
    assert "已经录入了比分" in html


# --------------------------------------------------------------------------- #
# 退回条件 3：换班后同裁判两场时间重叠（检查全六场）
# --------------------------------------------------------------------------- #

def _overlap_schedule_kwargs():
    # 王双初始 M1(09:00-10:00) 与 M4(10:15-11:15) 不重叠；
    # 若 M1 换去 M3(09:30-10:30)，则 M3 与 M4(10:15 开始) 重叠。
    refs = {1: "王双", 2: "钱裁", 3: "李裁", 4: "王双", 5: "赵裁", 6: "孙裁"}
    times = {
        1: ("09:00", "10:00"),
        2: ("09:00", "10:00"),
        3: ("09:30", "10:30"),
        4: ("10:15", "11:15"),
        5: ("13:00", "14:00"),
        6: ("14:00", "15:00"),
    }
    return {"refs": refs, "times": times}


def test_post_swap_overlap_rejects_and_preserves(client):
    save_schedule(client, **_overlap_schedule_kwargs())
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)

    b = board(client)
    cyc = find_cycle(b, [1, 3, 5])
    assert cyc["time_conflicts"], "预检应已提示换班后的重叠"

    resp = confirm_cycle(client, b, [1, 3, 5])
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "time_overlap"
    assert "王双" in body["message"]

    # 原分工不变：M3 仍是李裁；申请仍在
    b2 = board(client)
    refs = refs_by_match(b2)
    assert refs[1] == "王双" and refs[3] == "李裁" and refs[4] == "王双"
    assert len(b2["active_requests"]) == 3


def test_back_to_back_slots_are_not_overlap(client):
    kw = _overlap_schedule_kwargs()
    kw["times"][4] = ("10:30", "11:30")  # 与 M3 10:30 端点相接
    save_schedule(client, **kw)
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    b = board(client)
    assert find_cycle(b, [1, 3, 5])["time_conflicts"] == []
    assert confirm_cycle(client, b, [1, 3, 5]).status_code == 200
    # 王双换去第 3 场，与第 4 场背靠背，允许
    assert refs_by_match(board(client))[3] == "王双"


def test_incomplete_schedule_blocks_confirm(client):
    # 只通过 JSON 填第 1 场，其余缺失
    client.post("/api/swaps/schedule", json={"schedule": {
        "1": {"start": "09:00", "end": "10:00", "referee": "王双"}}})
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_request(client, s, t)
    b = board(client)
    resp = confirm_cycle(client, b, [1, 3, 5])
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "schedule_incomplete"


def test_health_and_api_board(client):
    assert client.get("/healthz").status_code == 200
    js = client.get("/api/swaps")
    assert js.status_code == 200 and js.get_json()["ok"] is True
    assert len(js.get_json()["board"]["matches"]) == 6
