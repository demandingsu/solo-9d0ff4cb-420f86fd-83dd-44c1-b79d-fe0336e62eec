#!/usr/bin/env python3
"""黑盒试跑：志愿裁判换班 —— 重点验证题目点名的两个场景：

  A. 确认前组内已有比分 -> 整组退回、原分工/申请保留；
  B. 三人换班 -> 裁判正确轮换，相关申请全部撤下。

另含：页面列出后的陈旧令牌拒绝、换班后时间重叠拒绝。

仅用标准库，可对本机 gunicorn 或 `docker compose up` 后的服务运行：
    python3 scripts/e2e_swap_trial.py http://127.0.0.1:5000

退出码 0 表示全部断言通过。建议使用全新 DB。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000").rstrip("/")

failures: list[str] = []
passed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"  ✅ {name}")
    else:
        failures.append(f"{name} {detail}")
        print(f"  ❌ {name} {detail}")


def call(method: str, path: str, *, form=None, body=None):
    data = None
    headers = {}
    if form is not None:
        data = urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def board():
    status, text = call("GET", "/api/swaps")
    assert status == 200, (status, text[:300])
    return json.loads(text)["board"]


def get_cycle(b, nodes):
    wanted = sorted(nodes)
    for c in b["cycles"]:
        if sorted(c["nodes"]) == wanted:
            return c
    raise AssertionError(f"未找到圈 {nodes}: {json.dumps(b['cycles'], ensure_ascii=False)[:500]}")


def refs(b):
    return {m["match_id"]: m.get("referee") for m in b["matches"]}


def schedule_form(overlap=False):
    if overlap:
        names = {1: "王双", 2: "钱裁", 3: "李裁", 4: "王双", 5: "赵裁", 6: "孙裁"}
        times = {
            1: ("09:00", "10:00"), 2: ("09:00", "10:00"),
            3: ("09:30", "10:30"), 4: ("10:15", "11:15"),
            5: ("13:00", "14:00"), 6: ("14:00", "15:00"),
        }
    else:
        names = {1: "张裁", 2: "李裁", 3: "王裁", 4: "赵裁", 5: "钱裁", 6: "孙裁"}
        times = {
            1: ("09:00", "09:40"), 2: ("09:00", "09:40"),
            3: ("10:00", "10:40"), 4: ("10:00", "10:40"),
            5: ("11:00", "11:40"), 6: ("11:00", "11:40"),
        }
    form = {}
    for i in range(1, 7):
        form[f"referee_{i}"] = names[i]
        form[f"start_{i}"], form[f"end_{i}"] = times[i]
    return form


def add_req(s, t):
    return call("POST", "/api/swaps/requests",
                body={"source_match_id": s, "target_match_id": t})


def main() -> int:
    print(f"▶ 对 {BASE} 进行志愿裁判换班黑盒试跑")

    status, _ = call("GET", "/healthz")
    check("健康检查 /healthz=200", status == 200, str(status))

    # 1) 页面与六场赛程初始化 ----------------------------------------------
    status, page = call("GET", "/swaps")
    check("换班页可打开且含六场赛程表单",
          status == 200 and 'data-testid="schedule-form"' in page
          and all(f'name="referee_{i}"' in page for i in range(1, 7)))

    status, body = call("POST", "/swaps/schedule", form=schedule_form())
    check("整表保存六场时间与初始裁判成功", status in (200, 302), str(status))
    b = board()
    check("API 显示赛程已完整", b["schedule_complete"] is True)
    check("初始裁判写入正确（M1=张裁/M3=王裁/M5=钱裁）",
          refs(b).get(1) == "张裁" and refs(b).get(3) == "王裁"
          and refs(b).get(5) == "钱裁", str(refs(b)))

    # 2) 先建三人圈 1->3->5->1，并在确认前给第 3 场录比分 -------------------
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        st, _ = add_req(s, t)
        check(f"登记申请 第{s}场 -> 第{t}场 成功", st == 200, str(st))

    b = board()
    cyc = get_cycle(b, [1, 3, 5])
    token = cyc["token"]
    check("网页/API 找出唯一三人圈 [1,3,5]",
          len(b["cycles"]) == 1 and cyc["nodes"] == [1, 3, 5],
          str([c["nodes"] for c in b["cycles"]]))
    assign = {a["match_id"]: a["referee"] for a in cyc["post_assignment"]}
    check("列出谁接哪场：M3=张裁、M5=王裁、M1=钱裁",
          assign == {1: "钱裁", 3: "张裁", 5: "王裁"}, str(assign))

    status, text = call("POST", "/api/groups/scores",
                        body={"scores": {"3": [3, 1]}})
    check("确认前给第 3 场录比分 3:1 成功", status == 200, str(status))

    status, text = call("POST", "/api/swaps/confirm",
                        body={"nodes": [1, 3, 5], "token": token})
    js = json.loads(text) if text else {}
    check("带比分确认 -> HTTP 409", status == 409, str(status))
    check("退回代码 group_has_score", js.get("code") == "group_has_score",
          str(js.get("code")))

    b = board()
    check("退回后原分工保留（M3 仍是王裁）", refs(b).get(3) == "王裁",
          str(refs(b)))
    check("退回后三条申请与圈都保留",
          len(b["active_requests"]) == 3 and len(b["cycles"]) == 1)

    status, html = call("POST", "/swaps/confirm",
                        form={"nodes": "1,3,5", "token": token})
    check("HTML 表单确认同样 409 并提示“已经录入了比分”",
          status == 409 and 'data-testid="swap-error"' in html
          and "已经录入了比分" in html, str(status))

    # 清掉比分，排除该阻挡项
    status, _ = call("POST", "/api/groups/scores",
                     body={"scores": {"3": [None, None]}})
    check("清空第 3 场比分以便继续换班", status == 200, str(status))

    # 3) 三人换班成功路径 + 圈外指向圈内的申请一并撤下 -----------------------
    status, _ = call("POST", "/swaps/requests",
                     form={"source_match_id": "2", "target_match_id": "3"})
    check("补一条圈外申请 2->3（指向圈内场次）", status in (200, 302), str(status))

    b = board()
    cyc = get_cycle(b, [1, 3, 5])
    token = cyc["token"]  # 圈外申请不进 token，但按“刚列出”重新取
    page_check = call("GET", "/swaps")[1]
    check("换班页列出确认按钮与谁接哪场",
          'data-testid="confirm-cycle-1-3-5"' in page_check
          and 'data-testid="assignment-1-to-3"' in page_check
          and "张裁" in page_check)

    status, text = call("POST", "/api/swaps/confirm",
                        body={"nodes": cyc["nodes"], "token": token})
    js = json.loads(text) if text else {}
    check("确认三人换班 -> 200", status == 200, f"{status} {text[:200]}")
    check("一次撤下 4 条相关申请",
          js.get("result", {}).get("withdrawn_requests") == 4,
          str(js.get("result")))

    b = board()
    r = refs(b)
    check("裁判轮换正确：M1=钱裁、M3=张裁、M5=王裁",
          r.get(1) == "钱裁" and r.get(3) == "张裁" and r.get(5) == "王裁",
          str(r))
    check("圈外 M2/M4/M6 裁判不变",
          r.get(2) == "李裁" and r.get(4) == "赵裁" and r.get(6) == "孙裁", str(r))
    check("所有现行申请已撤下、圈消失",
          b["active_requests"] == [] and b["cycles"] == [])
    check("4 条申请记录均为 cycle_confirmed 已撤下（非物理删除）",
          len(b["requests"]) == 4
          and all(x["status"] == "withdrawn"
                  and x["withdraw_reason"] == "cycle_confirmed"
                  for x in b["requests"]),
          json.dumps(b["requests"], ensure_ascii=False)[:400])

    # 4) 页面列出后申请被改过 -> 旧令牌整组退回 ------------------------------
    for s, t in [(2, 4), (4, 6), (6, 2)]:
        add_req(s, t)
    b = board()
    old = get_cycle(b, [2, 4, 6])
    old_token = old["token"]

    add_req(2, 6)  # 列出后改动第 2 场申请
    status, text = call("POST", "/api/swaps/confirm",
                        body={"nodes": [2, 4, 6], "token": old_token})
    js = json.loads(text) if text else {}
    check("申请改动后用旧令牌确认 -> 409 swap_cycle_stale",
          status == 409 and js.get("code") == "swap_cycle_stale",
          f"{status} {js.get('code')}")
    check("陈旧退回不动分工（M4 仍赵裁）", refs(board()).get(4) == "赵裁")

    # 5) 换班后同裁判时间重叠 -> 整组退回 -----------------------------------
    status, _ = call("POST", "/swaps/schedule", form=schedule_form(overlap=True))
    check("改存重叠剧本赛程（王双兼 M1/M4）", status in (200, 302), str(status))
    for s, t in [(1, 3), (3, 5), (5, 1)]:
        add_req(s, t)
    b = board()
    cyc = get_cycle(b, [1, 3, 5])
    check("预检发现换班后王双 M3/M4 重叠", len(cyc["time_conflicts"]) >= 1
          and any("王双" in c["referee"] for c in cyc["time_conflicts"]),
          json.dumps(cyc["time_conflicts"], ensure_ascii=False))

    status, text = call("POST", "/api/swaps/confirm",
                        body={"nodes": [1, 3, 5], "token": cyc["token"]})
    js = json.loads(text) if text else {}
    check("时间重叠确认 -> 409 time_overlap",
          status == 409 and js.get("code") == "time_overlap",
          f"{status} {js.get('code')} {text[:200]}")
    b = board()
    check("重叠退回后原分工保留（M3 仍李裁）", refs(b).get(3) == "李裁",
          str(refs(b)))
    active_sources = {x["source_match_id"] for x in b["active_requests"]}
    check("重叠退回后本组三条申请仍在（陈旧剧本的申请也原样保留）",
          {1, 3, 5}.issubset(active_sources), str(sorted(active_sources)))

    print()
    if failures:
        print(f"❌ {len(failures)} 项失败 / {passed} 项通过：")
        for f in failures:
            print("  -", f)
        return 1
    print(f"🎉 全部 {passed} 项换班黑盒检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
