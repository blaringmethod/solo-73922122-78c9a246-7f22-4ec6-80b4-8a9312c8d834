# 两把 MIDI 键盘共用音源的移调演练 API

用 FastAPI 实现的内存态演练服务：两把键盘各有移调设置，共用一个本地模拟音源。
重点保证：

1. **按下时定高**：一个键从按下到松开始终使用按下瞬间映射出的音高；之后改移调不影响已按住的音。
2. **超界静音**：映射音高不在 MIDI `0..127` 时，该键静音且不产生音源起止音指令。
3. **同音高引用计数**：多个物理键映射到同一音高时只发一次 `note_on`，最后一个占用键松开才发 `note_off`。
4. **指令暂扣与保序放行**：可武装“扣下下一条指令”，之后弹奏产生的指令继续排队；连接未断时手动放行，模拟音源按原始序号收齐。
5. **断连/重连栅栏**：重连得到从静音开始的新音源，立即用快照补回重连瞬间仍应响的音高；旧连接里暂扣的指令即使后来放行，也只会标记为 `rejected_stale`，不能作用于新连接。
6. **重连不整理旧账**：断开期间弹奏产生的指令先记为 `disconnected`；重连一生效，查询立即把它们显示为 `superseded_reconnect`，编号和时间照旧。这个视图由连接代数在查询时派生，重连本身不逐条改写历史，因此待补音数相同时，重连访问量与历史连接数、指令数无关。
7. **可审计**：可查询音源当前实际音高、所有已生效的起止音指令，以及完整状态/事件。

## 启动

### Docker Compose

```bash
docker compose up --build
```

服务地址：

- API：<http://localhost:8000>
- Swagger 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>

运行容器内的关键操作断言演示：

```bash
docker compose --profile demo run --rm demo
```

### 本地 Uvicorn

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

如需运行仓库内的 TestClient 测试，请额外安装开发依赖：

```bash
pip install -r requirements-dev.txt
```

另一个终端运行标准库实现的端到端演示/自检（只需服务在运行，不依赖 httpx）：

```bash
python3 scripts/demo.py --base-url http://127.0.0.1:8000
```

也可以直接在 VS Code / JetBrains HTTP Client 中打开
[`demo/requests.http`](demo/requests.http) 逐条发送请求。

## 主要 API

| 操作 | 主端点 | 请求体示例 |
| --- | --- | --- |
| 按键 | `POST /api/keyboards/{keyboard_id}/press` | `{"note":60,"velocity":100}` |
| 松键 | `POST /api/keyboards/{keyboard_id}/release` | `{"note":60}` |
| 设置移调 | `PUT /api/keyboards/{keyboard_id}/transpose` | `{"transpose":2}` |
| 武装“扣下下一条” | `POST /api/gate/hold-next` | `{}` |
| 扣住后续全部指令 | `POST /api/gate/hold` | `{}` 或 `{"next":true}` |
| 手动放行 | `POST /api/gate/release` | `{}` / `{"connection_id":"conn-1"}` / `{"limit":1}` |
| 只放下一条 | `POST /api/gate/release-next` | — |
| 断开音源 | `POST /api/source/disconnect` | `{}` |
| 重连音源并快照恢复 | `POST /api/source/reconnect` | `{"restore":true}` |
| 查音源当前音高 | `GET /api/source/pitches` | — |
| 查已生效起止音指令 | `GET /api/source/commands` | — |
| 查全部指令（含暂扣/拒绝/被取代） | `GET /api/source/commands?all=true` | — |
| 查完整演练状态 | `GET /api/state` | — |
| 重置 | `POST /api/reset` | `{}` |

`keyboard_id` 支持 `1`/`2`、`kb1`/`kb2`、`left`/`right`、`a`/`b`。
`note` 支持 MIDI 数字（`60`）或音名（`C4`、`F#3`、`Db5`）。

为方便手工调用，还提供 `/api/press`、`/api/release`、`/api/transpose`、
`/hold-next`、`/hold`、`/release`、`/disconnect`、`/reconnect`、`/pitches`、
`/commands`、`/api/synth/*` 等兼容别名；查询参数和 JSON 请求体大多可互换。

## 可复制的 curl 演示

### 已按住的音不随换调改变

```bash
B=http://localhost:8000
curl -X POST "$B/api/reset"

curl -X PUT "$B/api/keyboards/1/transpose" \
  -H 'Content-Type: application/json' -d '{"transpose":2}'

# 60 + 2 = 62
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":60}'

# 即使现在改成 +12，已按住的音仍保持 62
curl -X POST "$B/api/transpose" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"semitones":12}'

curl "$B/api/source/pitches"
curl -X POST "$B/api/keyboards/1/release" \
  -H 'Content-Type: application/json' -d '{"note":60}'
```

