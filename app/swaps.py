"""志愿裁判换班：赛程时间/裁判安排、换班申请、成圈检测与确认。

业务流程（与需求逐条对应）：

1. 组织者先为既有六场小组赛填写当天起止时间与初始裁判（``save_schedule``）。
2. 按场登记/更新“本场裁判想换去的比赛”（``upsert_request``），每场至多一条
   active 申请，因此申请图是一张“每个节点出度 ≤ 1”的有向图。
3. ``find_cycles`` 找出所有能接成一圈的申请；圈上边 s -> t 表示
   “第 s 场的现任裁判去接第 t 场”，页面据此列出谁接哪场。
4. ``confirm_cycle`` 在一个立即事务里依次核对：
     a. 组内申请自页面列出后没有被改过（边 + version 摘要 token）；
     b. 组内场次没有任何一场已经录了比分；
     c. 按换班后分工，六场中不存在同一裁判两场时间重叠。
   任一不满足都抛 :class:`SwapConfirmError`，事务回滚，原分工/申请不变。
5. 通过后在同一事务里一起更新各场裁判，并撤下所有以圈中场次为换出或换入
   对象的 active 申请。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from typing import Any, Iterable

from .services import now_iso

HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# 确认失败的机器可读代码 -> 默认中文说明
CONFIRM_MESSAGES = {
    "swap_cycle_stale": "这组申请自页面列出后已经被改动，请刷新页面后按最新申请重新确认。",
    "group_has_score": "这一组里已有场次录入了比分，不能再换裁判；整组已退回，原分工不变。",
    "time_overlap": "按换班后的分工，同一名裁判会有两场时间重叠的比赛；整组已退回，原分工不变。",
    "schedule_incomplete": "六场比赛的起止时间或裁判尚未填写完整，无法核对换班后的时间冲突；整组已退回。",
}


class SwapValidation(ValueError):
    """赛程/申请参数本身不合法（对应 HTTP 400）。"""


class SwapConfirmError(Exception):
    """确认成圈时业务核对未通过（对应 HTTP 409，整组退回）。"""

    def __init__(self, code: str, message: str | None = None, *, detail: Any = None):
        self.code = code
        self.detail = detail
        super().__init__(message or CONFIRM_MESSAGES.get(code, code))


# --------------------------------------------------------------------------- #
# 时间工具
# --------------------------------------------------------------------------- #

def parse_hhmm(raw: Any) -> int:
    """'HH:MM' -> 当天分钟数；非法/空白抛 :class:`SwapValidation`。"""
    if raw is None:
        raise SwapValidation("时间不能为空，格式应为 HH:MM。")
    s = str(raw).strip()
    m = HHMM_RE.match(s)
    if not m:
        raise SwapValidation(f"时间 {s!r} 格式不正确，应为 24 小时制 HH:MM。")
    return int(m.group(1)) * 60 + int(m.group(2))


def intervals_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """半开区间相交判定；10:00-11:00 与 11:00-12:00 端点相接不算重叠。"""
    return start_a < end_b and start_b < end_a


# --------------------------------------------------------------------------- #
# 查询 / 看板组装
# --------------------------------------------------------------------------- #

def list_match_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT gm.id AS match_id, gm.group_name,
               gm.player1_id, gm.player2_id, gm.score1, gm.score2,
               p1.name AS player1_name, p1.draw_no AS player1_draw,
               p2.name AS player2_name, p2.draw_no AS player2_draw,
               gs.start_time, gs.end_time, gs.referee,
               gs.updated_at AS schedule_updated_at
          FROM group_matches gm
          JOIN players p1 ON p1.id = gm.player1_id
          JOIN players p2 ON p2.id = gm.player2_id
          LEFT JOIN group_schedule gs ON gs.group_match_id = gm.id
         ORDER BY gm.id
        """
    ).fetchall()


