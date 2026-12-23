# 本机资源与 Story Agent 接线核对（2026-12-23）

本记录替代旧清单中的 Pinokio 路径和历史默认描述。机器快照见
[LOCAL_RESOURCES_2026-12-23.json](LOCAL_RESOURCES_2026-12-23.json)。检查包含文件元数据、HTTP GET、实际打开
Phosphene 查看设置；没有下载权重，没有完成新的生成质量验收。

## 启动与端口

- Phosphene：`/Applications/Phosphene.app`，5.2.19。实际页面和 `/status` 在 `127.0.0.1:8931`，不是原配置的 8930。
  App 会从可用端口中选择，不能只写死一次地址。接入 `~/.phosphene/servers/*.json` 的活跃 mac-app 发现记录；
  启动页、健康检查、控制工具和 HTTP 适配器统一跟随。显式 URL 优先；运行时需明确设置 `discovery_dir` 才启用发现。
- Phosphene 数据：`~/Library/Application Support/Phosphene/`，权重在 `models/`，不再读取 Pinokio 目录。
- ComfyUI：`~/myworkspace/ComfyUI/.venv/bin/python main.py`，API 8188，输入输出在 `~/ComfyUI-Shared/`。
  启动配置、安装检测已改为独立服务。API 及 `/object_info` 在线。
- ACE-Step 8001、Ollama 11434、oMLX 8398：扫描时在线。Draw Things 7860 未应答；未为扫描而启动。

## 工坊可选能力

现有项目方案和生成默认不变；在工坊选择模型，项目工作流需在方案中选择相应模型。

| 能力 | 已注册入口 | 本次验证边界 |
|---|---|---|
| 图片 T2I / I2I、多参考图 | H3-Image / H3-Image Edit | 独立程序、权重目录结构存在；未生成 |
| 图片 T2I / I2I | Krea2、Z-Image、Krea2 identity edit / ComfyUI | 工作流节点与 loader 文件枚举能对应；未生成 |
| 视频 T2V / I2V、音画同步 | `minimax-h3-video` / `minimax-h3`（h3.c） | 程序、专用权重检查通过；未测速，保留既有选择 |
| 视频 T2V / I2V、音画同步 | `ltx-2.5-video` / `ltx-2.5-av`（Phosphene） | App Ready，基础权重和 q8 报可用，完整性扫描无异常；未生成 |
| 音频驱动口型 A2V | `ltx-2.5-lipsync` | 沿用现有分片编排与适配；未重新验收口型质量 |
| 文本到歌曲 / 配乐 | ACE-Step turbo；YuE2 | turbo 已在服务清单，Phosphene YuE2 报 available；未生成。XL SFT 只有登记、当前未就绪 |
| 原音频到翻唱 A2A | **`yue2-cover`** | 新增独立可选项，沿用 cover 适配和 source_audio 输入；Phosphene cover.ready=true |
| 配音 T2A | CosyVoice 3 / 2、macOS say | 运行时与配置路径检查通过；未重新合成 |
| 换声 A2A / 声部分离 | Seed-VC v2 / v1、Demucs | 现有适配器已登记，工具就绪检查通过；未转换 |
| 音效 T2A | Stable Audio 3 / ComfyUI | 节点和 loader 文件能对应；未生成 |
| 转写 A2T | Whisper | CLI 通过 PATH 找到，配置权重存在；未转写 |
| LoRA 训练 | mflux-train / Krea2 Raw 训练入口 | 程序与 Krea2 目录存在；FLUX.2 base 缺失，不算完整训练就绪 |
| 装配 / 交付、控制工具 | FFmpeg、control-anchor / stitch | 保留现有入口；FFmpeg 使用 ffmpeg-full |
| 基础 LLM | oMLX / Qwen4；Ollama | 服务在线与模型目录元数据可见；未补做推理验收 |

YuE2 翻唱在「工坊 → 歌曲」选择 `yue2-cover`，提供风格提示及源音频。显式使用 cover 模式，
时长上限设为 360 秒；这不是保长保证，模型仍可能提前结束。继续沿用 YuE2 非商用许可约束。
其它后端中同模型的重复运行方式不自动再注册；缺工作流或权重的能力不标为可运行。

## 未就绪与限制

- ACE-Step 当前 `/v1/model_inventory` 只有 turbo，XL SFT 未提供；不因为注册过就将 XL 标为可用。
- mflux 图片生成/编辑配置仍指向不存在的 `~/models/flux2-klein-base-4B`。保持非默认，不替换为 Krea2 权重。

- `flux2-klein-4b-edit-comfy`：在线 ComfyUI loader 没有 `flux-2-klein-4b.safetensors`。
- `03-1_flux3_klein_-_guidance28-`：在线 ComfyUI loader 没有 `flux3-image-klein-bf16.safetensors`。
  两者暂不能作为就绪备选；本次不自动下载或换成不同模型。
- Draw Things 模型目录受 macOS 访问限制，且 API 未启动。本次无法核实旧 LTX-2.3 / SDXL 清单，未据旧文件名恢复注册。
- Phosphene 的 H3、语音和其它音频模块存在，但与现有独立 H3 / 配音 / ACE-Step 能力重叠，不新增未经验证的适配入口。
- Phosphene UI 的「释放 41 GB」提示选择了**保留**，没有删除模型或修改隐私、更新、输出选项。

## 验证中发现并修正的问题

第一版端口发现误覆盖了测试服务器的显式本机 URL，导致五条合成测试请求进入真实 Phosphene。
测试已中断，这些任务最终失败或取消；已确认服务空闲、队列为空。随后修正为显式 URL 优先，
增加相应回归测试。此轮不能宣称从未入队或从未尝试推理，也不能把这些测试请求视为生成能力验收。

本机运行时配置已备份到 `data/backups/standalone-wiring-20261223-103056/`，不进入 Git。
启动路径、端口发现逻辑、默认注册和本文档由 Git 管理。长期运行的服务需更新重启后使用新代码。

Wiki 白名单 25 条旧路径已按原文件名唯一匹配修正，受限笔记分类同步保留；29 篇 Obsidian 笔记已同步到系统知识库。

## 本次代码验证

- 修正后：187 项相关测试（含配置、启动、发现、HTTP/Phosphene/ComfyUI 适配器、工坊和静态守卫）通过。
- ruff 全仓检查、mypy（199 个源文件）、双语 key 一致性、git diff --check 通过。
- 非实时后端全量共 1212 项，首次运行仅两项静态守卫失败；已修正并包含在上述复验中，未再次全量重跑。
- 未改前端源码，未重跑前端构建；这是一项启动/接线修复，不是整产品发布验收。
