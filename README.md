# 定格动画补拍台（Flask + SQLite）

定格动画剪辑/补拍协作小站。剪辑员维护镜头帧条（上传 PNG、插帧、删帧、调序），
摄影师基于中间帧开补拍单并交回新图；系统按开单时冻结的三张原图自动核对，
通过才替换目标帧，否则新图留单复看、帧条不动。

## 业务规则与实现对照

| 规则 | 实现 |
| --- | --- |
| 一个镜头最多 24 帧 | 上传/插帧在事务内计数，超限拒绝（`app/shots.py` `add_frame`） |
| 单张图片限 2 MiB、仅 PNG | `MAX_CONTENT_LENGTH=3MiB` 硬拦截（413 页）+ `validate_png` 校验签名/IHDR/IEND 与 2 MiB 业务上限 |
| 开单选中间帧，冻结该帧与前后紧邻两帧原图 | `orders.open_order` 把三帧 **BLOB 复制** 进 `order_snapshot`，与帧条后续改动完全解耦；首尾帧不可开单 |
| 交回时三帧仍按原次序相邻、仍是开单三张原图才替换 | `orders.submit` 在 `BEGIN IMMEDIATE` 事务内按开单 `frame_id` 找三帧，校验存在性、position 连续、sha256 一致 |
| 镜头别处改动不影响替换 | 判定只认三帧自身的 id 相邻关系与内容，不依赖固定位置；末尾插帧、删头帧、整体调序均仍可通过 |
| 对不上：新图留单复看，帧条照旧 | mismatch 分支只更新单据（含新图 BLOB），不写 `frame` 表 |
| 交件结果与帧条替换一起生效 | 两者在同一个 `BEGIN IMMEDIATE` 事务内提交，不可能出现半生效 |
| 每单只收第一张有效 PNG，重送照报原结果 | 单据状态离开 `open` 后任何交件直接回原结论（JSON 带 `replayed: true`）；无效文件不消费单据 |
| 传图期间照常剪辑 | 网页操作互不阻塞；所有写操作走短事务 + SQLite WAL + `busy_timeout=5000` |
| 重启后可核对原图、新图、结论 | 图片全部以 BLOB 存 SQLite（命名卷 `/data`），无外部文件依赖 |
| 中段试剪：选起止帧剪下一段暂存，两侧各至少留一帧 | `cuts.cut_segment` 拒绝含首/末帧的切段，事务内把整段帧（含原 ID/原图）移入 `staged_frame` |
| 有暂存段时不能再剪，须先接回或丢弃 | `cut_staging.shot_id` 唯一约束 + 事务内预检，并发剪下只有一段生效 |
| 按剪口两帧接回：两帧都在、同镜头、顺序未颠倒且不超 24 帧 | `cuts.reattach_segment` 只读校验通过后，把暂存段紧接左帧之后插回，保留相对顺序、原帧 ID 与原图；不满足则回显原因、帧条与暂存段照留 |
| 重启后仍可接回 | 暂存段与剪口（左/右帧 ID）持久化在 `cut_staging`/`staged_frame` 表，BLOB 随库落卷 |
| 剪下/接回/丢弃帧条与暂存记录一起生效 | 均在同一个 `BEGIN IMMEDIATE` 事务内提交，无半生效 |
| 补拍交件时暂存帧视为已移出 | 暂存帧不在 `frame` 表中，交件三帧查找自然判“已从帧条删除”→ mismatch；接回后原 ID/原图恢复，按交件时帧条照常核对，已有结论照留 |

并发模型：gunicorn 单 worker + 8 线程；SQLite `BEGIN IMMEDIATE` 把写事务串行化，
20 个并发交件实测仅 1 个定论、其余 19 个幂等回报。

## 目录结构

```
app/
  __init__.py      应用工厂、限制常量、413 处理
  db.py            SQLite 连接、建表、WAL、立即事务上下文
  images.py        PNG 校验与 sha256
  shots.py         帧条蓝图（镜头/帧 CRUD、调序、取图、JSON）
  orders.py        补拍单蓝图（开单、交件判定、留档取图、JSON）
  cuts.py          中段试剪蓝图（剪下暂存、按剪口接回、丢弃、暂存取图）
  templates/       base/index/shot/order/error 五个页面（3 秒轮询自动刷新）
  static/style.css
tests/test_app.py  32 个 unittest 端到端用例
scripts/live_walkthrough.py  对真实 HTTP 服务的两窗口冲突走查（仅用标准库）
wsgi.py            gunicorn 入口
Dockerfile / docker-compose.yml / entrypoint.sh
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库在命名卷 `reshoot-data`（容器内 `/data/reshot.db`），`docker compose down`
不会删数据；`docker compose down -v` 才会清空。生产环境请改 `docker-compose.yml`
里的 `SECRET_KEY`。

## 本地不使用 Docker 运行

```bash
python3 -m virtualenv .venv
.venv/bin/pip install -r requirements.txt
RESHOOT_DB=./data/reshot.db .venv/bin/gunicorn \
  --bind 127.0.0.1:8000 --workers 1 --threads 8 wsgi:app
# 开发调试也可用：.venv/bin/flask --app app run --debug
```

## 测试与走查

```bash
# 1) 单元/端到端测试（Flask 测试客户端，临时库，32 项）
.venv/bin/python -m unittest tests.test_app -v

# 2) 两窗口冲突走查（先起好网站）
.venv/bin/python -I scripts/live_walkthrough.py http://127.0.0.1:8000
```

走查覆盖：开单留档 → 上传期间插帧/删帧/调序 → 交件通过并替换 → 重送幂等 →
三帧中插帧导致 mismatch 且帧条不动 → 调序拆散三帧 mismatch → 无效文件不消费单据 →
中段试剪剪下 → 另一窗口插帧 → 按剪口接回（保留原 ID/原图/相对顺序）→
剪口边界帧被删时拒绝接回、帧条与暂存段照留 → 丢弃暂存段。

## 主要 HTTP 接口

- `POST /shots` 建镜头；`GET /shots/<id>` 剪辑台；`GET /shots/<id>.json` 轮询数据
- `POST /shots/<id>/frames`（multipart，可选 `position` 插入，缺省追加）
- `POST /frames/<id>/delete`；`POST /shots/<id>/reorder`（重复字段 `order`）
- `POST /shots/<id>/cut`（`start_position`、`end_position`）剪下暂存；
  `POST /shots/<id>/reattach` 按剪口接回；`POST /shots/<id>/discard-staging` 丢弃；
  `GET /staged-frames/<id>/raw` 取暂存帧原图
- `POST /shots/<id>/orders`（`target_position`）开单
- `GET /orders/<id>` 单据页；`GET /orders/<id>.json` 单据数据
- `POST /orders/<id>/submit`（multipart；`Accept: application/json` 时返回 JSON 判定）
- `GET /frames/<id>/raw`、`/snapshots/<id>/raw`、`/orders/<id>/new-raw` 取图
- `GET /shots/<id>.json` 的 `staging` 字段为当前暂存段（无则 `null`），含剪口两帧 ID 与暂存帧列表

## 待办 / 已知边界

- 本沙箱无 Docker 守护进程，Compose 文件只做了 YAML 校验与同参数 gunicorn 实测，
  未实际 `docker compose up`；需在有 Docker 的环境验收一次。
- 无账号/权限体系，剪辑员与摄影师共享同一界面（按角色分工而非登录隔离）。
- 图片 BLOB 入库，超大流量场景可换对象存储；当前 24 帧 × 2 MiB 的体量下 SQLite 足够。
- 没有删除镜头/补拍单的界面（外键按 RESTRICT 防护误删）。
