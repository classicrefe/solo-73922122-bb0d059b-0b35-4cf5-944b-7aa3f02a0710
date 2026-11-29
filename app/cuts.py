"""中段试剪：剪下一段帧暂存、按剪口接回、丢弃。

规则：
- 剪辑员在镜头页选起止帧剪下一段；起止帧两侧各至少留一帧（不能含首/尾帧）。
- 同一镜头同时只能有一段暂存：未接回/丢弃前不能再剪。
- 剪口用剪下前紧挨切段的两帧（左帧、右帧）记录；暂存段与剪口持久化，重启后仍可接回。
- 接回时两帧都还在、同属本镜头且顺序未颠倒（左帧仍在右帧之前），
  且接回后不超过 24 帧，才把暂存段紧接左帧之后插回，保留帧条各帧相对顺序，
  暂存帧沿用原 frame id 与原图；否则说明原因，帧条与暂存段原样保留。
- 剪下/接回/丢弃都在同一个 BEGIN IMMEDIATE 事务内，帧条与暂存记录一起生效。
"""
from flask import Blueprint
from flask import abort
from flask import current_app
from flask import flash
from flask import jsonify
from flask import redirect
from flask import request
from flask import url_for

from .db import get_db
from .db import immediate_transaction
from .shots import get_shot_or_404
from .shots import list_frames

bp = Blueprint("cuts", __name__)


class StagingError(ValueError):
    """试剪/接回业务校验失败（帧条与暂存段均保持不变）。"""


def get_staging(db, shot_id):
    return db.execute(
        "SELECT * FROM cut_staging WHERE shot_id=?", (shot_id,)
    ).fetchone()


def staged_frames(db, staging_id):
    return db.execute(
        "SELECT * FROM staged_frame WHERE staging_id=? ORDER BY seq, id",
        (staging_id,),
    ).fetchall()


def list_staged(db, shot_id):
    """返回 (staging_row, [staged_frame rows...])；无暂存段时为 (None, [])。"""
    staging = get_staging(db, shot_id)
    if staging is None:
        return None, []
    return staging, staged_frames(db, staging["id"])


def _parse_int(name):
    raw = request.form.get(name)
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise StagingError("请选择有效的帧序号。")


