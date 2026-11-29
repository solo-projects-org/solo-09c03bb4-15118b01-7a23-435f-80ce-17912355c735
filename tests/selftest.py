#!/usr/bin/env python3
"""交付前自测：对照需求逐项验证。运行：python3 tests/selftest.py"""
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import db as dbmod          # noqa: E402
from app import services as svc      # noqa: E402

CHECKS = 0


def ok(name):
    global CHECKS
    CHECKS += 1
    print(f"ok {CHECKS:2d} - {name}")


def fresh_conn():
    path = os.path.join(tempfile.mkdtemp(prefix="foiltest-"), "t.db")
    dbmod.init_db(path)
    return dbmod.connect(path)


def seg(st, ref, s, e, rev=0):
    return dict(source_type=st, source_ref=ref, start_raw=str(s), end_raw=str(e), reversed=rev)


def commit_ok(conn, roll_id, segs):
    conn.execute("BEGIN IMMEDIATE")
    try:
        r = svc.commit_order(conn, roll_id, segs)
        conn.execute("COMMIT")
        return r
    except Exception:
        conn.execute("ROLLBACK")
        raise


def commit_err(conn, roll_id, segs):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.commit_order(conn, roll_id, segs)
    except svc.OrderRejected as ex:
        conn.execute("ROLLBACK")
        return ex.errors
    conn.execute("ROLLBACK")
    raise AssertionError(f"应整单退回却成功了：{roll_id}")


def import_ok(conn, prows, irows):
    conn.execute("BEGIN IMMEDIATE")
    try:
        summary = svc.import_csvs(conn, prows, irows)
        conn.execute("COMMIT")
        return summary
    except Exception:
        conn.execute("ROLLBACK")
        raise


def import_err(conn, prows, irows):
    conn.execute("BEGIN IMMEDIATE")
    try:
        svc.import_csvs(conn, prows, irows)
    except svc.ImportRejected as ex:
        conn.execute("ROLLBACK")
        return ex.errors
    conn.execute("ROLLBACK")
    raise AssertionError("应整批退回却成功了")


def query(conn, rid, a, b):
    conn.execute("BEGIN")
    try:
        r = svc.query_uninspected(conn, rid, a, b)
        conn.execute("COMMIT")
        return r
    except Exception:
        conn.execute("ROLLBACK")
        raise


def cov_rows(conn, rid):
    return [tuple(r) for r in conn.execute(
        "SELECT start_mm, end_mm, parent_roll_id, parent_start_mm, parent_end_mm, orientation "
        "FROM coverage WHERE roll_id = ? ORDER BY start_mm", (rid,)).fetchall()]


def all_coverage(conn):
    return {r["roll_id"]: cov_rows(conn, r["roll_id"]) for r in conn.execute(
        "SELECT roll_id FROM splice_orders ORDER BY roll_id")}


def full_rebuild_reference(conn):
    """对照实现：清空全部覆盖，按拓扑序用原有算法全量重算。"""
    conn.execute("DELETE FROM coverage")
    svc.recompute_all_coverage(conn)
    return all_coverage(conn)


def pending_ids(conn):
    return [r["roll_id"] for r in conn.execute(
        "SELECT roll_id FROM pending_coverage ORDER BY roll_id")]


def ivtuples(result):
    return [(i["start"], i["end"], i["parent"], i["pstart"], i["pend"])
            for i in result["intervals"]]


SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "samples")

# ---------------------------------------------------------------- CSV 解析
rows, errs = svc.parse_parent_rolls_csv("roll_id,length_mm\nP1,1000\nP2, 2000\n")
assert rows == [("P1", 1000), ("P2", 2000)] and not errs
ok("母卷 CSV 正常解析（含空白容忍）")

_, errs = svc.parse_parent_rolls_csv("id,len\nP1,1000\n")
assert errs
ok("母卷 CSV 表头错误被拒")

_, errs = svc.parse_parent_rolls_csv("roll_id,length_mm\nP1,abc\nP2,100\nP2,200\nP3,-5\n")
assert len(errs) == 3
ok("母卷 CSV 非整数/重复/非正长度均被拒")

