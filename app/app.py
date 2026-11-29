"""Flask 路由：总览、CSV 导入、接卷单录入/整张更正、未检区间查询。"""
import os

from flask import (Flask, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)

from . import db as dbmod
from . import services


def _flash_import_summary(summary):
    """导入成功后提示本次增量结果（详细列表在导入页的“上次导入结果”）。"""
    parent_count = summary.get("parent_count", 0)
    insp_count = summary.get("insp_count", 0)
    if summary["full_rebuild"]:
        flash(
            f"导入成功：母卷 {parent_count} 条、已检区间 {insp_count} 条；"
            f"旧数据库升级后首次导入，已全量重建 {len(summary['recomputed'])} 卷覆盖",
            "ok",
        )
    elif summary["recomputed"]:
        flash(
            f"导入成功：母卷 {parent_count} 条、已检区间 {insp_count} 条；"
            "本次实际重算 " + str(len(summary["recomputed"])) + " 卷："
            + "、".join(summary["recomputed"]),
            "ok",
        )
    else:
        flash(
            f"导入成功：母卷 {parent_count} 条、已检区间 {insp_count} 条；"
            "已检覆盖与母卷出处均无变化，未重算任何成品卷",
            "ok",
        )
    if summary["changed_parents"]:
        flash(
            "已检覆盖发生变化的母卷：" + "、".join(summary["changed_parents"]),
            "ok",
        )
    elif summary["recomputed"]:
        flash("母卷已检范围无变化，仅补齐了待刷新的下游卷", "ok")
    if summary["still_pending"]:
        flash(
            "仍待下次导入刷新的下游卷：" + "、".join(summary["still_pending"]),
            "err",
        )


