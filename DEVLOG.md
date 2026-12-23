# phonefs — 3FS-lite（把旧手机当 chunk 存储节点）

目标：把两台旧手机（Huawei nova 5i Pro · 红米 Note 4 MTK）当外置存储，PC 端一个 Python CLI 管；
做法「抄」DeepSeek **3FS vnext 系统论文**（2026-12-18, `D:\work\pdf\3fs_vnext_2026-12-18.pdf`）的几招。

## 状态（2026-12-22 v0.1 MVP 已跑通）

- 节点：**Huawei nova 5i Pro** `SPN-AL00`，serial `H8BGL21406000011`，Android 10，`/data/media` 111 GB，剩 ~14.9 GB
- 传输：**adb (USB)** —— `adb push` / `adb exec-out cat`
- 元数据：`D:\work\phonefs\meta.db`（SQLite，WAL）
- 手机端：`/sdcard/phonefs/chunks/<sha256>`（512 KiB 一个 chunk，扁平目录）

已测：put / ls / get / rm / gc / scrub / status（repair 写了没怎么测）
- put 一个 278 KB jpg → 1 chunk ✓ get 回来 sha 一致 ✓
- put 1.3 MB 随机文件 → 3 chunks；再 put 同名内容不同名字 → **0 upload, 3 dedupe** ✓
- rm → gc：无引用的 chunk 才真删（共享 chunk 不删）✓ phone 上 chunks 目录清空 ✓
- scrub：sha256 校验 ✓

## 抄 3FS 的对照表

| 3FS (论文) | phonefs |
|---|---|
| 512 KiB 默认 chunk size | `CHUNK = 512*1024` |
| 内容寻址 / 校验 | chunk id = **sha256**（读回校验）|
| Metadata service（FoundationDB 事务）| SQLite `meta.db`：`files` / `file_chunks` / `chunks` / `replicas` / `nodes` |
| chain 副本 + CRAQ read-any | `replicas` 表；put 发到所有在线手机（现在 1 台 → 1 副本）；get 按 replica 顺序试读，sha 对了才收 |
| recycle + 后台 GC | `rm` 只 `state='recycled'`；`gc` 删无引用 chunk（`--grace` 秒）|
| scrub | `scrub` 重新 sha256 校验 |
| 故障恢复 | `repair`：缺副本的 chunk 从有货的节点补一份 |
| EC（2+1 / 4+2）、BIBD 链、LRU、FUSE 旁路、data-decoupled USRBIO | **TODO** |

## 用法（在 D:\work\phonefs 下）

```
py -3.11 phonefs.py status
py -3.11 phonefs.py put <file> [--name NAME] [--force]
py -3.11 phonefs.py ls
py -3.11 phonefs.py get <name> <out>
py -3.11 phonefs.py rm <name>
py -3.11 phonefs.py gc [--grace SECONDS]
py -3.11 phonefs.py scrub [--sample N]
py -3.11 phonefs.py repair
```

## 下一步
- **APK 客户端**：手机端 HTTP chunk server（:8787）+ `adb reverse tcp:8787 tcp:8787` 走 USB；或 WiFi。现在用 adb push 每 chunk 一次，大文件慢（批量 push 会好点）
- 红米 Note 4 上线 → 2 副本 / BIBD 链 / CRAQ
- EC（2+1 → 1.5× 开销）代替 2 副本
- LRU 逐出（last_access）
- 照片：JXL（`jxlpack.py`，lossless_jpeg 1.18× 可逆）

## 相关
- `D:\work\_tools\jxlpack.py` — 图像 7z→JXL 重打包
- `D:\work\research\CPU_FORGE_TECHNICAL_REPORT.md`

## 测速分级（2026-12-22 晚，雨的点子）
- phonefs probe --mb 16：对每个 HTTP_BASE 测 **PUT** 和 **GET** 速度（随机数据，测完 DELETE），结果存 SQLite links(name, wr_mbs, rd_mbs, tier, probed_at)
- 分级：**A** write ≥15 MB/s（热数据/主副本）· **B** ≥3（普通）· **C** <3（只当慢速归档，put 时排除）
- 首次 put 时 links 为空 → 自动先 probe
- 实测：USB forward 11.7 MB/s 写 / 16.0 读 → **tier B**；WiFi 当时掉线 → tier C（被排除）
- 若多条可用链路（>1）：put 用 ThreadPoolExecutor 并发轮询上传
- APK 已加 WifiLock（FULL_HIGH_PERF）+ PARTIAL_WAKE_LOCK