rows, errs = svc.parse_inspections_csv("roll_id,start_mm,end_mm\nP1,0,500\n")
assert rows == [("P1", 0, 500)] and not errs
_, errs = svc.parse_inspections_csv("roll_id,start_mm,end_mm\nP1,500,500\nP1,-1,5\n")
assert len(errs) == 2
ok("已检区间 CSV 解析与区间合法性校验")

# ---------------------------------------------------------------- 主场景
conn = fresh_conn()
with open(os.path.join(SAMPLES, "parent_rolls.csv"), encoding="utf-8-sig") as f:
    prows, perr = svc.parse_parent_rolls_csv(f.read())
with open(os.path.join(SAMPLES, "inspections.csv"), encoding="utf-8-sig") as f:
    irows, ierr = svc.parse_inspections_csv(f.read())
assert not perr and not ierr
import_ok(conn, prows, irows)
n = conn.execute("SELECT COUNT(*) c FROM parent_rolls").fetchone()["c"]
assert n == 3
ok("样例 CSV 导入：3 卷母卷入库")

r = commit_ok(conn, "F001", [seg("parent", "P1001", 4000, 9000),
                             seg("parent", "P1002", 0, 4000, rev=1)])
assert r["version"] == 1 and r["total_length_mm"] == 9000
assert cov_rows(conn, "F001") == [
    (1000, 3000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
ok("F001 建单：总长 9000，倒卷段未检区间映射正确（含方向位）")

r = commit_ok(conn, "F002", [seg("roll", "F001", 1000, 5000),
                             seg("parent", "P1003", 2000, 6000)])
assert r["total_length_mm"] == 8000
assert cov_rows(conn, "F002") == [
    (0, 2000, "P1001", 5000, 7000, 0),
    (5000, 8000, "P1003", 3000, 6000, 0),
]
ok("F002 引用已接成的 F001：经中间卷追溯到母卷区间")

res = query(conn, "F002", 0, 8000)
assert ivtuples(res) == [(0, 2000, "P1001", 5000, 7000),
                         (5000, 8000, "P1003", 3000, 6000)]
ok("整卷查询：未检区间 + 母卷号 + 母卷区间")

res = query(conn, "F002", 1500, 6000)
assert ivtuples(res) == [(1500, 2000, "P1001", 6500, 7000),
                         (5000, 6000, "P1003", 3000, 4000)]
ok("短段查询：按 [1500,6000) 裁剪，母卷区间同步换算")

res = query(conn, "F001", 8500, 9000)
assert ivtuples(res) == [(8500, 9000, "P1002", 0, 500)]
ok("倒卷段查询：成品卷 [8500,9000) 对应母卷反向区间 [0,500)")

# 双重倒卷复合：R1 倒接 P1002，R2 再倒接 R1
commit_ok(conn, "R1", [seg("parent", "P1002", 0, 2000, rev=1)])
commit_ok(conn, "R2", [seg("roll", "R1", 0, 2000, rev=1)])
assert cov_rows(conn, "R2") == [(0, 1000, "P1002", 0, 1000, 0)]
ok("双重倒卷：方向位异或复合，区间映射还原为同向")

# ---------------------------------------------------------------- 整单退回
errs = commit_err(conn, "F001", [seg("roll", "F001", 0, 100)])
assert any("循环" in e for e in errs)
ok("自引用 → 循环引用整单退回")

errs = commit_err(conn, "F001", [seg("roll", "F002", 0, 100)])
assert any("循环" in e for e in errs)
ok("间接循环（F001←F002←F001）整单退回")

errs = commit_err(conn, "F003", [seg("parent", "P1001", 0, 99999)])
assert any("越界" in e for e in errs)
ok("母卷裁段越界整单退回")

errs = commit_err(conn, "F003", [seg("roll", "F001", 0, 99999)])
assert any("越界" in e for e in errs)
ok("引用成品卷裁段越界整单退回")

errs = commit_err(conn, "F003", [seg("parent", "NOPE", 0, 100),
                                 seg("roll", "ALSO_NOPE", 0, 100)])
assert len(errs) == 2
ok("来源不存在的裁段整单退回（错误逐段列出）")

errs = commit_err(conn, "F003", [])
assert errs
ok("空接卷单退回")

errs = commit_err(conn, "F003", [seg("parent", "P1001", 500, 500)])
assert errs
ok("起点≥终点退回")

assert cov_rows(conn, "F001") == [
    (1000, 3000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
assert query(conn, "F001", 0, 9000)["order"]["version"] == 1
ok("多次退回后 F001 数据与查询结果保持原样（查询沿用原数据）")

# ---------------------------------------------------------------- 更正与下游跳过
r = commit_ok(conn, "F001", [seg("parent", "P1001", 3000, 8000),
                             seg("parent", "P1002", 0, 4000, rev=1)])
assert r["version"] == 2
assert cov_rows(conn, "F001") == [
    (2000, 4000, "P1001", 5000, 7000, 0),
    (8000, 9000, "P1002", 0, 1000, 1),
]
ok("整张更正 F001：版本升至 v2，新覆盖立即生效")

res = query(conn, "F001", 0, 9000)
assert ivtuples(res) == [(2000, 4000, "P1001", 5000, 7000),
                         (8000, 9000, "P1002", 0, 1000)]
ok("更正后查询立即按新单供数")

res = query(conn, "F002", 0, 8000)
assert ivtuples(res) == [(0, 2000, "P1001", 5000, 7000),
                         (5000, 8000, "P1003", 3000, 6000)]
ok("下游卷 F002 覆盖未重算（按需求跳过），仍为其提交时快照")

# ---------------------------------------------------------------- 导入守卫
errs = import_err(conn, [("P1001", 100)], [])
assert any("越界" in e for e in errs)
length = conn.execute("SELECT length_mm FROM parent_rolls WHERE roll_id='P1001'").fetchone()[0]
assert length == 12000
ok("导入使已提交裁段越界 → 整批退回，原长度不变")

before = conn.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"]
errs = import_err(conn, [], [("P1002", 0, 99999)])
after = conn.execute("SELECT COUNT(*) c FROM inspected_intervals").fetchone()["c"]
assert errs and before == after
ok("已检区间超出卷长 → 整批退回，原数据不变")

import_ok(conn, [], [("P1002", 0, 8000)])
res = query(conn, "F001", 8000, 9000)
assert ivtuples(res) == []
ok("重导已检区间后重算：F001 倒卷段变为全检")

import_ok(conn, [], [("P1002", 1000, 8000)])  # 还原样例
assert query(conn, "F001", 8000, 9000)["intervals"]
ok("再次重导还原：F001 倒卷段未检区间恢复")

# ---------------------------------------------------------------- 查询快照隔离
conn2 = dbmod.connect(conn.execute("PRAGMA database_list").fetchone()[2])
conn.execute("BEGIN")
snap1 = svc.query_uninspected(conn, "F001", 0, 9000)
commit_ok(conn2, "F001", [seg("parent", "P1001", 0, 5000)])  # v3，全检无未检
snap2 = svc.query_uninspected(conn, "F001", 0, 9000)
assert ivtuples(snap1) == ivtuples(snap2) and snap2["order"]["version"] == 2
conn.execute("COMMIT")
ok("一次查询（读事务）内不受并发改单影响：同一已提交状态")

res = query(conn, "F001", 0, 5000)
assert res["order"]["version"] == 3 and res["intervals"] == []
ok("新事务立即看到 v3 新单数据（更正成功后立即供数）")
conn2.close()

# ---------------------------------------------------------------- 查询校验
try:
    query(conn, "NOPE", 0, 1)
    raise AssertionError("应报卷不存在")
except svc.QueryError:
    ok("查询不存在的成品卷报错")

try:
    query(conn, "F001", 0, 99999)
    raise AssertionError("应报范围越界")
except svc.QueryError:
    ok("查询范围超出卷长报错")

# ---------------------------------------------------------------- 样例幂等
conn3 = fresh_conn()
conn3.execute("BEGIN IMMEDIATE")
msgs1 = svc.load_sample(conn3, SAMPLES)
conn3.execute("COMMIT")
conn3.execute("BEGIN IMMEDIATE")
msgs2 = svc.load_sample(conn3, SAMPLES)
conn3.execute("COMMIT")
v = conn3.execute("SELECT version FROM splice_orders WHERE roll_id='F001'").fetchone()[0]
assert v == 1 and any("跳过" in m for m in msgs2)
assert cov_rows(conn3, "F002") == [
    (0, 2000, "P1001", 5000, 7000, 0),
    (5000, 8000, "P1003", 3000, 6000, 0),
]
ok("load_sample 幂等：重复载入不覆盖已有接卷单")

# ================================================================ 增量导入
# 独立环境：样例母卷/已检区间 + F001(含倒卷) + F002(引用 F001) + F003(引用 F002)
conn4 = fresh_conn()
import_ok(conn4, prows, irows)
commit_ok(conn4, "F001", [seg("parent", "P1001", 4000, 9000),
                          seg("parent", "P1002", 0, 4000, rev=1)])
commit_ok(conn4, "F002", [seg("roll", "F001", 1000, 5000),
                          seg("parent", "P1003", 2000, 6000)])
commit_ok(conn4, "F003", [seg("roll", "F002", 0, 3000)])

# ---- 拆分/合并后覆盖相同 → 不重算
r = import_ok(conn4, [], [("P1001", 0, 3000), ("P1001", 3000, 5000),
                          ("P1001", 7000, 12000)])
assert r["recomputed"] == [] and r["changed_parents"] == []
assert pending_ids(conn4) == []
ok("已检区间拆分后覆盖相同：归一化比较，不重算任何卷")

r = import_ok(conn4, [], [("P1001", 0, 5000), ("P1001", 7000, 12000)])
assert r["recomputed"] == []
ok("重传同一份文件：未重算任何卷，也不报变化")

# ---- 只有裁段取到的区间变化才重算
# 在 P1001 的 [0,4000) 里挖掉 [2000,3000)：F001 裁段 [4000,9000) 取不到，不重算。
r = import_ok(conn4, [], [("P1001", 0, 2000), ("P1001", 3000, 5000),
                          ("P1001", 7000, 12000)])
assert r["changed_parents"] == ["P1001"] and r["recomputed"] == []
ok("已检区间变化但不在任何裁段取料范围内：不重算")

# P1001 的 [5000,5500) 被 F001 取到：F001 及其下游 F002/F003 重算。
r = import_ok(conn4, [], [("P1001", 0, 5500), ("P1001", 7000, 12000)])
assert r["recomputed"] == ["F001", "F002", "F003"], r
res = query(conn4, "F003", 0, 3000)
assert ivtuples(res) == [(500, 2000, "P1001", 5500, 7000)]
ok("裁段取到的未检区间变化：按依赖闭包重算本卷与全部下游，查询结果正确")

# ---- 倒卷按实际取料位置判断
# 先还原 P1001（会使 F001/F002/F003 各重算一次）。
r = import_ok(conn4, [], [("P1001", 0, 5000), ("P1001", 7000, 12000)])
assert r["recomputed"] == ["F001", "F002", "F003"], r
# F001 第二段是 P1002[0,4000) 倒卷，实际取料范围仍是母卷 [0,4000)；
# 把 P1002 的 [4000,5000) 改为未检，不在取料范围内 → 不重算。
r = import_ok(conn4, [], [("P1002", 1000, 4000), ("P1002", 5000, 8000)])
assert r["changed_parents"] == ["P1002"] and r["recomputed"] == []
ok("倒卷段：变化区间不在实际取料范围内时不重算")

# 改 P1002 的 [500,1500)（倒卷段取到了）→ F001 重算。
# F002 只取 F001[1000,5000)，落在 F001 的 [1500,3000) 未检段内，母卷出处未变，
# 故 F002 的实际取料未变，其快照无需改写（下游按内容比对，不误算）。
r = import_ok(conn4, [], [("P1002", 0, 500), ("P1002", 1500, 8000)])
assert r["recomputed"] == ["F001"], r
assert cov_rows(conn4, "F001") == [
    (1000, 3000, "P1001", 5000, 7000, 0),
    (7500, 8500, "P1002", 500, 1500, 1),
]
res = query(conn4, "F001", 7500, 8500)
assert ivtuples(res) == [(7500, 8500, "P1002", 500, 1500)]
ok("倒卷段取料范围内的已检变化：按反向换算正确重算")

# 还原 P1002
import_ok(conn4, [], [("P1002", 1000, 8000)])
assert query(conn4, "F001", 8500, 9000)["intervals"][0]["parent"] == "P1002"

# ---- 多级接卷：只重算实际受影响的层级
# F003 只取 F002[0,3000)；F002 未检 [0,2000) 来自 F001 的 [1000,3000)，
# 即 F001 的 [1000,3000) → 母卷 P1001[5000,7000)。改 P1001 的 [7000,...) 不影响。
r = import_ok(conn4, [], [("P1001", 0, 5000), ("P1001", 7000, 11800)])
assert r["recomputed"] == []
ok("多级接卷：改动未被任何裁段取到的母卷区间，整条链都不重算")

# ---- 接卷单更正后，下游仍是旧快照；下次成功导入补齐（即使重传同一文件）
import_ok(conn4, [], [("P1001", 0, 5000), ("P1001", 7000, 12000),
                      ("P1002", 1000, 8000), ("P1003", 0, 3000)])
assert pending_ids(conn4) == []
commit_ok(conn4, "F001", [seg("parent", "P1001", 3000, 8000),
                          seg("parent", "P1002", 0, 4000, rev=1)])
assert pending_ids(conn4) == ["F002", "F003"]
assert query(conn4, "F002", 0, 3000)["intervals"][0]["start"] == 0  # 旧快照仍在
ok("更正 F001 后：下游 F002/F003 标记待刷新，查询仍按旧快照")

# 重传同一份（内容完全相同的）CSV：F001 的出处/取料未变、F002 待刷新必须补齐。
r = import_ok(conn4, prows, irows)
assert r["recomputed"] == ["F002", "F003"], r
assert pending_ids(conn4) == []
res = query(conn4, "F002", 0, 3000)
assert ivtuples(res) == [(1000, 3000, "P1001", 5000, 7000)]
ok("重传同一份 CSV：补齐待刷新下游 F002 及其下游 F003，快照更新")

# ---- 导入失败：原数据、覆盖、待刷新标记都不动
commit_ok(conn4, "F001", [seg("parent", "P1001", 4000, 9000),
                          seg("parent", "P1002", 0, 4000, rev=1)])
pending_before = pending_ids(conn4)
cov_before = all_coverage(conn4)
pot_before = conn4.execute("SELECT id FROM inspected_intervals ORDER BY id").fetchall()
errs = import_err(conn4, [], [("P1002", 0, 99999)])
assert errs
assert pending_ids(conn4) == pending_before
assert all_coverage(conn4) == cov_before
assert conn4.execute("SELECT id FROM inspected_intervals ORDER BY id").fetchall() == pot_before
ok("导入失败整批回滚：原始数据、覆盖、待刷新标记全部保持")

r = import_ok(conn4, [], [])
assert r["recomputed"] == ["F002", "F003"] and pending_ids(conn4) == []
ok("失败后的下一次成功导入仍会补上待刷新的改单影响")

# ---- 全量重算对照：增量结果与“清空重算”逐行一致（含倒卷/多级引用）
conn4.execute("BEGIN IMMEDIATE")
svc.import_csvs(conn4, prows, irows)
conn4.execute("COMMIT")
random.seed(7)
parents = ["P1001", "P1002", "P1003"]
lengths = {"P1001": 12000, "P1002": 8000, "P1003": 6000}


def query_sample(conn):
    out = {}
    for rid, total in conn.execute(
            "SELECT roll_id, total_length_mm FROM splice_orders ORDER BY roll_id"):
        for a, b in [(0, total), (0, min(total, 1000)),
                     (max(total - 1000, 0), total)]:
            out[(rid, a, b)] = ivtuples(query(conn, rid, a, b))
    return out


for step in range(25):
    import_ok(conn4, [], [])  # 先清空待刷新队列之外的噪声
    insp = []
    for p in random.sample(parents, k=random.randint(1, 3)):
        cuts = sorted(random.sample(range(0, lengths[p] + 1), 4))
        for a, b in zip(cuts[::2], cuts[1::2]):
            if a < b and random.random() < 0.8:
                insp.append((p, a, b))
    if step % 3 == 0:
        # 偶发更正上游卷，制造待刷新下游
        commit_ok(conn4, "F001", [seg("parent", "P1001", 4000, 9000),
                                  seg("parent", "P1002", 0, 4000, rev=1)])
    r = import_ok(conn4, [], insp)
    incremental_cov = all_coverage(conn4)
    incremental_q = query_sample(conn4)
    reference_cov = full_rebuild_reference(conn4)
    reference_q = query_sample(conn4)
    assert incremental_cov == reference_cov, (step, incremental_cov, reference_cov)
    assert incremental_q == reference_q, (step, incremental_q, reference_q)
    # 还原增量状态，继续下一轮
    conn4.execute("BEGIN IMMEDIATE")
    svc.import_csvs(conn4, [], insp)
    conn4.execute("COMMIT")
ok("随机 25 轮导入：增量覆盖与全量重建逐行一致，未检查询结果也一致")

# ---- 旧 SQLite 库升级：首次导入全量重建一次
legacy_path = os.path.join(tempfile.mkdtemp(prefix="foiltest-legacy-"), "old.db")
lconn = dbmod.connect(legacy_path)
lconn.execute("PRAGMA journal_mode = WAL")
lconn.executescript("""
CREATE TABLE parent_rolls (roll_id TEXT PRIMARY KEY, length_mm INTEGER NOT NULL);
CREATE TABLE inspected_intervals (id INTEGER PRIMARY KEY AUTOINCREMENT,
  roll_id TEXT NOT NULL REFERENCES parent_rolls(roll_id) ON DELETE CASCADE,
  start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL);
CREATE TABLE splice_orders (roll_id TEXT PRIMARY KEY, version INTEGER NOT NULL,
  total_length_mm INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE segments (id INTEGER PRIMARY KEY AUTOINCREMENT,
  roll_id TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
  seq INTEGER NOT NULL, source_type TEXT NOT NULL, source_ref TEXT NOT NULL,
  start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL, reversed INTEGER NOT NULL DEFAULT 0,
  UNIQUE (roll_id, seq));
CREATE TABLE coverage (id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id TEXT NOT NULL,
  start_mm INTEGER NOT NULL, end_mm INTEGER NOT NULL, parent_roll_id TEXT NOT NULL,
  parent_start_mm INTEGER NOT NULL, parent_end_mm INTEGER NOT NULL,
  orientation INTEGER NOT NULL DEFAULT 0);
INSERT INTO parent_rolls VALUES ('P1001', 12000), ('P1002', 8000);
INSERT INTO inspected_intervals(roll_id, start_mm, end_mm) VALUES
  ('P1001', 0, 5000), ('P1001', 7000, 12000), ('P1002', 1000, 8000);
INSERT INTO splice_orders VALUES ('X1', 1, 9000, 't', 't');
INSERT INTO segments(roll_id, seq, source_type, source_ref, start_mm, end_mm, reversed)
  VALUES ('X1', 0, 'parent', 'P1001', 4000, 9000, 0);
INSERT INTO coverage(roll_id, start_mm, end_mm, parent_roll_id,
  parent_start_mm, parent_end_mm, orientation)
  VALUES ('X1', 999, 1999, 'STALE', 1, 2, 0);  -- 故意放一条旧/错覆盖
""")
lconn.close()
dbmod.init_db(legacy_path)
lconn = dbmod.connect(legacy_path)
r = import_ok(lconn, [], [])
assert r["full_rebuild"] and r["recomputed"] == ["X1"], r
assert cov_rows(lconn, "X1") == [(1000, 3000, "P1001", 5000, 7000, 0)]
assert lconn.execute(
    "SELECT value FROM schema_meta WHERE key='full_rebuild_done'").fetchone()[0] == "1"
r = import_ok(lconn, [], [])
assert not r["full_rebuild"] and r["recomputed"] == []
ok("旧库升级后首次导入全量重建一次（清掉错覆盖），之后恢复增量")
lconn.close()

# ---- 导入摘要落库：导入页可回看实际重算的卷号
summary = svc.load_import_summary(conn4)
assert summary["parent_count"] == 0  # 上一次导入只传了已检区间
r = import_ok(conn4, [], [("P1003", 0, 6000)])
summary = svc.load_import_summary(conn4)
assert summary["insp_count"] == 1 and "F002" in summary["recomputed"], summary
assert svc.load_import_summary(fresh_conn()) is None
ok("导入摘要落库：导入页可回看最近一次实际重算的卷号，新库为空")

conn4.close()

conn.close()
conn3.close()
print(f"\n全部 {CHECKS} 项自测通过")