### 同音高只起音一次，最后松开才止音

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/keyboards/2/transpose" \
  -H 'Content-Type: application/json' -d '{"transpose":12}'

curl -X POST "$B/api/press" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"note":60}'
curl -X POST "$B/api/press" \
  -H 'Content-Type: application/json' -d '{"keyboard":2,"note":48}' # 48+12=60

curl -X POST "$B/api/release" \
  -H 'Content-Type: application/json' -d '{"keyboard":1,"note":60}'  # 仍响
curl -X POST "$B/api/keyboards/2/release" \
  -H 'Content-Type: application/json' -d '{"note":48}'               # 才止音
```

### 暂扣并按原顺序放行

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/gate/hold-next"

curl -X POST "$B/api/keyboards/1/press"   -H 'Content-Type: application/json' -d '{"note":60}'
curl -X POST "$B/api/keyboards/1/press"   -H 'Content-Type: application/json' -d '{"note":64}'
curl -X POST "$B/api/keyboards/1/release" -H 'Content-Type: application/json' -d '{"note":60}'
curl -X POST "$B/api/keyboards/1/release" -H 'Content-Type: application/json' -d '{"note":64}'

curl "$B/api/gate"
curl -X POST "$B/api/gate/release" -H 'Content-Type: application/json' -d '{}'
```

放行响应中的 `delivered_order_seqs` 和 `source_received_seq` 都是 `[1,2,3,4]`。

### 断连、重连快照和旧连接栅栏

```bash
curl -X POST "$B/api/reset"
curl -X POST "$B/api/gate/hold-next"
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":60}'   # conn-1, held

curl -X POST "$B/api/source/disconnect"
curl -X POST "$B/api/source/reconnect"                    # conn-2; snapshot on 60
curl "$B/api/source/pitches"                             # [60]

# 重连后的新弹奏仍可排队
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":64}'
curl -X POST "$B/api/keyboards/1/release" \
  -H 'Content-Type: application/json' -d '{"note":64}'

# 显式尝试放行旧 conn-1：rejected_stale，不影响 conn-2
curl -X POST "$B/api/gate/release" \
  -H 'Content-Type: application/json' -d '{"connection_id":"conn-1"}'

# 放行 conn-2 的新指令
curl -X POST "$B/api/gate/release" -H 'Content-Type: application/json' -d '{}'

curl "$B/api/source/commands"
curl "$B/api/source/commands?all=true"
```

### 断开时弹奏、重连、查指令（`superseded_reconnect`）

```bash
B=http://localhost:8000
curl -X POST "$B/api/reset"
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":60}'     # 仍按住，重连时由快照补回

curl -X POST "$B/api/source/disconnect"

# 断开时照常弹：这些指令先记为 disconnected，不会逐条重放
curl -X POST "$B/api/keyboards/1/press" \
  -H 'Content-Type: application/json' -d '{"note":64}'
curl -X POST "$B/api/keyboards/1/release" \
  -H 'Content-Type: application/json' -d '{"note":64}'

# 重连前：seq 2、3 状态为 disconnected
curl "$B/api/source/commands?all=true"

curl -X POST "$B/api/source/reconnect"                     # conn-2，只补回 60
# superseded_count=2；reconnect_work.commands_scanned=0

# 重连后立刻查询：seq 2、3 变为 superseded_reconnect，seq 和 created_at 不变
curl "$B/api/source/commands?all=true"

# 结果自带 snapshot_status.connection_no / connection_revision，
# 表示整份结果属于哪一代连接
```

`/docs` 的 Swagger UI 也按同样顺序演示；旧连接仍暂扣的指令可用
`POST /api/gate/release {"connection_id":"conn-1"}` 点名放行，新音源连接期间只会
记为 `rejected_stale`。

## 设计说明

- `held_keys` 保存每个物理键按下时的 `transpose_at_press` 和 `pitch`。
- `pitch_owners[pitch]` 是占用该音高的物理键集合；集合从空变非空时生成
  `note_on`，变空时生成 `note_off`。
- 每条指令有全局 `seq` 和所属 `connection_id`（初始为 `conn-1`，每次重连递增）。
- 新音源实例的活动音高集合为空；重连时遍历当前 `pitch_owners`，为每个仍应响的
  音高立即补一条 `reason="reconnect_snapshot"` 的生效 `note_on`。待补音数与指令
  历史无关，只与实际仍按住的音高数有关。
