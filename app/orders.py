"""补拍单：开单（锁三张原图）、交件判定、原图/新图/结论留档。"""
from flask import Blueprint
from flask import abort
from flask import current_app
from flask import flash
from flask import jsonify
from flask import redirect
from flask import render_template
from flask import request
from flask import url_for

from .db import get_db
from .db import immediate_transaction
from .images import ImageError
from .images import sha256_hex
from .images import validate_png

bp = Blueprint("orders", __name__)

SNAPSHOT_SLOTS = (("prev", -1), ("target", 0), ("next", 1))


def get_order_or_404(db, order_id):
    row = db.execute(
        "SELECT o.*, s.name AS shot_name FROM reshoot_order o "
        "JOIN shot s ON s.id=o.shot_id WHERE o.id=?",
        (order_id,),
    ).fetchone()
    if row is None:
        abort(404)
    return row


def snapshots(db, order_id):
    return db.execute(
        "SELECT * FROM order_snapshot WHERE order_id=? ORDER BY rowid", (order_id,)
    ).fetchall()


def wants_json():
    return request.path.endswith(".json") or request.accept_mimetypes.best == "application/json"


@bp.route("/orders/<int:order_id>")
def order_detail(order_id):
    db = get_db()
    order = get_order_or_404(db, order_id)
    snaps = snapshots(db, order_id)
    return render_template("order.html", order=order, snapshots=snaps)


@bp.route("/orders/<int:order_id>.json")
def order_json(order_id):
    db = get_db()
    order = get_order_or_404(db, order_id)
    snaps = [
        {
            "slot": s["slot"],
            "frame_id": s["frame_id"],
            "position": s["position"],
            "sha256": s["sha256"],
            "image_url": url_for("orders.snapshot_image", snapshot_id=s["id"]),
        }
        for s in snapshots(db, order_id)
    ]
    data = dict(order)
    data.pop("new_content", None)
    data["new_image_url"] = (
        url_for("orders.new_image", order_id=order_id) if order["new_content"] else None
    )
    if order["new_sha256"] is not None:
        data["new_sha256"] = order["new_sha256"]
    data["snapshots"] = snaps
    return jsonify(data)