- `phonefs connect [--mb 8]`: 连接握手 = 每条链路 /ping 测 RTT + 当场发测速数据（probe）→ 分级；不用等第一次 put。实测: USB 18ms / WiFi 热点 1321ms；写 13.5 / 5.4 MB/s，都是 tier B

- 每次 `connect` 握手都会重新测速并覆盖 links 的 tier（不是只第一次）。无鉴权：都是自己设备/自家热点，APK 监听 0.0.0.0:8788 别在公共 WiFi 上开就行。

- 测速（64MB, 2026-12-22）: adb push 29.9; adb exec-out cat 18.2; HTTP 单请求 PUT 27.7 / GET 34.0; HTTP 512K×128 12.5/13.5; **HTTP /batch 16 chunk/req USB 22 MB/s**; USB+WiFi 双路 batch **37 MB/s** (64MB 1.8s) → per-request 开销是大头，batch 补回大半。

- 加权分配+去尾（雨）：put 的 group 按 links.wr_mbs 加权轮转（cycle），最后 n 个 group 只给最快链路（tail->fastest）；probe 的 PUT 也改用 batch 测（反映实际传输）。实测（64MB, 8 groups）: USB 24.5 MB/s(tier A) / WiFi 4.7(tier B) -> assign=[0,0,0,0,0,1,0,0], 2.6s；此前无权重并发 1.8s —— 加权+去尾这次没更快（WiFi 太慢，给它1组也要1.7s）。

- work-stealing：每个链路一个 deque；空了就从别人队列的**尾巴** pop 一个 group 来做。实测 64MB: 单向偷(快偷慢)=未触发 2.6s; 放开偷(WiFi做完自己1组后偷了USB 1组)=2.1s; 无权重动态队列 1.8s。=> 保留放开偷。

- 自适应权重：put 完后按本轮各链路实测吞吐 EMA(0.5) 回写 links.wr_mbs。实测 3 轮 64MB：WiFi 4.7→8.7→10.3→7.7，USB 24.5→25.0→25.2→24.0；assign 随之变化 [0,0,0,0,0,1,0,0] → [0,0,0,1,0,0,0,0] → [0,0,1,0,0,1,0,0]；用时 2.1/2.2/3.4s。

- KV 查表: SQLite replicas(chunk,node,path,ok) 主键 (chunk,node) 就是 chunk->节点 的 KV；phonefs where <文件名|chunk前缀> 一次查 files->file_chunks->replicas，不用逐设备问。

- EC 当 straggler hedge 用（雨的点子）: ec.py 2+1 原型 — 512K -> D0/D1(各256K) + P=D0 XOR D1；丢任1片 XOR 还原。4500U 实测: encode 0.42ms, recover 0.23–0.45ms（numpy）。等红米上线可把 D0/D1 分放两台手机，P 放 PC。

- EC hedged read 接上 get：put 时给整 512K chunk 写 parity/<cid>.bin (P=D0 xor D1, 256K, 本机)；APK 支持 GET /chunk/<id>?half=0|1；get 每 chunk 开两个线程：D0 走 link0(USB)、D1 走 link1(WiFi)，**谁先到就用谁 + parity XOR 算另一半**（~0.3ms），不等另一路。失败回退普通读；--no-ec 可关；PHONEFS_EC_TIMEOUT 默认 1.0s。实测 4MB/8chunk: 主流程 0.29s；把 link1 设成黑洞(192.0.2.1, timeout 0.6) 仍 0.05s/chunk 成功且 sha 一致。gc 会删 parity。

- Windows 客户端: phonefs_gui.py (tkinter) + phonefs_gui.bat。传输模式 adb/http 可切、http 地址可编；按钮 connect/status/put/get/rm/gc/scrub/刷新；双击行 = get。http 且含 127.0.0.1:8787 时自动 adb forward。

- Python API: phonefs_api.PhoneFS(http=...) -> .connect()/.status()/.ls()/.exists()/.put(path,name)/.get(name,out)/.where()/.rm()/.gc()/.scrub()/.probe()/.repair()（返回 Python 值，不打印 CLI 文本）。
- MCP 插件（给 AI）: phonefs_mcp.py — stdio JSON-RPC，tools: phonefs_ls/status/connect/put/get/where/rm/gc/scrub。配置命令: py -3.11 D:\work\phonefs\phonefs_mcp.py，env PHONEFS_HTTP=... 已测 initialize/tools/list/tools/call 通。

- 带宽饱和测试 (64MB, USB, /batch 16-chunk): 1 线程 21.4 MB/s; 2→29.7; 4→33.2; 8→32.8; 16→33.6 MB/s ⇒ ~33.5 封顶 (USB2.0 480Mbps 实际批量极限 ~55%). 4 线程 × 16-chunk batch 也 31.6。已把 PHONEFS_WORKERS 默认 4（每条链路 4 个并发 worker，同一 deque 抢 group）。phonefs put 64MB: 1 worker 3.7s → 4 workers 2.6s (含 sha/parity/DB)。

## 2026-12-23 晚些：局域网发现 + P2P 探路结论（收摊）
- mDNS 发现已实现: 安卓 NsdManager 注册 _phonefs._tcp (端口 8788); PC 侧 phonefs.py discover (zeroconf) / PHONEFS_HTTP=auto → 自动拿 http://ip:8788 当 HTTP_BASES。同校园网实测 pong 40ms。
- WiFi Direct (安卓 createGroup→GO): PC netsh 连 DIRECT-ZM-nova 5i Pro 得 192.168.49.227, ping 3ms, TCP 8788 OK (15ms), HTTP 200; 4线程64MB 12.0 MB/s。**但 Windows 因为 DIRECT 没互联网，过几秒自动切回 14-A512** → 不作产品路径。
  （之前误判 "ICMP通TCP不通" 是因为测的时候 Windows 已切回校园网。）
- LocalOnlyHotspot (Android 8+): 需 location_mode=3 + FINE_LOCATION; SSID AndroidShare_xxxx 随机, wlan0 192.168.43.1; PC 得 192.168.43.128 ping 3ms; UDP echo 4-7ms 通. 同样有 Windows 自动切回的问题 → 不走。
- WinRT WiFiDirectDevice 枚举 Android GO: count 0 (看不到)。
- WinRT WiFiDirectAdvertisementPublisher (PC 当广告主, legacy SSID phonefs-pc): Android discoverPeers 能看到 DESKTOP-K05F44Q → connect(WPS PBC) onSuccess → wpa_supplicant WAIT_PEER_CONNECT timeout（SupportedConfigurationMethods 空, PowerShell 加不进 PushButton）→ 未通。
- APK 现在有开关: 文件 loh.flag → 开 LocalOnlyHotspot; p2p.flag → createGroup; p2p.cmd = discover|connect <mac> → P2P discover/connect。默认都没有 → 只跑 HTTP server + NSD。
- 结论: 不动用户网络的仅 USB adb (33.5, +同网WiFi 49.9) 与 同网 mDNS (校园 10.5)。热点/P2P/LOH 都是实验，不进产品。