- **`superseded_reconnect` 是查询时派生的视图**：断开期间的即时指令存储为
  `disconnected`；重连把 `connection_no` 加一。查询时若记录仍为
  `disconnected` 且 `connection_no < 当前代数`，返回 `superseded_reconnect`。
  重连不再遍历、改写历史指令，因此重连工作量是 O(待补音高数)，
  与历史指令数、历史连接数无关。若以后又要允许“已取代”记录再被改写，
  才需要额外存储。
- 放行时按 `seq` 排序：连接代际匹配且已连接才送入模拟音源；旧连接指令在
  新音源已连接时标记 `rejected_stale`，不会在新连接“补放”。
- 查询 `/api/source/commands` 在锁内一次性取定连接代数并据此派生全部状态，
  结果附带 `snapshot_status.connection_no` 和 `connection_revision`，
  所以与重连并发时整份结果只会是切换前或切换后的状态，不会前后混排。
- `reconnect_work` 报告本次重连遍历了多少历史记录（当前恒为 0）；
  演示脚本用它对比两种历史规模。
- 服务为内存态，`POST /api/reset` 可随时回到干净状态。

## 已做的核对与试跑

在交付前实际执行了（本沙箱用临时 venv 安装依赖；标准环境去掉临时 Python 路径即可）：

```bash
python -m compileall -q app scripts tests
python -m unittest discover -s tests -v          # 7 项，全部通过
uvicorn app.main:app --host 127.0.0.1 --port 8011
python scripts/demo.py --base-url http://127.0.0.1:8011
```

结果：

- Python 编译检查通过。
- 7 个 FastAPI/API 行为测试全部通过，包括新增的：
  重连后立即派生 `superseded_reconnect`、旧连接暂扣指令点名放行只得
  `rejected_stale`、两种历史规模下重连访问记录数相同。
- 端到端演示 6 组场景全部通过（本次运行 55 项断言），覆盖：
  按下时固定音高、换调不影响已按键、双键盘同音高引用计数、超 MIDI 范围静音、
  暂扣 4 条指令并按 `[1,2,3,4]` 顺序送达、重连快照恢复 `[60]`、
  旧 `conn-1` 指令被拒绝、新 `conn-2` 指令按序生效、
  断开时弹奏后重连立刻显示 `superseded_reconnect`，以及下面的规模对比。
- **实测状态切换与规模对比**（`scripts/demo.py` 场景 6，两次都只有 1 个待补音高、
  2 条断开期间即时指令）：

  | 历史规模 | 指令总数 | 连接总数 | 重连遍历指令记录 | 重连遍历连接记录 |
  | --- | --- | --- | --- | --- |
  | 小 | 4 | 2 | 0 | 0 |
  | 大 | 8004 | 82 | 0 | 0 |

  两次 `superseded_count` 都是 2、`snapshot_note_on` 都只有 pitch 72，
  说明待补音数相同时，重连访问量不随历史连接数或指令数增长。
- 另用多线程并发发查询 + 反复重连（300 次）做了压力核对：
  查询结果中同一批记录的 `disconnected`/`superseded_reconnect` 没有出现混排，
  0 次不一致。
- 另外用 curl 验证了 query 参数形式的按键/移调/放行和空请求体放行。
- `/openapi.json`、`/docs` 均返回 200；OpenAPI 版本 1.1.0，含 6 个分组标签。
- `docker-compose.yml` 已用 YAML 解析检查服务、端口、健康检查和 demo profile。

## 限制 / 未完成项

- 按题目要求使用的是**本地模拟音源**，没有连接真实 MIDI 硬件，也没有输出真实音频。
- 状态保存在进程内存中，未接数据库或持久化卷；重启服务会重置（审计历史会随之清空）。
- 没有加鉴权；定位是本地演练 API。
- 当前沙箱环境没有 `docker`/`podman` 可执行程序或容器守护进程（也没有
  user namespace 权限），因此我**没有**在此环境实际执行
  `docker compose up --build`；已完成镜像/Compose 定义、YAML 解析检查和本地等价
  Uvicorn + 演示试跑。在装有 Docker Compose 的机器上可直接使用上面的命令，
  并在 <http://localhost:8000/docs> 点开 Try it out 按“断开 → 弹奏 → 重连 → 查指令”
  顺序演示。
- `superseded_reconnect` 由连接代数派生，因此一旦某条 `disconnected` 记录被重连
  取代，就不再保留它“之后又发生了什么”的独立状态；目前的需求不需要该信息。
- `reconnect_work` 的扫描计数是给这条演示/回归用的轻量埋点（`CountedList`），
  生产代码若不需要可去掉。
