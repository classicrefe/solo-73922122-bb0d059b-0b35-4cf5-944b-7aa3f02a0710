"""两窗口冲突走查脚本：对运行中的网站（gunicorn）发真实 HTTP 请求。

窗口 A = 剪辑员（帧条插帧/删帧/调序，含上传期间照常编辑）
窗口 B = 摄影师（开单、交件、重送）

用法：
    python scripts/live_walkthrough.py [base_url]
默认 http://127.0.0.1:8000
"""
import io
import struct
import sys
import zlib
import hashlib

import urllib.request
import urllib.parse
import urllib.error
import http.cookiejar
import json

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def make_png(color):
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    w = h = 4
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h))
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class Client:
    """带 cookie 的极简 multipart 客户端（标准库，不引第三方依赖）。

    flash 消息靠 Flask 的 session cookie 在 302 重定向间传递，用标准库
    CookieJar 自动处理 Set-Cookie（含 flash 消费后的过期清空）。
    """

    def __init__(self, base):
        self.base = base.rstrip("/")
        self.cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        # 供个别直接用 urllib 的场景读取/拼装 Cookie 头
        self.cookie = None

    def _request(self, path, data=None, headers=None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        if headers:
            for k, v in headers.items():
                req.add_header(k, v)
        try:
            resp = self._opener.open(req)
        except urllib.error.HTTPError as e:
            resp = e
        # 立即读完并缓存：确保重定向后的最终页真的被 GET
        # （flash 只在模板渲染时消费，不读响应体会让消息一直堆在 session 里）
        resp._cached_body = resp.read()
        resp.read = lambda: resp._cached_body
        self.cookie = "; ".join(f"{c.name}={c.value}" for c in self.cookie_jar) or None
        # HTTPError 只有 .code，统一补一个 .status 方便断言
        if not hasattr(resp, "status"):
            resp.status = resp.code
        return resp
    def get(self, path):
        return self._request(path)

    def post_form(self, path, fields):
        body = urllib.parse.urlencode(fields).encode()
        return self._request(
            path, body, {"Content-Type": "application/x-www-form-urlencoded"}
        )

    def post_png(self, path, png, filename="n.png", accept_json=False, extra=None):
        boundary = "----walkthroughboundary42"
        parts = []
        for k, v in (extra or {}).items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
            f"Content-Type: image/png\r\n\r\n".encode()
            + png
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if accept_json:
            headers["Accept"] = "application/json"
        return self._request(path, body, headers)

    def shot_json(self, shot_id):
        return json.loads(self.get(f"/shots/{shot_id}.json").read())

    def order_json(self, order_id):
        return json.loads(self.get(f"/orders/{order_id}.json").read())


def check(label, cond, detail=""):
    mark = "✅" if cond else "❌"
    print(f"  {mark} {label}" + (f" —— {detail}" if detail else ""))
    if not cond:
        check.failed += 1


check.failed = 0


def main(base):
    editor = Client(base)      # 窗口 A
    photographer = Client(base)  # 窗口 B
    print("== 场景 0：建镜头、上传 6 帧 ==")
    editor.post_form("/shots", {"name": "走查镜头-雨巷"})
    html = editor.get("/").read().decode()
    shot_id = int(html.split('href="/shots/')[1].split('"')[0])
    colors = [(200, 20, 20), (220, 120, 20), (240, 220, 20),
              (20, 180, 60), (20, 80, 200), (140, 20, 200)]
    images = [make_png(c) for c in colors]
    for png in images:
        editor.post_png(f"/shots/{shot_id}/frames", png)
    data = editor.shot_json(shot_id)
    check("帧条 6 帧、位置连续 0..5",
          [f["position"] for f in data["frames"]] == list(range(6)))

    print("== 场景 1：摄影师以第 3 帧为中间帧开单 ==")
    photographer.post_form(f"/shots/{shot_id}/orders", {"target_position": "2"})
    order_id = max(o["id"] for o in editor.shot_json(shot_id)["orders"])
    order = photographer.order_json(order_id)
    snap_hashes = [s["sha256"] for s in order["snapshots"]]
    check("留档三帧 = 帧条第2/3/4帧原图",
          snap_hashes == [hashlib.sha256(images[i]).hexdigest() for i in (1, 2, 3)])

    print("== 场景 2：上传期间照常剪辑 —— 剪辑员末尾插帧、删首帧、整体调序 ==")
    editor.post_png(f"/shots/{shot_id}/frames", make_png((9, 9, 9)))          # 末尾插帧
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    editor.post_form(f"/frames/{ids[0]}/delete", {})                            # 删首帧
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    # 末帧挪到最前：开单三帧仍相邻且原图未动
    editor.post_form(f"/shots/{shot_id}/reorder",
                     [("order", str(ids[-1]))] + [("order", str(i)) for i in ids[:-1]])
    order = photographer.order_json(order_id)
    check("剪辑期间补拍单仍为待交件，三张原图留档不变",
          order["status"] == "open"
          and [s["sha256"] for s in order["snapshots"]] == snap_hashes)

    print("== 场景 3：摄影师交件 —— 三帧仍相邻且为原图，应通过并替换 ==")
    new_png = make_png((255, 255, 255))
    resp = photographer.post_png(f"/orders/{order_id}/submit", new_png, accept_json=True)
    verdict = json.loads(resp.read())
    check("判定 matched", verdict["status"] == "matched", verdict.get("detail", ""))
    hashes_now = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    check("目标帧已替换为新图", hashlib.sha256(new_png).hexdigest() in hashes_now)
    # 找到目标 frame_id 对应位置，确认前后仍是开单原图
    target_frame = order["snapshots"][1]["frame_id"]
    frames = editor.shot_json(shot_id)["frames"]
    pos = next(i for i, f in enumerate(frames) if f["id"] == target_frame)
    check("目标帧前后仍是开单时的原图",
          frames[pos - 1]["sha256"] == snap_hashes[0]
          and frames[pos + 1]["sha256"] == snap_hashes[2])

    print("== 场景 4：重送不改变结果（幂等）==")
    other_png = make_png((1, 1, 1))
    resp = photographer.post_png(f"/orders/{order_id}/submit", other_png, accept_json=True)
    verdict2 = json.loads(resp.read())
    check("重送回报原结果且标记 replayed",
          verdict2["status"] == "matched" and verdict2.get("replayed") is True)
    order = photographer.order_json(order_id)
    check("单上留档新图仍是第一张", order["new_sha256"] == hashlib.sha256(new_png).hexdigest())

    print("== 场景 5：第二单 —— 剪辑员在三帧中间插帧，交件应不通过、帧条不动 ==")
    # 重新以当前第 3 帧开单
    photographer.post_form(f"/shots/{shot_id}/orders", {"target_position": "2"})
    order2_id = max(o["id"] for o in editor.shot_json(shot_id)["orders"])
    before = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    editor.post_png(f"/shots/{shot_id}/frames", make_png((77, 77, 77)),
                    extra={"position": "2"})  # 插到目标帧前，三帧被拆散
    resp = photographer.post_png(f"/orders/{order2_id}/submit",
                                 make_png((0, 0, 0)), accept_json=True)
    verdict3 = json.loads(resp.read())
    check("判定 mismatch", verdict3["status"] == "mismatch", verdict3.get("detail", ""))
    after = [f["sha256"] for f in editor.shot_json(shot_id)["frames"]]
    # 插帧后帧条 = 旧帧条在位置 2 处多了一张新图，其余图与次序完全不变
    inserted = hashlib.sha256(make_png((77, 77, 77))).hexdigest()
    check("帧条仅多了插入帧，其余照旧",
          after == before[:2] + [inserted] + before[2:])
    # 精确校验：交回的新图没有混入帧条
    check("交回的新图未进入帧条",
          hashlib.sha256(make_png((0, 0, 0))).hexdigest() not in after)
    order2 = photographer.order_json(order2_id)
    check("新图留在单上可复看",
          order2["new_sha256"] == hashlib.sha256(make_png((0, 0, 0))).hexdigest()
          and photographer.get(f"/orders/{order2_id}/new-raw").status == 200)

    print("== 场景 6：调序冲突 —— 把三帧调散后交第三单 ==")
    photographer.post_form(f"/shots/{shot_id}/orders", {"target_position": "2"})
    order3_id = max(o["id"] for o in editor.shot_json(shot_id)["orders"])
    ids = [f["id"] for f in editor.shot_json(shot_id)["frames"]]
    moved = [ids[0], ids[2], ids[1]] + ids[3:]  # 交换第2、3帧
    editor.post_form(f"/shots/{shot_id}/reorder",
                     [("order", str(i)) for i in moved])
    resp = photographer.post_png(f"/orders/{order3_id}/submit",
                                 make_png((5, 5, 5)), accept_json=True)
    verdict4 = json.loads(resp.read())
    check("调散后判定 mismatch 且原因指明次序",
          verdict4["status"] == "mismatch" and "次序" in verdict4["detail"])

    print("== 场景 7：无效文件不消费补拍单 ==")
    photographer.post_form(f"/shots/{shot_id}/orders", {"target_position": "2"})
    order4_id = max(o["id"] for o in editor.shot_json(shot_id)["orders"])
    bad = photographer.post_png(f"/orders/{order4_id}/submit", b"not-png-data", accept_json=True)
    check("非 PNG 返回 400", bad.status == 400)
    check("单仍为待交件", photographer.order_json(order4_id)["status"] == "open")
    # 同一张单随后交有效 PNG 仍可正常判定（证明无效件没有消费它）
    resp = photographer.post_png(f"/orders/{order4_id}/submit",
                                 make_png((6, 6, 6)), accept_json=True)
    verdict5 = json.loads(resp.read())
    check("随后交有效 PNG 仍被受理并出结论", verdict5["status"] in ("matched", "mismatch"))

    print("== 场景 8：中段试剪 —— 窗口 A 剪下一段，窗口 B 插帧，再按剪口接回 ==")
    # 新建干净镜头，上传 7 帧
    editor.post_form("/shots", {"name": "走查镜头-试剪"})
    html = editor.get("/").read().decode()
    cut_shot = int(html.split('href="/shots/')[1].split('"')[0])
    cut_pngs = [make_png(c) for c in
                [(10, 10, 200), (20, 120, 200), (30, 200, 180),
                 (120, 200, 30), (200, 160, 20), (200, 60, 20), (150, 20, 200)]]
    for png in cut_pngs:
        editor.post_png(f"/shots/{cut_shot}/frames", png)
    before_ids = [f["id"] for f in editor.shot_json(cut_shot)["frames"]]
    # 剪下第 3–5 帧（position 2..4），两侧各留 2 帧
    resp = editor.post_form(f"/shots/{cut_shot}/cut",
                            {"start_position": "2", "end_position": "4"})
    check("剪下成功", resp.status == 200)
    data = editor.shot_json(cut_shot)
    check("帧条只剩 4 帧且位置压实",
          [f["id"] for f in data["frames"]] == [before_ids[0], before_ids[1],
                                                 before_ids[5], before_ids[6]]
          and [f["position"] for f in data["frames"]] == [0, 1, 2, 3])
    check("暂存段保留原帧 ID 与顺序、剪口两帧正确",
          data["staging"] is not None
          and [f["id"] for f in data["staging"]["frames"]] == before_ids[2:5]
          and data["staging"]["left_frame_id"] == before_ids[1]
          and data["staging"]["right_frame_id"] == before_ids[5])
    # 有暂存段时再剪被拒
    resp = editor.post_form(f"/shots/{cut_shot}/cut",
                            {"start_position": "1", "end_position": "1"})
    check("暂存未处理前禁止再剪", "已有暂存段" in resp.read().decode())
    # 暂存帧原图可取回
    staged_id = data["staging"]["frames"][0]["id"]
    check("暂存帧原图可取回且与剪下前一致",
          editor.get(f"/staged-frames/{staged_id}/raw").read() == cut_pngs[2])

    # 窗口 B：在剪口之间（position 2）插两帧
    window_b = Client(base)
    window_b.post_png(f"/shots/{cut_shot}/frames", make_png((1, 1, 1)),
                      extra={"position": "2"})
    window_b.post_png(f"/shots/{cut_shot}/frames", make_png((2, 2, 2)),
                      extra={"position": "3"})
    mid_data = editor.shot_json(cut_shot)
    inserted_ids = [f["id"] for f in mid_data["frames"] if f["id"] not in before_ids]
    check("另一窗口插入 2 帧，暂存段不受影响",
          len(inserted_ids) == 2 and mid_data["staging"] is not None)

    # 窗口 A 接回：暂存段紧接左帧之后，保留相对顺序、原帧 ID 与原图
    resp = editor.post_form(f"/shots/{cut_shot}/reattach", {})
    check("接回成功", resp.status == 200)
    data = editor.shot_json(cut_shot)
    expect_ids = (before_ids[:2] + before_ids[2:5] + inserted_ids
                  + before_ids[5:])
    check("接回位置在左帧之后、各帧相对顺序保留",
          [f["id"] for f in data["frames"]] == expect_ids)
    check("接回后位置连续 0..8 且暂存记录已清",
          [f["position"] for f in data["frames"]] == list(range(9))
          and data["staging"] is None)
    check("接回保留原帧 ID 与原图",
          editor.get(f"/frames/{before_ids[3]}/raw").read() == cut_pngs[3])

    print("== 场景 9：试剪剪口失效 —— 删边界帧接回被拒，帧条与暂存段照留 ==")
    editor.post_form(f"/shots/{cut_shot}/cut",
                     {"start_position": "1", "end_position": "2"})
    data = editor.shot_json(cut_shot)
    left_id = data["staging"]["left_frame_id"]
    strip_snapshot = [f["id"] for f in data["frames"]]
    staged_snapshot = [f["id"] for f in data["staging"]["frames"]]
    editor.post_form(f"/frames/{left_id}/delete", {})
    resp = editor.post_form(f"/shots/{cut_shot}/reattach", {})
    body = resp.read().decode()
    check("剪口左帧缺失时拒绝接回并说明原因", "左帧已不在帧条" in body)
    data = editor.shot_json(cut_shot)
    check("拒绝后帧条与暂存段原样保留",
          data["staging"] is not None
          and [f["id"] for f in data["staging"]["frames"]] == staged_snapshot
          and [f["id"] for f in data["frames"]] ==
          [i for i in strip_snapshot if i != left_id])
    editor.post_form(f"/shots/{cut_shot}/discard-staging", {})
    check("丢弃后暂存清空", editor.shot_json(cut_shot)["staging"] is None)

    print()
    if check.failed:
        print(f"走查完成：{check.failed} 项未通过")
        sys.exit(1)
    print("走查完成：全部通过 ✅")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