@bp.route("/shots/<int:shot_id>/orders", methods=["POST"])
def open_order(shot_id):
    """摄影师选中间一帧开单：冻结该帧与前后紧邻两帧的原图。"""
    target = request.form.get("target_position", type=int)
    db = get_db()
    with immediate_transaction(db) as tx:
        frames = tx.execute(
            "SELECT * FROM frame WHERE shot_id=? ORDER BY position, id", (shot_id,)
        ).fetchall()
        if not frames:
            flash("该镜头还没有帧，无法开单。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))
        if target is None or not 0 <= target < len(frames):
            flash("请选择一个有效的中间帧。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))
        if target == 0 or target == len(frames) - 1:
            flash("中间帧必须前后都有紧邻帧（不能选首帧或末帧）。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))

        by_pos = {f["position"]: f for f in frames}
        trio = [by_pos[target - 1], by_pos[target], by_pos[target + 1]]

        cur = tx.execute(
            "INSERT INTO reshoot_order(shot_id, target_position) VALUES(?,?)",
            (shot_id, target),
        )
        order_id = cur.lastrowid
        for (slot, _offset), frame in zip(SNAPSHOT_SLOTS, trio):
            tx.execute(
                "INSERT INTO order_snapshot"
                "(order_id, slot, frame_id, position, content, sha256) "
                "VALUES(?,?,?,?,?,?)",
                (
                    order_id,
                    slot,
                    frame["id"],
                    frame["position"],
                    frame["content"],
                    frame["sha256"],
                ),
            )
    flash(f"补拍单 #{order_id} 已开，三张原图已留档。")
    return redirect(url_for("orders.order_detail", order_id=order_id))


@bp.route("/orders/<int:order_id>/submit", methods=["POST"])
def submit(order_id):
    """交回一张 PNG。

    规则：
    - 每单只认第一张有效 PNG；若单已判定，重送一律回报原结果（不重判、不替换）。
    - 未判定时，无效文件（空/超 2 MiB/非 PNG）直接报错，单仍保持 open。
    - 判定与帧条替换在同一个 BEGIN IMMEDIATE 事务内一起生效；
      对不上时只把新图留在单上，帧条不动。
    """
    file = request.files.get("image")
    if file is None or file.filename == "":
        return _reject(order_id, "请选择一张 PNG 图片。")

    db = get_db()
    with immediate_transaction(db) as tx:
        order = tx.execute(
            "SELECT * FROM reshoot_order WHERE id=?", (order_id,)
        ).fetchone()
        if order is None:
            abort(404)

        # 已判定：重送照报原结果
        if order["status"] != "open":
            result = {
                "order_id": order_id,
                "status": order["status"],
                "detail": order["detail"],
                "new_sha256": order["new_sha256"],
                "replayed": True,
            }
            if wants_json():
                return jsonify(result)
            flash(f"该单已判定为「{_status_label(order['status'])}」，重送不改变结果。")
            return redirect(url_for("orders.order_detail", order_id=order_id))

        data = file.read()
        try:
            validate_png(data, current_app.config["MAX_IMAGE_BYTES"])
        except ImageError as exc:
            return _reject(order_id, str(exc))
        digest = sha256_hex(data)
        snaps = tx.execute(
            "SELECT * FROM order_snapshot WHERE order_id=? ORDER BY rowid", (order_id,)
        ).fetchall()
        snap = {s["slot"]: s for s in snaps}
        target_snap = snap["target"]

        # 用开单时的 frame_id 找三帧（别处增删不影响）
        live = {
            slot: tx.execute(
                "SELECT * FROM frame WHERE id=?", (snap[slot]["frame_id"],)
            ).fetchone()
            for slot in ("prev", "target", "next")
        }
        reasons = []
        for slot in ("prev", "target", "next"):
            if live[slot] is None:
                reasons.append(f"{_slot_label(slot)}一帧已从帧条删除")

        matched = not reasons
        if matched:
            # 三帧仍须按原次序相邻（position 连续、prev < target < next）
            p, t, n = live["prev"], live["target"], live["next"]
            if not (p["shot_id"] == t["shot_id"] == n["shot_id"] == order["shot_id"]):
                matched = False
                reasons.append("三帧已不属于同一镜头")
            elif not (
                t["position"] == p["position"] + 1
                and n["position"] == t["position"] + 1
            ):
                matched = False
                reasons.append("三帧已不相邻或次序改变")
            if matched:
                for slot in ("prev", "target", "next"):
                    if live[slot]["sha256"] != snap[slot]["sha256"]:
                        matched = False
                        reasons.append(f"{_slot_label(slot)}帧图已不是开单时的原图")

        if matched:
            tx.execute(
                "UPDATE frame SET content=?, sha256=? WHERE id=?",
                (data, digest, target_snap["frame_id"]),
            )
            status, detail = (
                "matched",
                "三帧仍按原次序相邻且均为开单原图，目标帧已替换为新图。",
            )
        else:
            status, detail = "mismatch", "核对未通过：" + "；".join(reasons) + "。新图留单复看，帧条未改动。"

        tx.execute(
            "UPDATE reshoot_order SET status=?, detail=?, new_content=?, "
            "new_sha256=?, submitted_at=datetime('now'), decided_at=datetime('now') "
            "WHERE id=?",
            (status, detail, data, digest, order_id),
        )

    result = {
        "order_id": order_id,
        "status": status,
        "detail": detail,
        "new_sha256": digest,
        "replayed": False,
    }
    if wants_json():
        return jsonify(result)
    flash(f"交件判定：{_status_label(status)}。{detail}")
    return redirect(url_for("orders.order_detail", order_id=order_id))


def _reject(order_id, message):
    """无效文件：不消费这一单，HTML 回显错误，JSON 返回 400。"""
    if wants_json():
        return jsonify(order_id=order_id, status="open", error=message), 400
    flash(message, "error")
    return redirect(url_for("orders.order_detail", order_id=order_id))


@bp.route("/snapshots/<int:snapshot_id>/raw")
def snapshot_image(snapshot_id):
    db = get_db()
    row = db.execute(
        "SELECT content FROM order_snapshot WHERE id=?", (snapshot_id,)
    ).fetchone()
    if row is None:
        abort(404)
    return current_app.response_class(
        row["content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


@bp.route("/orders/<int:order_id>/new-raw")
def new_image(order_id):
    db = get_db()
    row = db.execute(
        "SELECT new_content FROM reshoot_order WHERE id=?", (order_id,)
    ).fetchone()
    if row is None:
        abort(404)
    if row["new_content"] is None:
        abort(404)
    return current_app.response_class(
        row["new_content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


def _status_label(status):
    return {"open": "待交件", "matched": "核对通过已替换", "mismatch": "核对未通过"}.get(
        status, status
    )


def _slot_label(slot):
    return {"prev": "前", "target": "目标", "next": "后一"}[slot]
