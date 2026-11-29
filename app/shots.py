"""帧条（镜头）管理：建镜头、上传/插帧、删帧、调序、取原图。"""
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

bp = Blueprint("shots", __name__)


def get_shot_or_404(db, shot_id):
    row = db.execute("SELECT * FROM shot WHERE id=?", (shot_id,)).fetchone()
    if row is None:
        abort(404)
    return row


def read_upload():
    """取出上传文件并校验；返回 (data, sha256)，无文件返回 (None, None)。"""
    file = request.files.get("image")
    if file is None or file.filename == "":
        raise ImageError("请选择一张 PNG 图片。")
    data = file.read()
    validate_png(data, current_app.config["MAX_IMAGE_BYTES"])
    return data, sha256_hex(data)


def list_frames(db, shot_id):
    return db.execute(
        "SELECT * FROM frame WHERE shot_id=? ORDER BY position, id", (shot_id,)
    ).fetchall()


def dense_positions(rows):
    return [row["position"] for row in rows] == list(range(len(rows)))


@bp.route("/")
def index():
    db = get_db()
    shots = db.execute("SELECT * FROM shot ORDER BY id DESC").fetchall()
    orders = db.execute(
        """
        SELECT o.*, s.name AS shot_name
        FROM reshoot_order o JOIN shot s ON s.id = o.shot_id
        ORDER BY o.id DESC LIMIT 10
        """
    ).fetchall()
    return render_template("index.html", shots=shots, orders=orders)


@bp.route("/shots", methods=["POST"])
def create_shot():
    name = (request.form.get("name") or "").strip() or "未命名镜头"
    db = get_db()
    cur = db.execute("INSERT INTO shot(name) VALUES(?)", (name,))
    flash(f"镜头「{name}」已创建（#{cur.lastrowid}）。")
    return redirect(url_for("shots.shot_detail", shot_id=cur.lastrowid))


@bp.route("/shots/<int:shot_id>")
def shot_detail(shot_id):
    from .cuts import list_staged

    db = get_db()
    shot = get_shot_or_404(db, shot_id)
    frames = list_frames(db, shot_id)
    staging, staged = list_staged(db, shot_id)
    orders = db.execute(
        "SELECT * FROM reshoot_order WHERE shot_id=? ORDER BY id DESC", (shot_id,)
    ).fetchall()
    return render_template(
        "shot.html",
        shot=shot,
        frames=frames,
        staging=staging,
        staged=staged,
        orders=orders,
        max_frames=current_app.config["MAX_FRAMES_PER_SHOT"],
    )


@bp.route("/shots/<int:shot_id>.json")
def shot_json(shot_id):
    db = get_db()
    get_shot_or_404(db, shot_id)
    frames = [
        {
            "id": r["id"],
            "position": r["position"],
            "sha256": r["sha256"],
            "image_url": url_for("shots.frame_image", frame_id=r["id"]),
        }
        for r in list_frames(db, shot_id)
    ]
    orders = db.execute(
        "SELECT id, target_position, status, detail FROM reshoot_order "
        "WHERE shot_id=? ORDER BY id",
        (shot_id,),
    ).fetchall()
    from .cuts import staging_json_for_shot

    return jsonify(
        shot_id=shot_id,
        frame_count=len(frames),
        frames=frames,
        staging=staging_json_for_shot(db, shot_id),
        orders=[dict(o) for o in orders],
    )


@bp.route("/shots/<int:shot_id>/frames", methods=["POST"])
def add_frame(shot_id):
    """追加到帧条末尾，或在指定 position 前插入一帧。"""
    try:
        data, digest = read_upload()
    except ImageError as exc:
        flash(str(exc), "error")
        return redirect(url_for("shots.shot_detail", shot_id=shot_id))

    insert_at = request.form.get("position", "", type=str)
    db = get_db()
    with immediate_transaction(db) as tx:
        get_shot_or_404(tx, shot_id)
        frames = list_frames(tx, shot_id)
        if len(frames) >= current_app.config["MAX_FRAMES_PER_SHOT"]:
            flash("该镜头已达 24 帧上限，无法继续加帧。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))

        if insert_at == "":
            new_pos = len(frames)
        else:
            try:
                new_pos = int(insert_at)
            except (TypeError, ValueError):
                flash("插入位置不是有效序号。", "error")
                return redirect(url_for("shots.shot_detail", shot_id=shot_id))
            if not 0 <= new_pos <= len(frames):
                flash("插入位置超出当前帧条范围。", "error")
                return redirect(url_for("shots.shot_detail", shot_id=shot_id))
            tx.execute(
                "UPDATE frame SET position=position+1 "
                "WHERE shot_id=? AND position>=?",
                (shot_id, new_pos),
            )
        tx.execute(
            "INSERT INTO frame(shot_id, position, content, sha256) "
            "VALUES(?,?,?,?)",
            (shot_id, new_pos, data, digest),
        )
    flash("已加入新帧。")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/frames/<int:frame_id>/delete", methods=["POST"])
def delete_frame(frame_id):
    db = get_db()
    with immediate_transaction(db) as tx:
        frame = tx.execute("SELECT * FROM frame WHERE id=?", (frame_id,)).fetchone()
        if frame is None:
            abort(404)
        shot_id = frame["shot_id"]
        tx.execute("DELETE FROM frame WHERE id=?", (frame_id,))
        tx.execute(
            "UPDATE frame SET position=position-1 "
            "WHERE shot_id=? AND position>?",
            (shot_id, frame["position"]),
        )
    flash(f"已删除原第 {frame['position'] + 1} 帧。")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/shots/<int:shot_id>/reorder", methods=["POST"])
def reorder(shot_id):
    """按提交的 frame 顺序重排，position 重新压实为 0..n-1。"""
    order = request.form.getlist("order")
    try:
        ordered_ids = [int(x) for x in order]
    except ValueError:
        flash("调序数据包含非法帧编号。", "error")
        return redirect(url_for("shots.shot_detail", shot_id=shot_id))

    db = get_db()
    with immediate_transaction(db) as tx:
        get_shot_or_404(tx, shot_id)
        frames = list_frames(tx, shot_id)
        current_ids = [r["id"] for r in frames]
        if sorted(ordered_ids) != sorted(current_ids) or len(ordered_ids) != len(
            set(ordered_ids)
        ):
            flash("调序数据与当前帧条不一致（帧有增减或重复），已忽略。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))
        for new_pos, frame_id in enumerate(ordered_ids):
            tx.execute(
                "UPDATE frame SET position=? WHERE id=? AND shot_id=?",
                (new_pos, frame_id, shot_id),
            )
    flash("帧序已更新。")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/frames/<int:frame_id>/raw")
def frame_image(frame_id):
    db = get_db()
    row = db.execute("SELECT content FROM frame WHERE id=?", (frame_id,)).fetchone()
    if row is None:
        abort(404)
    return current_app.response_class(
        row["content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )
