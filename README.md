# Multi-device file manager（多文件管理器？）

[![Python](https://img.shields.io/badge/Python-3.11-blue.svg)]()
[![Nodes](https://img.shields.io/badge/Nodes-any%20HTTP%20chunk%20server-brightgreen.svg)]()
[![Log](https://img.shields.io/badge/DEVLOG-开发日志-orange.svg)](DEVLOG.md)
[![License](https://img.shields.io/badge/LICENSE-0BSD-blue.svg)](LICENSE)

> [!NOTE]
> 这一版带了 **2 副本 + 本机 XOR parity 的 hedge 读**、节点端 **`/convert`（清洗）** 和 **`/clip`（CLIP 图像向量，ONNX Runtime）**。

Multi-device file manager 是一个 mini 分布式文件系统：把旧手机（或任何能跑 HTTP chunk server 的机器）当 chunk 存储节点，PC 上用一个 Python CLI 管。它按 DeepSeek **3FS vnext 论文**的思路做的「3FS-lite」——为 AI 数据管线（数据集分发、训练就绪的 `.pt` chunk）和闲置设备扩容而设计。主要特性：

- 性能与易用性
  - **分离式架构（Disaggregated）**：PC 端 SQLite 管元数据（`files` / `file_chunks` / `chunks` / `replicas` / `links`）；每个节点是一个 **HTTP chunk server**（现在的实现是 Android APK，`:8788`），PC 通过 adb forward 或 WiFi 直连。
  - **内容寻址 chunk**：固定 512 KiB，chunk id = **sha256** → 天然去重 + 读回校验。
  - **容错**：默认每个 chunk **2 副本**（`PHONEFS_REPL=1`）；本机另存 **2+1 XOR parity**（`parity/<cid>.bin`），读时 hedged 向两路各要半片，谁先到就用谁 + parity 重建。
  - **高吞吐 I/O**：`/batch` 一个请求塞多个 chunk（默认 4），每链路 4 个 worker，`get` 8 线程预取；`probe` 按实测写速度给链路分级（A/B/C），自适应权重；`get` 读任意副本（read-any）。
  - **一个 CLI**：`put / get / ls / rm / gc / scrub / repair / probe / where`。

- 多种负载
  - **数据集分发 / 训练就绪**：jpg → 512 q90 → `.pt` chunk（`jpegs/names/size/quality/count/chunk`），直接从 phonefs 拉数据、内存里打包完给训练。
  - **数据集清洗**：主力是 **PC**（cosflow：固定文件夹 clean + CLIP 筛选 + inpaint 都在本机做）；手机只是辅助 —— 存/传数据，外加 `/convert`、`/clip` 两个便捷小端点。
  - **去重 / 校验**：`put` 自动 dedupe，`scrub` 全量 sha256 校验。
  - **手机端小工具**（当前 APK 实现，辅助）：`/convert`（EXIF 转正 → min-side 320 → 中心裁方 → 512 → JPEG q90）、`/clip`（CLIP ViT-B/32 图像编码，512 维 float32）。
  - **普通文件存储**：`put` 任意文件，默认 **zstd** 压缩（level 3；压不动就原样存），`--no-zstd` 可关 —— 硬盘快满，默认省地方（文本 ~2.7–3.0×）。

```
                           PC: phonefs.py (CLI)
        ┌────────────────────────────────────────────┐
        │  meta.db (SQLite, WAL)                     │
        │   files / file_chunks / chunks / replicas  │
        │   links (tier) / nodes                     │
        │  parity/<cid>.bin   ← 2+1 XOR parity       │
        └──────────┬──────────────────────┬──────────┘
        HTTP :8787 (adb forward)     HTTP :8788 (WiFi) / :8789 (adb forward)
                   │                      │
        ┌──────────▼────────┐   ┌─────────▼─────────┐
        │  Tablet (Android 14)│   │ Huawei (Android 10)│
        │  APK chunk server   │   │ APK chunk server   │
        │  /sdcard/Android/data/com.yu.phonefs/files/chunks │
        └────────────────────┘   └────────────────────┘
```

## Documentation

* [开发日志（DEVLOG，全部实测记录）](DEVLOG.md)
* [CLI 主程序 phonefs.py](phonefs.py)
* [Android APK 源码](apk/src/com/yu/phonefs/MainActivity.java) · [构建脚本](apk/build.sh)
* [MCP server](phonefs_mcp.py) · [GUI](phonefs_gui.py)
* cosflow 清洗管线（不在本仓库）— 固定文件夹 clean + CLIP + inpaint
* 3FS 学习笔记（不在本仓库）— 从 3FS 学到的设计

更细的实测数据、踩坑和 bug 记录都在 [DEVLOG.md](DEVLOG.md)。

## Performance

### 1. Data-path throughput

| 路径 | 实测 |
|---|---:|
| adb push / exec-out cat（旧路径） | 29.9 / 18.2 MB/s |
| HTTP 单请求 PUT / GET | 27.7 / 34.0 MB/s |
| HTTP `/batch` 16 chunks/req，USB | 22 MB/s |
| 两条链路 batch PUT（USB + WiFi） | 37–42 MB/s |
| **双路 EC hedged read（8 workers）** | **62.7 MB/s**（64MB → 1.07s） |
| 2 副本 put 200MB（400 chunks ×2 台） | 16.7s |
| get 200MB（两路都在） | 4.83s（~43 MB/s） |
| get 200MB（只剩华为 WiFi） | 10.68s |

### 2. Dataset readiness（计时演练）

300 个文件（238.7 MB / 612 chunks）从 phonefs 拉回、拼回 jpg、打成训练 `.pt`：
**fetch 4.0s（60.3 MB/s，16 线程） + pack 5.5s → 共 9.5s**（`_ready_drill_fast.py`；落盘版 14.0s）。
中途同时存 300 个新文件的混合演练：fetch 12.1s，上传 24.3s，墙钟 24.4s。
按 scp 到训练机的 6.6 MB/s 算，加上传输约 45–50s 数据可开始训练。

### 3. Extreme scenarios

| 场景 | 结果 |
|---|---|
| 一台手机离线（2 副本之后） | **600 / 600 files 可读**，1252 chunks 13.7s（35.9 MB/s）；单副本时代只有 51.2% |
| 一个 chunk 被改 64 字节 | `_read_chunk` 立刻返回 None（sha 不对），`scrub` → `1252 checked, 1 bad`；PUT 原字节可恢复 |
| put 中途设备挂了 | `put 未完成: … 25/100 组没传上 — 文件未登记`；重跑同一 put 16.7s 补齐（内容寻址幂等） |
| 读中途设备拔掉 | 用剩下那台的副本走 hedge 可读完（10.68s）；adb forward 层掉线时需要重加 forward |
| 电脑断电（对，真的） | 重启后 `meta.db integrity_check = ok`，601 files / 1652 chunks / 3304 replicas 一致 |

## Check out source code

（还没有 git 仓库，目录即仓库）

```
phonefs/
├── phonefs.py                  # CLI / 元数据 / 调度（核心）
├── meta.db                     # SQLite metadata (WAL)
├── parity/                     # 本地 2+1 XOR parity 片
├── apk/                        # Android chunk server
│   ├── src/com/yu/phonefs/MainActivity.java
│   ├── build.sh
│   └── build/phonefs.apk
├── phonefs_mcp.py / phonefs_gui.py
├── DEVLOG.md                   # 开发日志
└── _*.py                       # 测试 / 演练脚本
```

## Install dependencies

- **PC**：Windows 10/11 + Python 3.11。核心只用标准库；`put` 默认走 zstd 压缩 → 需要 `zstandard`（`--no-zstd` 则不用）；cosflow 的 CLIP/inpaint 还需要 pillow、numpy、torch、diffusers 等。
- **节点（当前 Android APK 实现）**：Android 6.0+（minSdk 23），targetSdk 34，**arm64**（`/clip` 的 ONNX Runtime 只打了 arm64-v8a 的 so）。接口只是 HTTP chunk API —— 换 iPhone / 另一台电脑，只需要实现同一套端点。
- **工具**：adb（platform-tools）。
- **构建 APK**：JDK 17、Android **build-tools 34**（d8 要能读 Java 17 class）、`android.jar`（API 29）、`onnxruntime-android.aar`。

```bash
py -3.11 -m pip install zstandard
```

## Build

### Android APK

```bash
# WSL 里跑构建脚本：javac → d8 → aapt2 link → zip 加 classes.dex + lib/arm64-v8a/*.so → zipalign → apksigner
wsl -e bash -lc "bash /mnt/d/work/phonefs/apk/build.sh"
# → apk/build/phonefs.apk（约 34.5MB，含 onnxruntime.so）
```

- `AndroidManifest.xml` 的 `<application>` 需要 `android:extractNativeLibs="true"`（否则 ORT 的 .so 加载不了）。
- `build.sh` 的 javac/d8 classpath 要带 `ort_classes.jar`（从 `onnxruntime-android.aar` 里抽的 classes.jar + jni/arm64-v8a）。
- `/clip` 模型：把 `clip_vision.onnx` + `clip_vision.onnx.data` 推到 `/sdcard/Android/data/com.yu.phonefs/files/`。

### Install

```bash
adb install -r apk/build/phonefs.apk
# MIUI 拒绝（INSTALL_FAILED_USER_RESTRICTED）时：
#   adb push apk/build/phonefs.apk /sdcard/phonefs.apk
#   adb shell am start -a android.intent.action.INSTALL_PACKAGE -d file:///sdcard/phonefs.apk
adb -s <serial-a> forward tcp:8787 tcp:8788
adb -s <serial-b> forward tcp:8789 tcp:8788
```

APP 里点「启动服务（8788 端口）」（onCreate 会自动起），状态显示「运行中 · 端口 8788 / 存储目录 / 剩余空间」。

## Configuration and deployment

环境变量：

| 变量 | 默认 | 说明 |
|---|---:|---|
| `PHONEFS_TRANSPORT` | `adb` | `http` 走 APK chunk server；`adb` 走 push/exec-out 老路径 |
| `PHONEFS_HTTP` | `http://127.0.0.1:8787` | 逗号分隔的 base URL 列表（adb forward 或 `http://<phone-ip>:8788`） |
| `PHONEFS_WORKERS` | 4 | 每条链路并发 worker 数 |
| `PHONEFS_GET_WORKERS` | 8 | get 并发预取线程数 |
| `PHONEFS_BATCH` | 4 | 每个 `/batch` 请求的 chunk 数 |
| `PHONEFS_EC_TIMEOUT` | 1.0 | EC hedge 读的 timeout（秒） |
| `PHONEFS_REPL` | 1 | 1 = 2 副本（默认）；0 = 旧的按权重分配 |

典型流程（Windows cmd 风格）：

```bat
set PHONEFS_TRANSPORT=http
set PHONEFS_HTTP=http://127.0.0.1:8787,http://127.0.0.1:8789
py -3.11 phonefs.py status
py -3.11 phonefs.py connect --mb 8        :: ping + probe(测速) → links.tier
py -3.11 phonefs.py put D:\x.jpg --name x          :: 默认 zstd(3) 压缩
py -3.11 phonefs.py get x D:\x.out
```

> `replicas.node` / `links.name` 存的是 **base URL**。换路之后（比如华为 WiFi ↔ adb forward 换了端口）要 `UPDATE replicas SET node=新 URL WHERE node=旧 URL`，否则 `where` 和 `repair` 会认不出节点。

### APK HTTP API

| 端点 | 说明 |
|---|---|
| `GET /ping` | `pong` |
| `GET /stat` | `{"root","free","chunks"}` |
| `GET /list` | chunk id 每行一个 |
| `GET/PUT/DELETE /chunk/<sha256>` | chunk 读写删（PUT 校验 sha）；`?half=0|1` 取半片（EC hedge 用） |
| `PUT /batch` | 头 `X-Ids` / `X-Sizes` + 拼接 body，一个请求写多块 |
| `POST /convert` | jpeg → cleanConv（EXIF→min-side 320→中心裁方 512→q90），返回 jpeg |
| `GET /convertfile?p=...` | 同上，从手机本地文件读（需在 app files 目录下） |
| `POST /clip` | jpeg → 512 个 float32（CLIP ViT-B/32 image embedding，ORT） |

## Usage

```
py -3.11 phonefs.py status
py -3.11 phonefs.py put <file> [--name NAME] [--force] [--zstd [LEVEL]] [--no-zstd]
py -3.11 phonefs.py ls
py -3.11 phonefs.py get <name> [out] [--no-ec]
py -3.11 phonefs.py rm <name>
py -3.11 phonefs.py gc [--grace SECONDS]
py -3.11 phonefs.py scrub [--sample N]
py -3.11 phonefs.py repair
py -3.11 phonefs.py probe [--mb 16]
py -3.11 phonefs.py connect [--mb 8]
py -3.11 phonefs.py where <name>
py -3.11 phonefs.py discover [--timeout 3]
```

- `rm` 只把文件标 recycled，`gc` 才真删无引用 chunk（并顺手删本机 parity）；`gc` 还会扫各台 `/list` 的孤儿块。
- `put` 默认 2 副本（`REPL`）；一台传失败 → 整体失败、文件**不登记** → 重跑同一 put 即可补齐（内容寻址幂等）。
- `scrub` 逐 chunk sha256 验证；`repair` 缺副本时从有货的节点补一份（HTTP 走 `/batch`）。
- `put` **默认压缩**：zstd level 3（`--zstd N` 调 level、`--no-zstd` 关）；压不动（<5% 收益）就原样存，`codec` 记在 `files.codec`，`get` 自动解。

## Roadmap

- **PC 端也当 chunk server**：同一套 HTTP chunk API，像手机那样给 PC 开一个节点（PC 既是元数据/CLI，也能当存储节点）。手头没有第二台电脑可测 —— **等过年回家测**。
- **iPhone 节点**：要是有 iPhone，那肯定就是存储主力（同样实现这套 HTTP chunk API 即可）。
- 3FS 里还没搬的：BIBD chain table（代码留底、注释掉）、CRAQ 强一致、LRU 逐出。

## Report issues

直接在会话里说，或记到 [DEVLOG.md](DEVLOG.md)。

## License

Multi-device file manager is released under the [0BSD License](LICENSE).
