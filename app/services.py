"""核心业务：CSV 导入、接卷单提交/更正、覆盖计算、未检区间查询。

事务约定：本模块所有函数都不提交事务，由调用方（路由或测试）用
BEGIN IMMEDIATE / COMMIT / ROLLBACK 包住，保证整单原子性。
"""
import csv
import io
import os
from datetime import datetime, timezone


class OrderRejected(Exception):
    """接卷单校验失败：整单退回，调用方应回滚，查询沿用原数据。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class ImportRejected(Exception):
    """CSV 导入校验失败：整批退回。"""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


class QueryError(Exception):
    pass


# ---------------------------------------------------------------- CSV 解析

def parse_parent_rolls_csv(text):
    """表头 roll_id,length_mm；返回 (rows, errors)，rows 为 [(roll_id, length_mm)]。"""
    rows, errors, seen = [], [], set()
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        return [], ["母卷 CSV 为空"]
    if [h.strip().lower() for h in header] != ["roll_id", "length_mm"]:
        return [], ["母卷 CSV 表头必须是 roll_id,length_mm"]
    for ln, row in enumerate(reader, 2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != 2:
            errors.append(f"母卷 CSV 第{ln}行：应为 2 列")
            continue
        rid = row[0].strip()
        if not rid:
            errors.append(f"母卷 CSV 第{ln}行：卷号为空")
            continue
        if rid in seen:
            errors.append(f"母卷 CSV 第{ln}行：卷号 {rid} 重复")
            continue
        try:
            length = int(row[1].strip())
            if length <= 0:
                raise ValueError
        except ValueError:
            errors.append(f"母卷 CSV 第{ln}行：长度必须是正整数毫米")
            continue
        seen.add(rid)
        rows.append((rid, length))
    return rows, errors


def parse_inspections_csv(text):
    """表头 roll_id,start_mm,end_mm；返回 (rows, errors)，rows 为 [(roll_id, s, e)]。"""
    rows, errors = [], []
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        return [], ["已检区间 CSV 为空"]
    if [h.strip().lower() for h in header] != ["roll_id", "start_mm", "end_mm"]:
        return [], ["已检区间 CSV 表头必须是 roll_id,start_mm,end_mm"]
    for ln, row in enumerate(reader, 2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != 3:
            errors.append(f"已检区间 CSV 第{ln}行：应为 3 列")
            continue
        rid = row[0].strip()
        if not rid:
            errors.append(f"已检区间 CSV 第{ln}行：卷号为空")
            continue
        try:
            s, e = int(row[1].strip()), int(row[2].strip())
        except ValueError:
            errors.append(f"已检区间 CSV 第{ln}行：起止必须是整数毫米")
            continue
        if not (0 <= s < e):
            errors.append(f"已检区间 CSV 第{ln}行：区间 [{s},{e}) 不合法（需 0≤起点<终点）")
            continue
        rows.append((rid, s, e))
    return rows, errors


# ---------------------------------------------------------------- CSV 导入

def import_csvs(conn, parent_rows, insp_rows):
    """母卷 upsert；已检区间按文件中出现的卷整卷替换；随后重算全部成品卷覆盖。

    若更新后的母卷长度使任何已提交裁段越界，或已检区间超出卷长，整批退回。
    """
    for rid, length in parent_rows:
        conn.execute(
            "INSERT INTO parent_rolls(roll_id, length_mm) VALUES(?, ?) "
            "ON CONFLICT(roll_id) DO UPDATE SET length_mm = excluded.length_mm",
            (rid, length),
        )

    errors = []
    bad = conn.execute(
        "SELECT s.roll_id AS roll_id, s.seq AS seq, s.source_ref AS ref, "
        "       s.end_mm AS end_mm, p.length_mm AS len "
        "FROM segments s JOIN parent_rolls p ON p.roll_id = s.source_ref "
        "WHERE s.source_type = 'parent' AND s.end_mm > p.length_mm "
        "ORDER BY s.roll_id, s.seq"
    ).fetchall()
    for r in bad:
        errors.append(
            f"导入后母卷 {r['ref']} 长度 {r['len']} 小于接卷单 {r['roll_id']} "
            f"第{r['seq'] + 1}段终点 {r['end_mm']}（越界），整批导入退回"
        )

    affected, seen = [], set()
    for rid, s, e in insp_rows:
        p = conn.execute(
            "SELECT length_mm FROM parent_rolls WHERE roll_id = ?", (rid,)
        ).fetchone()
        if p is None:
            errors.append(f"已检区间引用了不存在的母卷 {rid}")
        elif e > p["length_mm"]:
            errors.append(
                f"母卷 {rid} 的已检区间 [{s},{e}) 超出卷长 {p['length_mm']}"
            )
        if rid not in seen:
            seen.add(rid)
            affected.append(rid)
    if errors:
        raise ImportRejected(errors)

    for rid in affected:
        conn.execute("DELETE FROM inspected_intervals WHERE roll_id = ?", (rid,))
    for rid, s, e in insp_rows:
        conn.execute(
            "INSERT INTO inspected_intervals(roll_id, start_mm, end_mm) VALUES(?, ?, ?)",
            (rid, s, e),
        )
    recompute_all_coverage(conn)


# ---------------------------------------------------------------- 接卷单

def commit_order(conn, roll_id, raw_segments):
    """新建或整张更正接卷单。任一裁段非法/越界或形成循环引用则整单退回。

    成功时只重算本卷覆盖，跳过引用本卷的下游卷（其覆盖保持提交时快照）。
    raw_segments: [{source_type, source_ref, start_raw, end_raw, reversed}]
    """
    errors = []
    roll_id = (roll_id or "").strip()
    if not roll_id:
        errors.append("成品卷号不能为空")
    if not raw_segments:
        errors.append("接卷单至少需要一段")

    segs = []
    for i, raw in enumerate(raw_segments, 1):
        st = (raw.get("source_type") or "").strip()
        ref = (raw.get("source_ref") or "").strip()
        rev = 1 if raw.get("reversed") else 0
        if st not in ("parent", "roll"):
            errors.append(f"第{i}段：来源类型必须是母卷或成品卷")
            continue
        if not ref:
            errors.append(f"第{i}段：来源卷号不能为空")
            continue
        try:
            s = int(str(raw.get("start_raw")).strip())
        except (TypeError, ValueError):
            errors.append(f"第{i}段：起点必须是整数毫米")
            continue
        try:
            e = int(str(raw.get("end_raw")).strip())
        except (TypeError, ValueError):
            errors.append(f"第{i}段：终点必须是整数毫米")
            continue
        if not (0 <= s < e):
            errors.append(f"第{i}段：区间 [{s},{e}) 不合法（需 0≤起点<终点）")
            continue
        segs.append(dict(seq=len(segs), source_type=st, source_ref=ref,
                         start_mm=s, end_mm=e, reversed=rev))
    if errors:
        raise OrderRejected(errors)

    for seg in segs:
        i = seg["seq"] + 1
        if seg["source_type"] == "parent":
            p = conn.execute(
                "SELECT length_mm FROM parent_rolls WHERE roll_id = ?",
                (seg["source_ref"],),
            ).fetchone()
            if p is None:
                errors.append(f"第{i}段：母卷 {seg['source_ref']} 不存在")
            elif seg["end_mm"] > p["length_mm"]:
                errors.append(
                    f"第{i}段：终点 {seg['end_mm']} 超出母卷 {seg['source_ref']} "
                    f"长度 {p['length_mm']}（越界）"
                )
        else:
            o = conn.execute(
                "SELECT total_length_mm FROM splice_orders WHERE roll_id = ?",
                (seg["source_ref"],),
            ).fetchone()
            if o is None:
                errors.append(f"第{i}段：引用的成品卷 {seg['source_ref']} 尚未接成")
            elif seg["end_mm"] > o["total_length_mm"]:
                errors.append(
                    f"第{i}段：终点 {seg['end_mm']} 超出成品卷 {seg['source_ref']} "
                    f"总长 {o['total_length_mm']}（越界）"
                )
    if errors:
        raise OrderRejected(errors)

    refs = {s["source_ref"] for s in segs if s["source_type"] == "roll"}
    if _would_create_cycle(conn, roll_id, refs):
        raise OrderRejected(
            [f"接卷单 {roll_id} 的引用关系会形成循环引用，整单退回"]
        )

    total = sum(s["end_mm"] - s["start_mm"] for s in segs)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    old = conn.execute(
        "SELECT version FROM splice_orders WHERE roll_id = ?", (roll_id,)
    ).fetchone()
    version = (old["version"] + 1) if old else 1

    conn.execute("DELETE FROM segments WHERE roll_id = ?", (roll_id,))
    conn.execute("DELETE FROM coverage WHERE roll_id = ?", (roll_id,))
    if old:
        conn.execute(
            "UPDATE splice_orders SET version = ?, total_length_mm = ?, updated_at = ? "
            "WHERE roll_id = ?",
            (version, total, now, roll_id),
        )
    else:
        conn.execute(
            "INSERT INTO splice_orders(roll_id, version, total_length_mm, created_at, updated_at) "
            "VALUES(?, 1, ?, ?, ?)",
            (roll_id, total, now, now),
        )
    for s in segs:
        conn.execute(
            "INSERT INTO segments(roll_id, seq, source_type, source_ref, start_mm, end_mm, reversed) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (roll_id, s["seq"], s["source_type"], s["source_ref"],
             s["start_mm"], s["end_mm"], s["reversed"]),
        )
    compute_coverage(conn, roll_id)
    return dict(roll_id=roll_id, version=version, total_length_mm=total)


def _would_create_cycle(conn, roll_id, new_refs):
    """以“新单替换旧单”后的图判断：从 roll_id 出发能否再回到 roll_id。"""
    graph = {}
    for row in conn.execute(
        "SELECT DISTINCT roll_id, source_ref FROM segments "
        "WHERE source_type = 'roll' AND roll_id != ?",
        (roll_id,),
    ):
        graph.setdefault(row["roll_id"], set()).add(row["source_ref"])
    graph[roll_id] = set(new_refs)
    frontier, seen = list(new_refs), set()
    while frontier:
        node = frontier.pop()
        if node == roll_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        frontier.extend(graph.get(node, ()))
    return False


# ---------------------------------------------------------------- 覆盖计算

def _uninspected_on_parent(conn, parent_id, s, e):
    """母卷 [s,e) 内未被已检区间覆盖的部分（已检区间先裁剪再合并）。"""
    rows = conn.execute(
        "SELECT start_mm, end_mm FROM inspected_intervals "
        "WHERE roll_id = ? AND start_mm < ? AND end_mm > ? ORDER BY start_mm",
        (parent_id, e, s),
    ).fetchall()
    gaps, cur = [], s
    for r in rows:
        a, b = max(r["start_mm"], s), min(r["end_mm"], e)
        if a > cur:
            gaps.append((cur, a))
        cur = max(cur, b)
    if cur < e:
        gaps.append((cur, e))
    return gaps


def _insert_coverage(conn, roll_id, fs, fe, parent_id, ps, pe, orientation):
    conn.execute(
        "INSERT INTO coverage(roll_id, start_mm, end_mm, parent_roll_id, "
        "parent_start_mm, parent_end_mm, orientation) VALUES(?, ?, ?, ?, ?, ?, ?)",
        (roll_id, fs, fe, parent_id, ps, pe, orientation),
    )


def compute_coverage(conn, roll_id):
    """重算单卷未检覆盖。引用成品卷时读取其已提交覆盖快照，不递归重算。"""
    conn.execute("DELETE FROM coverage WHERE roll_id = ?", (roll_id,))
    segs = conn.execute(
        "SELECT * FROM segments WHERE roll_id = ? ORDER BY seq", (roll_id,)
    ).fetchall()
    off = 0
    for seg in segs:
        s, e = seg["start_mm"], seg["end_mm"]
        rev = seg["reversed"]
        if seg["source_type"] == "parent":
            for u1, u2 in _uninspected_on_parent(conn, seg["source_ref"], s, e):
                if rev:
                    fs, fe = off + (e - u2), off + (e - u1)
                else:
                    fs, fe = off + (u1 - s), off + (u2 - s)
                _insert_coverage(conn, roll_id, fs, fe, seg["source_ref"], u1, u2, rev)
        else:
            rows = conn.execute(
                "SELECT * FROM coverage WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
                "ORDER BY start_mm",
                (seg["source_ref"], e, s),
            ).fetchall()
            for row in rows:
                c1, c2 = max(row["start_mm"], s), min(row["end_mm"], e)
                if c1 >= c2:
                    continue
                if row["orientation"] == 0:
                    ps = row["parent_start_mm"] + (c1 - row["start_mm"])
                    pe = row["parent_start_mm"] + (c2 - row["start_mm"])
                else:
                    ps = row["parent_end_mm"] - (c2 - row["start_mm"])
                    pe = row["parent_end_mm"] - (c1 - row["start_mm"])
                if rev:
                    fs, fe = off + (e - c2), off + (e - c1)
                else:
                    fs, fe = off + (c1 - s), off + (c2 - s)
                _insert_coverage(conn, roll_id, fs, fe, row["parent_roll_id"],
                                 ps, pe, row["orientation"] ^ rev)
        off += e - s


def _topo_order(conn):
    """按依赖先后返回全部成品卷（被引用的在前）。已提交图保证无环。"""
    all_rolls = [r["roll_id"] for r in conn.execute("SELECT roll_id FROM splice_orders")]
    roll_set = set(all_rolls)
    refs = {}
    for row in conn.execute(
        "SELECT DISTINCT roll_id, source_ref FROM segments WHERE source_type = 'roll'"
    ):
        refs.setdefault(row["roll_id"], set()).add(row["source_ref"])
    state, order = {}, []

    def visit(r):
        st = state.get(r)
        if st == 2:
            return
        if st == 1:
            raise RuntimeError(f"引用图中出现环：{r}")
        state[r] = 1
        for dep in refs.get(r, ()):
            if dep in roll_set:
                visit(dep)
        state[r] = 2
        order.append(r)

    for r in all_rolls:
        visit(r)
    return order


def recompute_all_coverage(conn):
    """CSV 导入后按拓扑序重算全部成品卷覆盖。"""
    for rid in _topo_order(conn):
        compute_coverage(conn, rid)


# ---------------------------------------------------------------- 查询

def query_uninspected(conn, roll_id, a, b):
    """列出成品卷 [a,b) 内的未检区间及对应母卷区间。

    只读取与查询范围重叠的覆盖行（只追溯用到的裁段）；调用方应在单个
    读事务内调用，使整次查询使用同一已提交状态。
    """
    order = conn.execute(
        "SELECT * FROM splice_orders WHERE roll_id = ?", (roll_id,)
    ).fetchone()
    if order is None:
        raise QueryError(f"成品卷 {roll_id} 不存在")
    total = order["total_length_mm"]
    if not (0 <= a < b <= total):
        raise QueryError(
            f"查询范围 [{a},{b}) 不合法：需 0≤起点<终点≤卷长 {total}"
        )
    rows = conn.execute(
        "SELECT * FROM coverage WHERE roll_id = ? AND start_mm < ? AND end_mm > ? "
        "ORDER BY start_mm",
        (roll_id, b, a),
    ).fetchall()
    intervals = []
    for row in rows:
        c1, c2 = max(row["start_mm"], a), min(row["end_mm"], b)
        if row["orientation"] == 0:
            ps = row["parent_start_mm"] + (c1 - row["start_mm"])
            pe = row["parent_start_mm"] + (c2 - row["start_mm"])
        else:
            ps = row["parent_end_mm"] - (c2 - row["start_mm"])
            pe = row["parent_end_mm"] - (c1 - row["start_mm"])
        intervals.append(dict(start=c1, end=c2, parent=row["parent_roll_id"],
                              pstart=ps, pend=pe))
    return dict(order=order, a=a, b=b, intervals=intervals)


# ---------------------------------------------------------------- 样例数据

SAMPLE_ORDERS = [
    ("F001", [
        dict(source_type="parent", source_ref="P1001", start_raw="4000",
             end_raw="9000", reversed=0),
        dict(source_type="parent", source_ref="P1002", start_raw="0",
             end_raw="4000", reversed=1),
    ]),
    ("F002", [
        dict(source_type="roll", source_ref="F001", start_raw="1000",
             end_raw="5000", reversed=0),
        dict(source_type="parent", source_ref="P1003", start_raw="2000",
             end_raw="6000", reversed=0),
    ]),
]


def load_sample(conn, samples_dir):
    """导入样例 CSV，并对尚不存在的样例卷建单（幂等）。返回已执行的操作说明。"""
    msgs = []
    with open(os.path.join(samples_dir, "parent_rolls.csv"), encoding="utf-8-sig") as f:
        prows, perr = parse_parent_rolls_csv(f.read())
    with open(os.path.join(samples_dir, "inspections.csv"), encoding="utf-8-sig") as f:
        irows, ierr = parse_inspections_csv(f.read())
    if perr or ierr:
        raise ImportRejected(perr + ierr)
    import_csvs(conn, prows, irows)
    msgs.append(f"已导入样例母卷 {len(prows)} 卷、已检区间 {len(irows)} 段")
    for roll_id, segs in SAMPLE_ORDERS:
        exists = conn.execute(
            "SELECT 1 FROM splice_orders WHERE roll_id = ?", (roll_id,)
        ).fetchone()
        if exists:
            msgs.append(f"成品卷 {roll_id} 已存在，跳过建单（保留现有数据）")
            continue
        commit_order(conn, roll_id, segs)
        msgs.append(f"已创建样例接卷单 {roll_id}")
    return msgs