def list_swap_requests(
    conn: sqlite3.Connection, *, active_only: bool = False
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM swap_requests"
    if active_only:
        sql += " WHERE status='active'"
    sql += " ORDER BY id DESC"
    return conn.execute(sql).fetchall()


def _is_scored(row: sqlite3.Row | dict) -> bool:
    return row["score1"] is not None or row["score2"] is not None


def find_cycles(edges: dict[int, int]) -> list[list[int]]:
    """从 source->target 的出度 ≤1 有向图中找出全部有向圈。

    返回每个圈的规范顺序：按边的方向排列，并把最小 id 旋转到第一位，
    例如边 3->5, 5->1, 1->3 统一返回 ``[1, 3, 5]``（1->3->5->1）。
    自环（s->s）不视为换班圈（登记入口也会拒绝自指申请）。
    """
    cycles: list[list[int]] = []
    seen: set[tuple[int, ...]] = set()

    for start in edges:
        pos: dict[int, int] = {}
        path: list[int] = []
        node: int | None = start

        while node is not None and node in edges and node not in pos:
            pos[node] = len(path)
            path.append(node)
            node = edges.get(node)

        if node is None or node not in pos:
            continue

        raw = path[pos[node]:]
        if len(raw) < 2:  # 自环不算换班
            continue

        pivot = min(range(len(raw)), key=lambda i: raw[i])
        ordered = raw[pivot:] + raw[:pivot]
        key = tuple(ordered)
        if key not in seen:
            seen.add(key)
            cycles.append(ordered)

    cycles.sort(key=lambda c: (len(c), c))
    return cycles


def compute_cycle_token(conn: sqlite3.Connection, nodes: Iterable[int]) -> str:
    """对圈组当前的 active 申请行做摘要；申请 id/边/version 任一变化都会变。"""
    nodes = list(nodes)
    if not nodes:
        return ""
    ph = ",".join("?" for _ in nodes)
    rows = conn.execute(
        f"""SELECT id, source_match_id, target_match_id, version
              FROM swap_requests
             WHERE status='active' AND source_match_id IN ({ph})
             ORDER BY source_match_id""",
        nodes,
    ).fetchall()
    material = "|".join(
        f"{r['id']}:{r['source_match_id']}>{r['target_match_id']}@v{r['version']}"
        for r in rows
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]


def _find_time_conflicts(
    match_by_id: dict[int, sqlite3.Row],
    referee_of_match: dict[int, str],
) -> list[dict]:
    """按给定分工（match_id -> 裁判名）检查所有六场的同裁判重叠。"""
    by_ref: dict[str, list[dict]] = defaultdict(list)
    for mid, referee in referee_of_match.items():
        name = (referee or "").strip()
        row = match_by_id.get(mid)
        if not name or row is None:
            continue
        if not row["start_time"] or not row["end_time"]:
            continue
        try:
            start = parse_hhmm(row["start_time"])
            end = parse_hhmm(row["end_time"])
        except SwapValidation:
            continue
        by_ref[name].append(
            {"match_id": mid, "start": start, "end": end,
             "start_time": row["start_time"], "end_time": row["end_time"]}
        )

    conflicts: list[dict] = []
    for referee, items in by_ref.items():
        items.sort(key=lambda x: x["start"])
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if intervals_overlap(a["start"], a["end"], b["start"], b["end"]):
                    conflicts.append({
                        "referee": referee,
                        "match_a": a["match_id"],
                        "match_b": b["match_id"],
                        "time_a": f"{a['start_time']}-{a['end_time']}",
                        "time_b": f"{b['start_time']}-{b['end_time']}",
                        "message": (
                            f"裁判 {referee} 的第 {a['match_id']} 场"
                            f"（{a['start_time']}-{a['end_time']}）与第 "
                            f"{b['match_id']} 场（{b['start_time']}-{b['end_time']}）"
                            "时间重叠"
                        ),
                    })
    conflicts.sort(key=lambda c: (c["referee"], c["match_a"], c["match_b"]))
    return conflicts


def _cycle_view(
    conn: sqlite3.Connection,
    nodes: list[int],
    match_by_id: dict[int, sqlite3.Row],
    req_by_source: dict[int, sqlite3.Row],
) -> dict:
    k = len(nodes)
    old_ref = {mid: (match_by_id[mid]["referee"] or "").strip() for mid in nodes}

    steps = []
    post_assignment = []
    for i, src in enumerate(nodes):
        dst = nodes[(i + 1) % k]
        src_row, dst_row = match_by_id[src], match_by_id[dst]
        req = req_by_source.get(src)
        steps.append({
            "request_id": req["id"] if req else None,
            "source": src,
            "target": dst,
            "source_referee": old_ref.get(src, ""),
            "source_time": (
                f"{src_row['start_time']}-{src_row['end_time']}"
                if src_row["start_time"] and src_row["end_time"] else "时间未填"
            ),
            "target_time": (
                f"{dst_row['start_time']}-{dst_row['end_time']}"
                if dst_row["start_time"] and dst_row["end_time"] else "时间未填"
            ),
            "target_players": f"{dst_row['player1_name']} 对 {dst_row['player2_name']}",
        })
        # 第 dst 场将由第 src 场的现任裁判接手
        post_assignment.append({
            "match_id": dst,
            "referee": old_ref.get(src, ""),
            "from_match": src,
            "time": steps[-1]["target_time"],
        })

    # 预览：换班后全六场分工（圈外场次维持原裁判）
    post_ref = {
        mid: (match_by_id[mid]["referee"] or "").strip() for mid in match_by_id
    }
    for i, src in enumerate(nodes):
        post_ref[nodes[(i + 1) % k]] = old_ref[src]
    conflicts = _find_time_conflicts(match_by_id, post_ref)

    all_ids = list(match_by_id)
    missing_ids = [
        mid for mid in all_ids
        if not (match_by_id[mid]["referee"] or "").strip()
        or not match_by_id[mid]["start_time"]
        or not match_by_id[mid]["end_time"]
    ]
    scored_ids = [mid for mid in nodes if _is_scored(match_by_id[mid])]

    chain = " → ".join(f"第{mid}场" for mid in nodes) + f" → 第{nodes[0]}场"

    return {
        "nodes": nodes,
        "length": k,
        "token": compute_cycle_token(conn, nodes),
        "chain_text": chain,
        "steps": steps,
        "post_assignment": sorted(post_assignment, key=lambda x: x["match_id"]),
        "scored_match_ids": scored_ids,
        "schedule_missing_ids": missing_ids,
        "time_conflicts": conflicts,
        "looks_confirmable": not scored_ids and not conflicts and not missing_ids,
    }


def build_swap_board(conn: sqlite3.Connection) -> dict:
    rows = list_match_rows(conn)
    match_by_id = {r["match_id"]: r for r in rows}

    active = conn.execute(
        "SELECT * FROM swap_requests WHERE status='active'"
    ).fetchall()
    req_by_source = {r["source_match_id"]: r for r in active}
    edges = {r["source_match_id"]: r["target_match_id"] for r in active}

    match_dicts = []
    for r in rows:
        d = dict(r)
        req = req_by_source.get(r["match_id"])
        d["current_target"] = req["target_match_id"] if req else None
        d["current_request_id"] = req["id"] if req else None
        d["current_version"] = req["version"] if req else None
        d["scored"] = _is_scored(r)
        match_dicts.append(d)

    cycles = [
        _cycle_view(conn, nodes, match_by_id, req_by_source)
        for nodes in find_cycles(edges)
    ]

    all_requests = list_swap_requests(conn)
    schedule_complete = all(
        (r["referee"] or "").strip() and r["start_time"] and r["end_time"]
        for r in rows
    )
    pre_conflicts = _find_time_conflicts(
        match_by_id,
        {mid: (r["referee"] or "").strip() for mid, r in match_by_id.items()},
    )

    # 申请记录补上换出/换入标签，供页面审计列表使用
    label = {mid: f"第{mid}场" for mid in match_by_id}
    request_dicts = []
    for r in all_requests:
        d = dict(r)
        d["source_label"] = label.get(r["source_match_id"], f"第{r['source_match_id']}场")
        d["target_label"] = label.get(r["target_match_id"], f"第{r['target_match_id']}场")
        request_dicts.append(d)

    return {
        "matches": match_dicts,
        "active_requests": [dict(r) for r in active],
        "requests": request_dicts,
        "cycles": cycles,
        "schedule_complete": schedule_complete,
        "current_time_conflicts": pre_conflicts,
    }


# --------------------------------------------------------------------------- #
# 组织者赛程初始化
# --------------------------------------------------------------------------- #

def save_schedule(
    conn: sqlite3.Connection,
    entries: dict[int, dict[str, Any]],
    *,
    require_complete: bool = False,
) -> list[int]:
    """校验并 upsert 六场时间/裁判。

    entries: ``{group_match_id: {"start": "HH:MM", "end": ..., "referee": ...}}``
    任一 entry 存在但不完整/不合法 => 汇总错误并抛 :class:`SwapValidation`，
    数据库不变。``require_complete=True`` 时所有既有六场都必须完整填写
    （整表初始化表单使用）。
    """
    valid_ids = {r["id"] for r in conn.execute("SELECT id FROM group_matches")}
    errors: list[str] = []
    parsed: dict[int, tuple[int, int, str]] = {}

    for mid in sorted(valid_ids):
        entry = entries.get(mid)
        if entry is None:
            if require_complete:
                errors.append(f"第 {mid} 场缺少时间与裁判。")
            continue

        start_raw = entry.get("start", "")
        end_raw = entry.get("end", "")
        referee = str(entry.get("referee", "") or "").strip()
        start_blank = str(start_raw or "").strip() == ""
        end_blank = str(end_raw or "").strip() == ""

        # 整行全空：非整表模式下视为不更新；整表模式报错
        if start_blank and end_blank and not referee:
            if require_complete:
                errors.append(f"第 {mid} 场：请填写起止时间和初始裁判。")
            continue

        row_errors = []
        if not referee:
            row_errors.append("缺少裁判姓名")
        elif len(referee) > 40:
            row_errors.append("裁判姓名不能超过 40 个字")
        try:
            start_min = parse_hhmm(start_raw)
        except SwapValidation as exc:
            start_min = -1
            row_errors.append(str(exc))
        try:
            end_min = parse_hhmm(end_raw)
        except SwapValidation as exc:
            end_min = -1
            row_errors.append(str(exc))

        if start_min >= 0 and end_min >= 0 and end_min <= start_min:
            row_errors.append("结束时间必须晚于开始时间")

        if row_errors:
            errors.append(f"第 {mid} 场：" + "；".join(row_errors))
        else:
            parsed[mid] = (start_min, end_min, referee)  # type: ignore[assignment]

    for mid in entries:
        if mid not in valid_ids:
            errors.append(f"不存在的小组赛场次 id：{mid}")

    if errors:
        raise SwapValidation("；".join(errors))

    ts = now_iso()
    with conn:
        for mid, (_s, _e, referee) in parsed.items():
            start_str = str(entries[mid]["start"]).strip()
            end_str = str(entries[mid]["end"]).strip()
            exists = conn.execute(
                "SELECT 1 FROM group_schedule WHERE group_match_id=?", (mid,)
            ).fetchone()
            if exists:
                conn.execute(
                    """UPDATE group_schedule
                          SET start_time=?, end_time=?, referee=?, updated_at=?
                        WHERE group_match_id=?""",
                    (start_str, end_str, referee, ts, mid),
                )
            else:
                conn.execute(
                    """INSERT INTO group_schedule
                       (group_match_id, start_time, end_time, referee,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (mid, start_str, end_str, referee, ts, ts),
                )
    return sorted(parsed)


# --------------------------------------------------------------------------- #
# 换班申请：按场登记 / 更新 / 撤销
# --------------------------------------------------------------------------- #

def upsert_request(
    conn: sqlite3.Connection, source_match_id: int, target_match_id: int
) -> sqlite3.Row:
    valid_ids = {r["id"] for r in conn.execute("SELECT id FROM group_matches")}
    try:
        source_match_id = int(source_match_id)
        target_match_id = int(target_match_id)
    except (TypeError, ValueError):
        raise SwapValidation("换出场次与换入场次都必须是数字 id。")

    if source_match_id not in valid_ids:
        raise SwapValidation(f"换出场次 {source_match_id} 不存在。")
    if target_match_id not in valid_ids:
        raise SwapValidation(f"换入场次 {target_match_id} 不存在。")
    if source_match_id == target_match_id:
        raise SwapValidation("裁判已经在这一场，无需换去同一场比赛。")

    existing = conn.execute(
        "SELECT * FROM swap_requests WHERE source_match_id=? AND status='active'",
        (source_match_id,),
    ).fetchone()

    ts = now_iso()
    with conn:
        if existing is None:
            cur = conn.execute(
                """INSERT INTO swap_requests
                   (source_match_id, target_match_id, status, version,
                    created_at, updated_at)
                   VALUES (?, ?, 'active', 1, ?, ?)""",
                (source_match_id, target_match_id, ts, ts),
            )
            new_id = cur.lastrowid
        elif existing["target_match_id"] == target_match_id:
            # 同值重复提交不算“改过”，version 不变
            new_id = existing["id"]
        else:
            conn.execute(
                """UPDATE swap_requests
                      SET target_match_id=?, version=version+1, updated_at=?
                    WHERE id=?""",
                (target_match_id, ts, existing["id"]),
            )
            new_id = existing["id"]

    return conn.execute("SELECT * FROM swap_requests WHERE id=?", (new_id,)).fetchone()


def cancel_request(conn: sqlite3.Connection, source_match_id: int) -> bool:
    """组织者/裁判主动撤下某场的现行申请（manual）。"""
    row = conn.execute(
        "SELECT id FROM swap_requests WHERE source_match_id=? AND status='active'",
        (source_match_id,),
    ).fetchone()
    if row is None:
        return False
    ts = now_iso()
    with conn:
        conn.execute(
            """UPDATE swap_requests
                  SET status='withdrawn', withdraw_reason='manual',
                      withdrawn_at=?, updated_at=?
                WHERE id=?""",
            (ts, ts, row["id"]),
        )
    return True


# --------------------------------------------------------------------------- #
# 确认一组换班
# --------------------------------------------------------------------------- #

def _canonical_rotation(nodes: list[int]) -> list[int]:
    pivot = min(range(len(nodes)), key=lambda i: nodes[i])
    return nodes[pivot:] + nodes[:pivot]


def confirm_cycle(
    conn: sqlite3.Connection, raw_nodes: Any, token: str | None
) -> dict:
    """核对并原子确认一个换班圈；任何业务核对失败都整组退回。"""
    # normalize_nodes 需要校验 id 存在性，这里内联完整实现
    if raw_nodes is None:
        raise SwapValidation("缺少要确认的圈组场次（nodes）。")
    if isinstance(raw_nodes, str):
        parts = [p.strip() for p in raw_nodes.split(",") if p.strip()]
    elif isinstance(raw_nodes, (list, tuple)):
        parts: list[Any] = []
        for item in raw_nodes:
            if isinstance(item, str) and "," in item:
                parts.extend(p.strip() for p in item.split(",") if p.strip())
            else:
                parts.append(item)
    else:
        raise SwapValidation("nodes 必须是场次 id 列表或逗号分隔字符串。")
    try:
        nodes = [int(p) for p in parts]
    except (TypeError, ValueError):
        raise SwapValidation("圈组场次 id 必须都是整数。")
    if len(nodes) < 2:
        raise SwapValidation("能确认的换班圈至少要包含两场比赛。")
    if len(set(nodes)) != len(nodes):
        raise SwapValidation("圈组场次不能重复。")

    valid_ids = {r["id"] for r in conn.execute("SELECT id FROM group_matches")}
    if any(mid not in valid_ids for mid in nodes):
        raise SwapValidation("圈组中包含不存在的小组赛场次。")

    nodes = _canonical_rotation(nodes)
    k = len(nodes)
    id_ph = ",".join("?" for _ in nodes)
    ts = now_iso()

    # BEGIN IMMEDIATE：让“核对 -> 更新裁判 -> 撤申请”串行且原子，
    # 避免两个确认请求交叉通过核对。
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        # 连接上可能已有未提交事务；退回普通事务继续
        pass

    try:
        # ---- 核对 1：圈组申请仍是列出时的那一组（边 + version token） ----
        req_rows = conn.execute(
            f"""SELECT * FROM swap_requests
                 WHERE status='active' AND source_match_id IN ({id_ph})""",
            nodes,
        ).fetchall()
        req_by_source = {r["source_match_id"]: r for r in req_rows}

        stale = len(req_rows) != k
        if not stale:
            for i, src in enumerate(nodes):
                r = req_by_source.get(src)
                if r is None or r["target_match_id"] != nodes[(i + 1) % k]:
                    stale = True
                    break
        current_token = compute_cycle_token(conn, nodes)
        if not token or not _digest_equal(current_token, str(token)):
            stale = True
        if stale:
            raise SwapConfirmError(
                "swap_cycle_stale",
                detail={"current_token": current_token, "posted_token": token},
            )

        # ---- 取六场安排，后续核对/更新都基于同一快照 ----
        match_rows = list_match_rows(conn)
        match_by_id = {r["match_id"]: r for r in match_rows}

        # ---- 核对 2：组内场次已有比分 -> 整组退回 ----
        scored_ids = [mid for mid in nodes if _is_scored(match_by_id[mid])]
        if scored_ids:
            raise SwapConfirmError(
                "group_has_score",
                f"第 {('、'.join(str(i) for i in scored_ids))} 场已经录入了比分，"
                "不能再换裁判；整组退回，原分工不变。",
                detail={"scored_match_ids": scored_ids},
            )

        # ---- 核对 3a：六场时间/裁判必须完整，否则无法核对 ----
        missing_ids = [
            mid for mid in sorted(valid_ids)
            if not (match_by_id[mid]["referee"] or "").strip()
            or not match_by_id[mid]["start_time"]
            or not match_by_id[mid]["end_time"]
        ]
        if missing_ids:
            raise SwapConfirmError(
                "schedule_incomplete",
                "第 " + "、".join(str(i) for i in missing_ids)
                + " 场的起止时间或裁判未填写完整，无法核对时间冲突；整组退回。",
                detail={"missing_match_ids": missing_ids},
            )

        # ---- 核对 3b：换班后全六场同裁判时间重叠 ----
        old_ref = {mid: (match_by_id[mid]["referee"] or "").strip()
                   for mid in valid_ids}
        post_ref = dict(old_ref)
        for i, src in enumerate(nodes):
            post_ref[nodes[(i + 1) % k]] = old_ref[src]

        conflicts = _find_time_conflicts(match_by_id, post_ref)
        if conflicts:
            raise SwapConfirmError(
                "time_overlap",
                "；".join(c["message"] for c in conflicts)
                + "。整组退回，原分工不变。",
                detail={"conflicts": conflicts},
            )

        # ---- 全部通过：一起更新各场裁判（读旧值、统一写新值） ----
        updated_assignment = []
        for i, src in enumerate(nodes):
            dst = nodes[(i + 1) % k]
            referee = old_ref[src]
            conn.execute(
                "UPDATE group_schedule SET referee=?, updated_at=?"
                " WHERE group_match_id=?",
                (referee, ts, dst),
            )
            updated_assignment.append(
                {"match_id": dst, "referee": referee, "from_match": src}
            )

        # ---- 撤下所有以这些场次为换出或换入对象的 active 申请 ----
        cur = conn.execute(
            f"""UPDATE swap_requests
                   SET status='withdrawn', withdraw_reason='cycle_confirmed',
                       withdrawn_at=?, updated_at=?
                 WHERE status='active'
                   AND (source_match_id IN ({id_ph})
                        OR target_match_id IN ({id_ph}))""",
            [ts, ts, *nodes, *nodes],
        )
        withdrawn_count = cur.rowcount

        conn.commit()
    except SwapConfirmError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise

    return {
        "nodes": nodes,
        "assignment": sorted(updated_assignment, key=lambda x: x["match_id"]),
        "withdrawn_requests": withdrawn_count,
        "token": current_token,
    }


def _digest_equal(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a or "", b or "")