## 2026-12-23 训练侧：读的并发/预取 + checkpoint 去重
- cmd_get (HTTP): 有界窗口并发预取 — ThreadPoolExecutor, W = PHONEFS_GET_WORKERS 默认 8, pending 窗口 2W; 按 seq 顺序写 .phonefs.part → os.replace. adb transport 保持顺序读。
- 读性能 (64MB/128 chunks, 同一热点 WiFi base http://192.168.137.207:8788):
  workers 1 → 10.77s (6.2 MB/s); 4 → 4.46s (15.0); 8 → 3.10s (21.6); 16 → 3.47s (19.3)。sha 全对。
- 双 base (USB forward 127.0.0.1:8787 + 热点 192.168.137.207:8788) + EC hedged read: w4 1.20s; **w8 1.07s (62.7 MB/s)**; w16 1.10s。
- checkpoint 去重: 改 3 个字节 (3 个 chunk) 的副本 put 成新名字 → "3 new uploaded, 125 dedupe" in 0.2s (128 chunks 64MB)。content-addressed chunk 天然去重已生效。
- 结论: 训练 reading 路径 done (get 并发预取 + EC hedge)；读能跑到 ~63 MB/s (双链路)。

## 2026-12-23 下午：zstd 压缩 + 写路径提速
- put --zstd [level] (默认 level 3, 可选 1/9/19): 整文件 zstd -> 若压缩后 <95% 才存压缩版, files.codec='zstd' (db 迁移 ADD COLUMN codec); 否则自动 fallback 存 raw. get 按 codec 解压后再 os.replace.
- 比例/速度: 1.35MB 文本语料 (pdf txt 拼接) -> 457,451 B = 2.96x; 压缩 151 MB/s, 解压 677 MB/s; level1 2.54x/109, level9 3.29x/34, level19 3.58x/3. 随机数据 1.00x (不存); f32 gaussian 权重仅 1.08x; 重复文本 64MB -> 140x (合成上限).
- 写提速: PHONEFS_BATCH 可调, 默认 16->4 (更细粒度减少 tail). 64MB dual-base put: BS16 2.4s / BS8 1.8 / BS4 1.9 / BS2 1.6; 第二轮 BS2 1.7 / BS4 1.7 / BS1 1.9. 单链路 USB BS16 2.9 -> BS4 2.5.
- EC parity 计算从"全部上传完之后"搬进 worker 成功分支 (和下一组上传重叠), 64MB dual put 1.7 -> 1.6s (42 MB/s).
- 修 --force: 旧文件进 recycle 时名字改成 "name (recycled id)" (files.name 有 UNIQUE, 以前会 UNIQUE 冲突).
- 清理: 18 files / 1410 chunks freed 0.74GB, 本地 .bin 删完.

## 2026-12-23 14:00-14:10：真实数据集压缩验证 + 收尾
- 真实训练 parquet (sujvji/*/data/train-*.parquet, text 列) 的 UTF-8 文本 64MB: zstd level3 2.73x, 压缩 150 MB/s; level9 3.00x/27 MB/s; 解压 577 MB/s. 整个 parquet 文件本身只 1.15x (已压缩过) -> 压文本列前先解出来才划算.
- 端到端: 64MB 真实文本 put --zstd -> 48 chunks (24.5MB) in 1.3s (含压缩, ~51.6 MB/s 有效); get/decompress 0.70s (~95.9 MB/s) sha 对. 对比 raw 64MB put 1.6s / get 1.20s.
- fallback 验证: 4MB random put --zstd -> "[zstd] 1.00x not worth, store raw", codec='' ; get sha 对.
- PHONEFS_WORKERS sweep dual BS4: W8 1.7s, W2 1.5s, W4 1.7s (噪声内, 默认4即可).
- 全清: files 0.

## 2026-12-23 16:20 换上 Redmi Note 4 (Android 6, MT6797M) + probe 并发化
- MIUI 8 不允许 adb install (INSTALL_FAILED_USER_RESTRICTED), pm grant 也不行, input tap/swipe/key 全被挡 (USB调试安全设置). 解: adb push 到 /sdcard/phonefs.apk 后 am start -a android.intent.action.INSTALL_PACKAGE -d file:///sdcard/phonefs.apk → 系统安装器 "正在安装→完成" (com.google.android.packageinstaller). adb forward + HTTP pong OK on Android 6.
- 速度: adb push 3.7 MB/s, exec-out cat 4.4; dd /sdcard 98 MB/s -> 不是存储, 是 musb-hdrc USB 慢. phonefs put 4-worker 6.1 MB/s, get 8-worker 8.9 MB/s (并发能拉 1.6-2x).
- cmd_probe HTTP 分支改并发: write 用 PHONEFS_BATCH/PHONEFS_WORKERS 线程池 (同 put), read 用 PHONEFS_GET_WORKERS; 替代原来的单连接循环. 重测 Redmi: write 6.8 / read 7.9 → tier B (原来单连接 2.8/3.4 判 C).

## 2026-12-23 16:48 双机并发 (红米 USB + 华为 WiFi 热点)
- probe: 红米USB w7.0/r8.8 tierB; 华为WiFi w13.8/r17.8 tierB
- 64MB put (权重 1:2 分配, done=[11,21]组): 3.6s -> 17.8 MB/s; 分片落地 红米44 + 华为84 = 128
- 64MB get: 2.14s -> 31.3 MB/s (sha ok) — 两台是不同 store, EC hedge 仍能靠本机 parity 用任一 store 的半片拼回
- 与单台对比: 红米 6.1/8.9; 两台加起来 put ~86% of sum, get 超过 sum (半片+parity)
- 修 bug: cmd_gc 的 DELETE 用 _http 只删到第一个 base → 华为剩 84 chunks 孤儿; 改 for _b in HTTP_BASES 全删, 16MB 双机 put→rm→gc→两边 chunks 0 验证

## 2026-12-23 17:40 把 cos-data-pipeline clean.py 的步骤合并进手机 /convert
- 手机 cleanConv: EXIF orientation 转正 -> min-side<320 拒 (HTTP 422) -> 中心裁方 -> 512 -> JPEG q90 (原 /convert = 全图直接 resize 512 BILINEAR).
- 验证: EXIF Orientation=6 的 1024x512 左红右蓝图 -> 输出 512x512 top red / bottom blue (转正正确); 200x200 -> 422; 24 张正常图 512x512, avg 54.6KB (从 56.7).
- 速度: 平板 /convertfile 1t 24.4 / 4t 69.7 / 8t 73.6 张/s; 华为 4t 40.5. (clean 合并后没变慢)
- 还没搬的: md5 去重 / manifest (状态性, 留在 PC orchestrator); LANCZOS Android 没有(用 createScaledBitmap filter=true 双线性).

## 2026-12-23 18:20 SD1.5 inpainting 去水印/马赛克 (iGPU)
- 模型: ModelScope AI-ModelScope/stable-diffusion-inpainting fp16 -> D:\work\phonefs\_sdinpaint (hf-mirror 1MB/s, 魔搭 38MB/s). 跑在 D:\work\venv_dml (torch 2.4.1 + torch_directml 0.2.5; 装了 diffusers 0.32.2).
- _sdinpaint_dml.py: 水印 (mask=手画矩形) 20步512 -> 176s (CPU fp32 414s); 结果 _wm_after512_dml.png. 水印干净消失.
- _sdinpaint_dml2.py: 自己打的 16px 马赛克 (胸口) -> 159s; 整体过得去, 细节崩 (手套手指糊成一坨). _mos2_*.png
- 样本估计: bili 53624 (57%) 无水印; 非bili 40840 ~20-25% 有微博水印 -> 全体 ~9-10% (~9000张). 9000*176s ~ 19天.
- 还没做: 自动水印检测/mask, 自动马赛克检测, 批量.

## 2026-12-23 18:40 CLIP 搬到手机: /clip 端点 (ORT Android)
- 模型: openai-mirror/clip-vit-base-patch32 (ModelScope, 605MB) -> _clip\; 导出 vision encoder ONNX (opset17; clip_vision.onnx 99KB + clip_vision.onnx.data 351MB 外置权重) -> push 到 files/ 下.
- APK: onnxruntime-android 1.31.1 aar (55MB; classes.jar + lib/arm64-v8a/libonnxruntime*.so). build.sh: javac/d8 加 ort_classes.jar; 需要 build-tools android-14 (d8 才能读 Java17 字节码) + manifest extractNativeLibs=true. APK 34.5MB.
- POST /clip (jpeg bytes) -> float32[512] little-endian. 预处理: 短边缩到224 -> 中心裁224 -> CLIP mean/std. Java: OrtSession 单例, intraop 4.
- 实测华为 (Kirin810, USB): 8/8 top-1 与 torch 参考一致; embedding cos 0.928 (预处理差异: 我们双线性 vs PIL); 0.25s/张 (首次 0.9s 含session加载).
- 文本 embedding 在 PC 上用 torch CLIP text_model -> eos -> text_projection 算 (4 类 zero-shot).
- 平板当时不在 adb 上, 未测.

## 2026-12-23 19:05 自动 mask 检测 + cosflow v2 + pack_pt (全搞了)
- _wm_detect: rapidocr_onnxruntime 1.4.4 (清华源装) 读水印 "@coser小梦酱" score 1.0, box (199,247)-(311,267) → mask(box+6px). 含 '@' 的文本行即命中.
- ⚠️ 修正旧估计: OCR 抽 60 张 → 29/60 = 48% 有 '@' 水印 (bili_ 也有!) → 45,000 张 × 176s ≈ 92 天 (不是 19 天).
- cosflow v2: --clip (clip_classify.py: 4类 zero-shot: 0 人像/1 文字图/2 拼贴/3 非人物, 非0→reject), --inpaint (wm_detect→mask→venv_dml sd_inpaint_run.py→覆盖 out); 实测 --inpaint on 006GBLm…: 自动检测→170.4s rc0→水印无 (薄 mask 时 SD 生成有点小白块瑕疵; 之前手画大 mask 的版本更干净).
- pack_pt.py: out\*.jpg → pt\chunk_XX.pt (dict: jpegs/names/size/quality/count/chunk, 同 _mk_sr512_chunk) + split.json (seed 20240101, val 0.1). 1张测通.
- CLIP 验证: 人像→0, 手机截图→1 (文字图), 拼贴→2; 非人物类没找到样本未测. 平板掉线没测 /clip 速度.
- phonefs links 删了旧校园网 10.253.72.151 那一行.

## 2026-12-23 19:20 马赛克自动检测 mosaic_detect.py
- 启发式: 对 s∈{8,12,16,20,24,32}: 块内平均偏差 err<0.5 且 块边界对比 bd>10, 连通域>=12 块 -> bbox (+pad4).
- 合成 16px 马赛克 (区域 192,224-352,400) → 检出恰好该框; 干净图 []; 非整数块宽(之前 PIL 缩放的 _mos2_mosaic) 检不出.
- 24 张真图抽样: 1 张误报 (bili_03494ab644 的白砖墙/格纹) → 网格状纹理会被当马赛克.
- 已并进 cosflow --inpaint: watermark mask ∪ mosaic mask → 同一个 SD inpaint.
- 注意: 数据集里没找到真·马赛克样本, 只用合成验证过.

## 2026-12-23 19:25 iGPU 并发测试 -> 失败
- 2 个进程同时 4-step: 一个 OK (38s) 另一个 0xC0000005 崩; 3 个并发: MemoryError 读权重 / OSError load checkpoint; 错峰 25s 启动第二个 -> 第二个在 t.to(dml) 空 RuntimeError.
- => 并发是内存/驱动顶不住 (16GB 共享), 之前 (4/6/8 并发 31-49s) 的数字是假的 —— 进程崩溃退出得快, 只有个别产出.
- 结论: 单进程 176s/20步 就是这颗 iGPU 的有效吞吐; 并发不行.

## 2026-12-23 20:10 3FS 启发 -> phonefs 改动 (ctrl C V)
- phonefs.py: 新增 _http_read_race(cid) = 3FS read-any/hedged: 所有 HTTP base 同时 GET 整块, 先回且 sha 对的那份就收. _read_chunk 的 http 分支改用它 (原来 _http 是按顺序循环).
- APK: /batch 和 /chunk PUT 写在 rename 前加 fo.getFD().sync() -> "ack 只在 I/O 完成后" (durable ack). rebuild + 华为安装.
- 验证: 8MB put 0.3s (16 chunks), get 0.26s, --no-ec (走 race 路径) 0.27s, sha 全对.
- 学了不抄的: BIBD/chain table (就 1-2 台手机用不上), CRAQ, USRBIO 共享内存, chunk-size 分文件 slab, CoW. 我们的权重+steal 继续用.

## 2026-12-23 20:12 3FS BIBD chain table 存根 (注释掉)
- phonefs.py 顶部 HTTP_BASE 后加了一整段注释掉的 BIBD chain table: bibd_chain_table(nodes,k) 循环差集构造 + chains_for_inode(table,seed,n) 本地确定性选链.
- 用注释里抽出来的代码测过: v=7,k=3 -> 7 条 chain, 每节点出现 3 次, 每对 1 次 (Fano/BIBD). 未启用.

## 2026-12-23 20:20 APK UI 中文化
- MainActivity: 按钮 "启动服务（8788 端口）"/"停止服务"; 状态 "运行中 · 端口 8788" "存储目录：" "剩余空间 N MB" / "已停止" / "启动失败："; 应用名 "phonefs 手机存储".
- 已装: 平板 HA1ZFFXY (adb install -r, 截图确认中文 OK), 红米 JFTSKJYSPRFYOZZS (adb install 被拒 -> 用 am start INSTALL_PACKAGE 老办法装上了, 截图确认).
- 华为 H8BGL21406000011: adb 里没有 (mDNS 有广播但 connect 192.168.137.207:44757 被拒), 只有 HTTP 192.168.137.207:8788 的 pong -> 中文版还没装到华为.
- 重启过 adb server: 平板 forward 已重新加回 (tcp:8787->8788).

- 20:24 华为 adb 上线 -> adb install -r 中文版成功, 截图确认 'phonefs 手机存储' 中文 UI; http 192.168.137.207:8788 pong. 三台(平板/红米/华为)中文版都装上了. 红米此刻又不在 adb.

- 20:30 中文 APK 基本测试: ping 平板/华为 OK; 5MB put 0.3s (10 chunks) -> get 0.15s, sha 对; ls/where/rm/gc OK. 顺手修了 where: HTTP 模式 replicas.node 老写 devs[0] (H8BGL) 假标签 → 现在记真正收这组的 base (gbase), where 显示 http://127.0.0.1:8787. /stat 核对: 平板 10, 华为 0 (小文件 3 组都按权重给平板, 正常). 测完已清.

## 2026-12-23 20:40 300 文件随机存到不同设备 (测试)
- 从 F:\weibo_cos\_cos_clean\keep 随机抽 300 张 jpg (seed 20261223), 每个文件用 random 选一台 (tablet 127.0.0.1:8787 / Huawei 192.168.137.207:8788) 单独 phonefs put.
- 结果: 300 ok 0 fail, 238.7 MB, 552s (每个文件一个子进程 ~1.8s, 够慢), 分配 156 tablet / 144 Huawei 文件.
- /stat: 平板 322 chunks, 华为 290 chunks, 共 612 chunks / 0.24GB; phonefs status 300 live files.
- 随机 5 个 get 回来 sha256 对 ✓.

## 2026-12-23 20:50 数据就绪计时演练 (假设情景: 训练急需 300 个 phonefs 文件)
- _ready_drill.py: 16 线程并发 _read_chunk_ec 拉 612 chunks 238.7MB -> 写入 300 jpg -> torch.save .pt: TOTAL 14.0s (fetch 4.1s 57.9MB/s + write/pack 9.8s)
- _ready_drill_fast.py: 不落中间文件, 内存里直接拼 -> _ready300_fast.pt (238.8MB): TOTAL 9.5s (fetch 4.0s 60.3MB/s + pack 5.5s)
- 加 scp 到训练机按之前 6.6MB/s 约 37s (但训练机 ssh 现不通, 没实测)

## 2026-12-23 20:50 混合演练: 又有要存的又有要取的 (并发)
- _mixed_drill.py: 同一进程两个线程 —— fetch 旧 300 (612 chunks) -> _mixed_fetch.pt, 同时 upload 300 个新文件 (640 chunks, 随机分给两台, BS=4 x 4 workers/base).
- FETCH 12.1s (chunks 5.0s, pack 7.1s) vs 单跑 9.5s (慢 27%)
- UPLOAD 24.3s (prep 17.1s + send 6.1s + db 1.1s) -> 新文件 name b300b_*
- MIXED total wall 24.4s. 之后: 600 files live, 1252 chunks, 0.49GB; 平板 691 chunks / 华为 561.
- 传完华为又掉出 adb (HTTP 还通); status nodes 只显示平板.

## 2026-12-23 21:05 极端场景测试
1) 一台手机离线 (华为离线, 只留平板 base): 600 文件中只有 307 可读 (51.2%), 293 (48.8%) 丢; 307 个文件的 691 chunks 278.7MB 读完 7.8s (35.5 MB/s, 单机比双机 60MB/s 慢). 对 huawei-only 的完整 chunk 试 _read_chunk_ec(timeout=1): 1.5s 后 None —— 只有一半也拿不到, parity 单独不能重建. (单机单份 + 本机 parity 的天然弱点)
2) chunk 被改 64 字节 (adb dd 写零 on 平板, chunk 2f359324...): _read_chunk 立刻 None (sha); _read_chunk_ec 1.5s 后 None; get -> "chunk missing/corrupt"; scrub 1252 checked, 1 bad. 用备份原字节 PUT 回 -> readback ok, scrub 0 bad.
3) 重复 put 去重之前坏了: gbase 改动后 replicas.node 变成 base URL, cmd_put 里 missing=[d for d in devs...] 恒非空 -> 永远重传 ("1 new uploaded, 0 dedupe"). 修: HTTP 模式按 chunks 表判重. 修后 "0 new uploaded, 1 dedupe". 测试文件 deduptest1/2 已 rm+gc; 600 files, scrub 0 bad.

## 2026-12-23 21:10 解决"掉一台丢一半": 2 副本 (PHONEFS_REPL 默认开)
- cmd_put HTTP 模式: REPL = (PHONEFS_REPL != 0) and n>1 → 每台手机都传全部 groups（不再加权分配/不 steal）; okmap 每台逐组检查全成功; replicas 每台一行. 关掉 PHONEFS_REPL 即回旧权重模式.
- 迁移 _replicate_all.py: 1252 个已有 chunk 各补一份到另一台, 28.2s → 两台各 1252.
- 复测: 华为离线(只留平板 base) → 1252/1252 chunks, 600/600 files 全可读, 491.9MB 13.7s (35.9 MB/s). EC hedge + 死第二 base: 0.10s ✓
- 新 put: 3MB repltest → [replicated x2: 2 groups, done=[2,2]] 0.5s → 两台各 +6, get sha ✓; rm+gc 两台回到 1252. (修了 REPL 下 steal 抢组导致 okmap 漏记的 bug; 清理 4 个诊断用多余 chunk)
- 现状: 600 files / 1252 chunks / 2504 replicas (2.00x copies); 空间 ~0.98GB.

## 2026-12-23 21:20 极端: 传输到一半设备突然挂
- put 中途华为挂 (前 2 组成功, 之后 _http_batch 返回 False): SystemExit 'put 未完成: ... 13/15 组没传上', DB 未登记该文件 (files 0 / chunks 1252), 但 平板 +60 chunks / 华为 +8 = 孤儿块. 重跑同一 put -> 3.1s 成功 15/15, 1312/1312, get sha ✓ (内容寻址幂等).
- get 中途华为挂 (20 次 GET 后返回 None): 成功 0.68s, sha ✓; 中途平板挂: 1.40s, sha ✓ (靠 2 副本 + hedge).
- adb 断 (adb -s HA1ZFFXY forward --remove tcp:8787): 平板 base refused -> get 走华为仍成功 2.75s (vs 0.56s) sha ✓; 恢复 forward 后正常.
- 修复: (1) HTTP 模式不再要求 devices() 非空 (以前 adb 全断会 '没有在线手机' 挡住 put) — devices=[] 测 put OK. (2) cmd_gc 加孤儿清扫: 读每个 base /list 对比 DB, 删除 DB 没有的块 — 注入 orphan -> 'gc: swept 1 orphan chunk(s)' ✓. (3) put 失败提示改友好.
- 清完: 600 files / 1252 chunks / 2504 replicas (2x), 两台各 1252.

- 21:12 读循环（200MB bigwrite200 连续 get）跑到第 5 轮时**电脑没电断电**（测试由用户拔设备改成电脑掉电）：0-3 轮成功 4.5-6.1s，21:12:41 又成功一轮；_bigread_out.bin.phonefs.part 35.6MB@21:12:46 是断在半路的那轮。重启后体检：meta.db integrity_check ok，601 files / 1652 chunks / 3304 replicas 一致（WAL 无恙）。已清 .part 残片。

## 2026-12-23 21:20 补充读测试（重启后，真拔平板）
- 恢复后两台都靠 adb forward（平板 8787、华为 8789；重启后热点没了、华为 WiFi 不在）
- 读循环 0 成功 4.96s；1 在 seq46 失败（拔的瞬间）；2+ 都在 seq0 失败 "chunk missing/corrupt"
- 拔后 adb devices 变空；adb kill-server/start-server 后只剩华为，华为 forward 也没了 → 两路 ping 都 refused
- 重插并重加两路 forward → get 恢复 4.84s sha ✓；再试只 remove 平板 8787 的 forward → ping 8787/8789 全 refused（8789 forward 也消失）→ 同样失败
- 结论: 数据层 2 副本没问题（两 /stat 都 1652），坏的是 **adb forward/transport 层**——重启后华为 WiFi 没恢复，两台都走同一个 adb server 的 forward，一拔/一 remove 把另一路也带走。
- 恢复: 重加 8789 forward → 两路 pong，get 4.83s sha ✓。现状 601 files / 1652 chunks / 3304 replicas。

## 2026-12-23 21:30 收工前代码复查
- FIX(真 bug): cmd_repair HTTP 模式原本不懂 base URL → 把 adb serial 当 node、往 /sdcard/phonefs/chunks (旧 adb 路径) push + 写错 replicas.node. 已加 HTTP 分支: 按 HTTP_BASES 判缺 → _http_batch 补 → replicas(node=base). 离线 monkeypatch 单测通过 (a→b 补齐).
- FIX(状态): 重启后 DB replicas.node/links.name 还是老华为 WiFi URL 192.168.137.207:8788, 而 HTTP_BASES 现在是 127.0.0.1:8789 → 已 UPDATE 为 http://127.0.0.1:8789 (1652 + 1652).
- 小: pyflakes — unused import json; cmd_probe 里 good 计算后没用(读校验失败不报) 仅记录.
- 尝试真机删 1 条 replicas 验证 repair 时设备又掉线(adb devices 空) → 已把删的行补回 (3304). 现状 601/1652/3304, integrity ok. 设备现在 offline: forward 要重加.

- 21:40 华为 WiFi 又通 (192.168.137.207:8788, /stat 1652) → 把 node URL 改回 WiFi URL. 平板离线(8787 dead) 只走华为: get bigwrite200 10.68s sha ✓; 删 1 条华为 replica 行 → 修好的 HTTP repair: 1 replica added → 3304 ✓. 不用平板。