@bp.route("/shots/<int:shot_id>/cut", methods=["POST"])
def cut_segment(shot_id):
    """选起止帧，把中间这一段（含起止帧）剪下暂存，两侧各至少留一帧。"""
    try:
        start = _parse_int("start_position")
        end = _parse_int("end_position")
    except StagingError as exc:
        flash(str(exc), "error")
        return redirect(url_for("shots.shot_detail", shot_id=shot_id))

    db = get_db()
    with immediate_transaction(db) as tx:
        get_shot_or_404(tx, shot_id)
        if get_staging(tx, shot_id) is not None:
            raise StagingError("已有暂存段，请先接回或丢弃后再剪。")
        frames = list_frames(tx, shot_id)
        count = len(frames)
        if count < 3:
            raise StagingError("帧条不足 3 帧，无法保证剪下后两侧各留一帧。")
        if start > end:
            start, end = end, start
        if not (0 <= start < count and 0 <= end < count):
            raise StagingError("起止帧超出当前帧条范围。")
        # 两侧各至少留一帧：切段不能含首帧（position 0）或末帧
        if start == 0 or end == count - 1:
            raise StagingError("剪下的段两侧各须至少留一帧，不能包含首帧或末帧。")

        segment = frames[start:end + 1]
        left_frame = frames[start - 1]
        right_frame = frames[end + 1]

        cur = tx.execute(
            "INSERT INTO cut_staging(shot_id, left_frame_id, right_frame_id) "
            "VALUES(?,?,?)",
            (shot_id, left_frame["id"], right_frame["id"]),
        )
        staging_id = cur.lastrowid
        for seq, frame in enumerate(segment):
            tx.execute(
                "INSERT INTO staged_frame"
                "(id, staging_id, seq, position, content, sha256) "
                "VALUES(?,?,?,?,?,?)",
                (
                    frame["id"],
                    staging_id,
                    seq,
                    frame["position"],
                    frame["content"],
                    frame["sha256"],
                ),
            )
        ids = [f["id"] for f in segment]
        placeholders = ",".join("?" for _ in ids)
        tx.execute(
            f"DELETE FROM frame WHERE id IN ({placeholders})", ids
        )
        # 右半段整体左移，position 重新压实
        tx.execute(
            "UPDATE frame SET position=position-? "
            "WHERE shot_id=? AND position>?",
            (len(segment), shot_id, end),
        )
    flash(
        f"已剪下第 {start + 1}–{end + 1} 帧共 {len(segment)} 帧暂存；"
        "可接回或丢弃，期间帧条仍可插帧/删帧/调序。"
    )
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/shots/<int:shot_id>/reattach", methods=["POST"])
def reattach_segment(shot_id):
    """按剪口两帧把暂存段紧接左帧之后插回，保留相对顺序、原帧 ID 与原图。"""
    db = get_db()
    with immediate_transaction(db) as tx:
        get_shot_or_404(tx, shot_id)
        staging = get_staging(tx, shot_id)
        if staging is None:
            raise StagingError("当前没有暂存段，无法接回。")
        staged = staged_frames(tx, staging["id"])
        frames = list_frames(tx, shot_id)
        live_by_id = {f["id"]: f for f in frames}

        # —— 全部为只读校验，任一不过则不写任何表，帧条与暂存段照留 ——
        left = live_by_id.get(staging["left_frame_id"])
        right = live_by_id.get(staging["right_frame_id"])
        reasons = []
        if left is None:
            reasons.append("剪口左帧已不在帧条中")
        if right is None:
            reasons.append("剪口右帧已不在帧条中")
        if left is not None and left["shot_id"] != shot_id:
            reasons.append("剪口左帧已不属于本镜头")
        if right is not None and right["shot_id"] != shot_id:
            reasons.append("剪口右帧已不属于本镜头")
        if (
            left is not None
            and right is not None
            and left["position"] >= right["position"]
        ):
            reasons.append("剪口两帧的顺序已颠倒（左帧不在右帧之前）")
        limit = current_app.config["MAX_FRAMES_PER_SHOT"]
        if len(frames) + len(staged) > limit:
            reasons.append(
                f"接回后共 {len(frames) + len(staged)} 帧，超过 {limit} 帧上限"
            )
        if reasons:
            raise StagingError("无法接回：" + "；".join(reasons) + "。帧条与暂存段保持不变。")

        insert_at = left["position"] + 1
        tx.execute(
            "UPDATE frame SET position=position+? "
            "WHERE shot_id=? AND position>=?",
            (len(staged), shot_id, insert_at),
        )
        for sf in staged:
            tx.execute(
                "INSERT INTO frame(id, shot_id, position, content, sha256) "
                "VALUES(?,?,?,?,?)",
                (
                    sf["id"],
                    shot_id,
                    insert_at + sf["seq"],
                    sf["content"],
                    sf["sha256"],
                ),
            )
        tx.execute("DELETE FROM staged_frame WHERE staging_id=?", (staging["id"],))
        tx.execute("DELETE FROM cut_staging WHERE id=?", (staging["id"],))
    flash(f"暂存段 {len(staged)} 帧已按原帧 ID 与原图接回左帧之后。")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/shots/<int:shot_id>/discard-staging", methods=["POST"])
def discard_staging(shot_id):
    """丢弃暂存段：帧条不动，暂存记录清除。"""
    db = get_db()
    with immediate_transaction(db) as tx:
        get_shot_or_404(tx, shot_id)
        staging = get_staging(tx, shot_id)
        if staging is None:
            raise StagingError("当前没有暂存段，无需丢弃。")
        count = len(staged_frames(tx, staging["id"]))
        tx.execute("DELETE FROM staged_frame WHERE staging_id=?", (staging["id"],))
        tx.execute("DELETE FROM cut_staging WHERE id=?", (staging["id"],))
    flash(f"暂存段 {count} 帧已丢弃，帧条未改动。")
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/staged-frames/<int:staged_id>/raw")
def staged_image(staged_id):
    db = get_db()
    row = db.execute(
        "SELECT content FROM staged_frame WHERE id=?", (staged_id,)
    ).fetchone()
    if row is None:
        abort(404)
    return current_app.response_class(
        row["content"], mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


def _staging_payload(db, shot_id):
    staging, staged = list_staged(db, shot_id)
    if staging is None:
        return None
    return {
        "id": staging["id"],
        "left_frame_id": staging["left_frame_id"],
        "right_frame_id": staging["right_frame_id"],
        "created_at": staging["created_at"],
        "frames": [
            {
                "id": sf["id"],
                "seq": sf["seq"],
                "sha256": sf["sha256"],
                "image_url": url_for("cuts.staged_image", staged_id=sf["id"]),
            }
            for sf in staged
        ],
    }


def staging_json_for_shot(db, shot_id):
    """供 shots 蓝图的镜头 JSON 复用。"""
    return _staging_payload(db, shot_id)


@bp.errorhandler(StagingError)
def handle_staging_error(err):
    # 事务上下文已回滚；HTML 表单回到镜头页并回显原因
    shot_id = request.view_args.get("shot_id") if request.view_args else None
    flash(str(err), "error")
    if shot_id is not None:
        return redirect(url_for("shots.shot_detail", shot_id=shot_id))
    return jsonify(error=str(err)), 400