def create_app():
    app = Flask(__name__)
    data_dir = os.environ.get("DATA_DIR", os.path.join(os.getcwd(), "data"))
    app.config["DB_PATH"] = os.path.join(data_dir, "app.db")
    app.config["SAMPLES_DIR"] = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "samples")
    )
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    dbmod.init_db(app.config["DB_PATH"])

    def get_db():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def read_txn(conn, fn):
        """单个读事务：保证一次查询使用同一已提交状态。"""
        conn.execute("BEGIN")
        try:
            out = fn()
            conn.execute("COMMIT")
            return out
        except Exception:
            conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------ 总览

    @app.route("/")
    def index():
        conn = get_db()

        def work():
            parents = conn.execute(
                "SELECT * FROM parent_rolls ORDER BY roll_id"
            ).fetchall()
            insp = {}
            for r in conn.execute(
                "SELECT * FROM inspected_intervals ORDER BY roll_id, start_mm"
            ):
                insp.setdefault(r["roll_id"], []).append((r["start_mm"], r["end_mm"]))
            orders = conn.execute(
                "SELECT o.*, (SELECT COUNT(*) FROM segments s WHERE s.roll_id = o.roll_id) AS seg_count "
                "FROM splice_orders o ORDER BY o.roll_id"
            ).fetchall()
            pending = {r["roll_id"] for r in conn.execute(
                "SELECT roll_id FROM pending_coverage"
            )}
            return parents, insp, orders, pending

        parents, insp, orders, pending = read_txn(conn, work)
        return render_template("index.html", parents=parents, insp=insp,
                               orders=orders, pending=pending)

    # ------------------------------------------------------------ CSV 导入

    @app.route("/import", methods=["GET", "POST"])
    def import_csv():
        if request.method == "GET":
            conn = get_db()
            last_import = read_txn(conn, lambda: services.load_import_summary(conn))
            return render_template("import.html", last_import=last_import)
        pf = request.files.get("parent_file")
        inf = request.files.get("insp_file")
        try:
            ptext = pf.read().decode("utf-8-sig") if pf and pf.filename else None
            itext = inf.read().decode("utf-8-sig") if inf and inf.filename else None
        except UnicodeDecodeError:
            flash("CSV 文件必须是 UTF-8 编码", "err")
            return redirect(url_for("import_csv"))
        if not ptext and not itext:
            flash("请至少选择一个 CSV 文件", "err")
            return redirect(url_for("import_csv"))
        prows, perr = services.parse_parent_rolls_csv(ptext) if ptext else ([], [])
        irows, ierr = services.parse_inspections_csv(itext) if itext else ([], [])
        if perr or ierr:
            for e in perr + ierr:
                flash(e, "err")
            flash("存在错误，整批导入已退回；现有数据、覆盖与待刷新标记均保持不变", "err")
            return redirect(url_for("import_csv"))
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            summary = services.import_csvs(conn, prows, irows)
            conn.execute("COMMIT")
        except services.ImportRejected as ex:
            conn.execute("ROLLBACK")
            for e in ex.errors:
                flash(e, "err")
            flash("存在错误，整批导入已退回；现有数据、覆盖与待刷新的改单影响保持不变，"
                  "留待下次成功导入", "err")
            return redirect(url_for("import_csv"))
        except Exception as ex:  # 数据库等异常同样整批回滚，绝不留下半截状态
            conn.execute("ROLLBACK")
            flash(f"导入失败，整批已回滚：{ex}", "err")
            return redirect(url_for("import_csv"))
        _flash_import_summary(summary)
        return redirect(url_for("import_csv"))

    @app.route("/sample", methods=["POST"])
    def load_sample():
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            msgs = services.load_sample(conn, app.config["SAMPLES_DIR"])
            conn.execute("COMMIT")
            for m in msgs:
                flash(m, "ok")
        except (services.ImportRejected, services.OrderRejected) as ex:
            conn.execute("ROLLBACK")
            for e in ex.errors:
                flash(e, "err")
        return redirect(url_for("index"))

    @app.route("/samples/<path:filename>")
    def sample_file(filename):
        return send_from_directory(app.config["SAMPLES_DIR"], filename)

    # ------------------------------------------------------------ 接卷单

    def order_form_context(conn):
        parents = conn.execute(
            "SELECT roll_id, length_mm FROM parent_rolls ORDER BY roll_id"
        ).fetchall()
        rolls = conn.execute(
            "SELECT roll_id, total_length_mm FROM splice_orders ORDER BY roll_id"
        ).fetchall()
        return parents, rolls

    def order_form(roll_id):
        conn = get_db()
        editing = roll_id is not None
        if request.method == "POST":
            target = roll_id if editing else (request.form.get("roll_id") or "").strip()
            raw = []
            for k in request.form.getlist("row_key"):
                raw.append({
                    "source_type": request.form.get(f"source_type.{k}", ""),
                    "source_ref": request.form.get(f"source_ref.{k}", ""),
                    "start_raw": request.form.get(f"start_mm.{k}", ""),
                    "end_raw": request.form.get(f"end_mm.{k}", ""),
                    "reversed": 1 if request.form.get(f"reversed.{k}") else 0,
                })
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = services.commit_order(conn, target, raw)
                conn.execute("COMMIT")
                flash(
                    f"接卷单 {result['roll_id']} 已提交（版本 {result['version']}，"
                    f"总长 {result['total_length_mm']} mm），查询立即按新单供数",
                    "ok",
                )
                return redirect(url_for("roll_detail", roll_id=result["roll_id"]))
            except services.OrderRejected as ex:
                conn.execute("ROLLBACK")
                for e in ex.errors:
                    flash(e, "err")
                flash("整单已退回，查询仍沿用原数据", "err")
                parents, rolls = read_txn(conn, lambda: order_form_context(conn))
                return render_template(
                    "order_form.html", roll_id=target, editing=editing, rows=raw,
                    parents=parents, rolls=rolls,
                ), 400

        rows = []
        if editing:
            def load():
                order = conn.execute(
                    "SELECT 1 FROM splice_orders WHERE roll_id = ?", (roll_id,)
                ).fetchone()
                if order is None:
                    return None
                return conn.execute(
                    "SELECT * FROM segments WHERE roll_id = ? ORDER BY seq", (roll_id,)
                ).fetchall()

            segs = read_txn(conn, load)
            if segs is None:
                flash(f"成品卷 {roll_id} 不存在", "err")
                return redirect(url_for("index"))
            rows = [dict(source_type=s["source_type"], source_ref=s["source_ref"],
                         start_raw=str(s["start_mm"]), end_raw=str(s["end_mm"]),
                         reversed=s["reversed"]) for s in segs]
        parents, rolls = read_txn(conn, lambda: order_form_context(conn))
        return render_template(
            "order_form.html", roll_id=roll_id, editing=editing, rows=rows,
            parents=parents, rolls=rolls,
        )

    @app.route("/orders/new", methods=["GET", "POST"])
    def new_order():
        return order_form(None)

    @app.route("/orders/<roll_id>/edit", methods=["GET", "POST"])
    def edit_order(roll_id):
        return order_form(roll_id)

    @app.route("/rolls/<roll_id>")
    def roll_detail(roll_id):
        conn = get_db()

        def work():
            order = conn.execute(
                "SELECT * FROM splice_orders WHERE roll_id = ?", (roll_id,)
            ).fetchone()
            if order is None:
                return None
            segs = conn.execute(
                "SELECT * FROM segments WHERE roll_id = ? ORDER BY seq", (roll_id,)
            ).fetchall()
            cov = conn.execute(
                "SELECT * FROM coverage WHERE roll_id = ? ORDER BY start_mm", (roll_id,)
            ).fetchall()
            pending = conn.execute(
                "SELECT reason_roll_id FROM pending_coverage WHERE roll_id = ?",
                (roll_id,),
            ).fetchone()
            return order, segs, cov, pending

        data = read_txn(conn, work)
        if data is None:
            flash(f"成品卷 {roll_id} 不存在", "err")
            return redirect(url_for("index"))
        order, segs, cov, pending = data
        off, seg_rows = 0, []
        for s in segs:
            length = s["end_mm"] - s["start_mm"]
            seg_rows.append(dict(seq=s["seq"] + 1, fstart=off, fend=off + length,
                                 source_type=s["source_type"], source_ref=s["source_ref"],
                                 start_mm=s["start_mm"], end_mm=s["end_mm"],
                                 reversed=s["reversed"]))
            off += length
        return render_template("roll_detail.html", order=order, segs=seg_rows,
                               cov=cov, pending=pending)

    # ------------------------------------------------------------ 未检查询

    @app.route("/query")
    def query():
        conn = get_db()
        orders = read_txn(conn, lambda: conn.execute(
            "SELECT roll_id, total_length_mm FROM splice_orders ORDER BY roll_id"
        ).fetchall())
        rid = request.args.get("roll_id", "").strip()
        a_raw = request.args.get("start", "").strip()
        b_raw = request.args.get("end", "").strip()
        result = None
        if rid or a_raw or b_raw:
            try:
                a, b = int(a_raw), int(b_raw)
            except ValueError:
                flash("起点/终点必须是整数毫米", "err")
                return render_template("query.html", orders=orders, result=None,
                                       rid=rid, a=a_raw, b=b_raw)
            conn.execute("BEGIN")
            try:
                result = services.query_uninspected(conn, rid, a, b)
                conn.execute("COMMIT")
            except services.QueryError as ex:
                conn.execute("ROLLBACK")
                flash(str(ex), "err")
        return render_template("query.html", orders=orders, result=result,
                               rid=rid, a=a_raw, b=b_raw)

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000)
