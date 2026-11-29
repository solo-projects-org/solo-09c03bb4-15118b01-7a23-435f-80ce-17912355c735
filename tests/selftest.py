#!/usr/bin/env python3
"""交付前自测：对照需求逐项验证。运行：python3 tests/selftest.py"""
import os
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
        svc.import_csvs(conn, prows, irows)
        conn.execute("COMMIT")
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
ok("重导已检区间后全量重算：F001 倒卷段变为全检")

import_ok(conn, [], [("P1002", 1000, 8000)])  # 还原样例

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

conn.close()
conn3.close()
print(f"\n全部 {CHECKS} 项自测通过")
