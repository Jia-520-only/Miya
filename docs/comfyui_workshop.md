# 弥娅的 ComfyUI 工作台

工具名：`mcp_art_service_comfyui`，由现有 `art_service` 注册，所有聊天平台均可用。安装代码后重启弥娅使工具清单生效。ComfyUI 需保持运行；地址读取 `config/artnet/providers.json` 中的 `comfyui.base_url`，本机当前为 `http://127.0.0.1:3198`。

支持两条可直接执行的 API 工作流：

- `image`：Illustrious XL 动漫绘图，默认 768×1024、24步；可修改模型、尺寸、种子、步数、CFG、负面词和批量张数。
- `video`：H3 W6A8 图生视频，默认 288×512、5秒、4步、静音、原生 MP4；需要首帧，可增加多媒体参考。配置文件位于 `config/artnet/comfyui_workflows/`。

另外提供弥娅专属的 `miya_free` 和 `miya_reference` 固定入口。`miya_free` 复用本地 `image` 图像流程；`miya_reference` 使用本机 Qwen Image 2.1 参考图条件流程。两者都会注入弥娅的身份锚点、月光系视觉边界和生活化创作参数（状态、场景、穿搭、光线）；参考图只留在本机 ComfyUI，不发送到云端。局部表情工作流仍然独立保留。详细规则见 `docs/miya_creative_workflow.md`。

还可以搜索 ComfyUI 已保存的画布工作流并直接执行。目录由本机 `h3_final_console` 工作流目录提供，候选按需求筛选后最多返回6项（可调至8项），不会把完整目录发给模型。工作流提交前会读取节点 schema；含未安装节点或停用/旁路节点时拒绝提交。

调用流程：

1. `action=list_workflows` 检查连接；自主挑选时调用 `action=search_workflows`，将用户需求关键词传入 `query`，从候选里选择 `workflow_path`。随后调用 `action=describe_workflow` 查看可执行状态和可调参数。
2. `action=assist_prompt`，传入 `workflow` 和中文 `prompt`。`image/video` 会复用 ComfyUI 已配置的中文助手，该步骤会调用助手当前配置的云端平台；API 密钥保留在原助手配置里。`miya_free` 和 `miya_reference` 在本机组合提示词，不调用这个云端助手；参考图模式会同时预览每张图的用途。也可直接使用弥娅自己写的提示词。
3. `action=generate`，传入 `workflow`、最终 `prompt` 和可选的 `parameters_json`，例如 `{"width":512,"height":512,"seed":42}`。弥娅自由创作可使用 `workflow=miya_free`；参考图创作使用 `workflow=miya_reference`；默认只用月光母图，可按次替换 `reference_image`，或添加同角色补图 `identity_reference_2` / `identity_reference_3`、画风图 `style_reference`、场景图 `scene_reference`、姿势图 `pose_reference`。两者都可以增加 `state`、`scene`、`outfit`、`lighting`、`style_mode` 和 `origin_pattern`。这里只提交任务，返回 `prompt_id`。
4. `action=get_task`，传入 `prompt_id`，每次最多等20秒；`wait_seconds=0` 可立即查询。只有 `status=success` 才算完成；`queued/running` 仍需等待，`error` 应如实报告。参考图 PNG 解码失败或不透明画面含 Alpha 小于 16 的像素时，返回 `needs_review`，从 `review_paths` 查看候选，不直接发送、不自动重抽。只有明确需要透明素材时才设 `allow_transparency: true`，PNG 解码检查仍然执行。不要重复提交等待中的任务。若任务从队列与历史中消失，会返回 `unknown`。
5. 成功后 `local_paths` 是弥娅本地文件的绝对路径，可交给 `send_platform_file` 发送给当前对话。文件保存在 `data/artwork/comfyui/<prompt_id>/`。

搜索到的画布工作流使用 `action=generate_workflow`，传入原样的 `workflow_path`、最终 `prompt` 和可选参数。`parameters_json` 使用 `describe_workflow` 中的参数键，例如 `{"10.image":"miya/frame.png","3.seed":42}`；正向提示词字段会自动填入 `prompt`。参数只允许覆盖该工作流公开的控件，不会覆盖节点连线。完成状态与文件交付沿用同一 `get_task` 流程。

图生视频：先绘图并取得 `local_paths`，或选用已有图片；调用 `action=upload_media`、`file_path=<本机绝对路径>`，得到 `input_name`。然后提交 `workflow=video`，`parameters_json={"first_frame":"miya/返回的文件名.png","seconds":5}`。视频提示词使用中文描述动作、镜头和光线。此入口不执行人物替换；人物/背景替换仍通过原工作流的素材分析与映射确认流程。

工作台只连接本机 HTTP 服务，禁止跟随重定向和系统代理；不会启动其他 ComfyUI 实例或更改显存策略。默认视频沿用 W6A8 稳定路径，不启用 Hybrid INT8。

可在弥娅项目目录用命令行检查，或在重启前独立试用：

```powershell
.venv\Scripts\python.exe scripts\comfyui_workshop.py list_workflows
.venv\Scripts\python.exe scripts\comfyui_workshop.py describe_workflow --workflow video
.venv\Scripts\python.exe scripts\comfyui_workshop.py search_workflows --query "人物替换视频"
```

换参考图或导入场景（工作台工具和 CLI 都可用，尚无独立桌面按钮）：

```powershell
# 每张图分别导入并记下返回的 input_name，再填到对应的参考图字段中
.venv\Scripts\python.exe scripts\comfyui_workshop.py upload_media --file-path "D:\Pictures\喜欢的书角.png"
# 保存参数为 UTF-8 JSON 文件，如 {"scene_reference":"miya/返回的文件名.png","style_mode":"life"}
.venv\Scripts\python.exe scripts\comfyui_workshop.py assist_prompt --workflow miya_reference --prompt "弥娅在书角找一本书" --parameters-file "D:\Pictures\scene-parameters.json"
.venv\Scripts\python.exe scripts\comfyui_workshop.py generate --workflow miya_reference --prompt "弥娅在书角找一本书" --parameters-file "D:\Pictures\scene-parameters.json"
.venv\Scripts\python.exe scripts\comfyui_workshop.py get_task --prompt-id "替换为实际任务 ID"
```

日常创作可省略辅助图和姿势图；场景图也不必和姿势图一起用。从 `assist_prompt` 检查分工后，提交时仍传原始创作提示和同一份参数，不要把已经组合的预览文本再当作原始提示。

2026-11-04 本机验证：20项测试通过；复用中文助手实际生成了512×512图片，并完成288×512、24 FPS、1秒/24帧的H.264 MP4生成、下载和解码检查。
