# Speech Studio 本地配音

弥娅已添加 `speech_studio` 配音引擎，连接本机 Speech Studio 的 OpenAI 兼容接口。日常语音、TTS 注册表及 ASMR 共用同一个适配器，不需要重复安装模型。

当前工作室位于 `D:\MiyaFactory\voice\Speech-Studio-0.5.1-portable-windows-x64`，Base URL 为 `http://127.0.0.1:8797/v1`。工作室需要保持运行；弥娅不会另行启动第二个工作室进程。

## 使用

1. 在「灵魂调谐 → 配置 → Speech Studio 本地配音」中设置 Base URL、声音库名称、Higgs 或 Drama 3 模型、音频格式与语速。
2. 日常朗读在「语音合成 (TTS) → 首选引擎」选择 `speech_studio` 后保存。新增引擎时没有改动原来的首选设置。
3. ASMR 在「轻声时光 → 贴耳耳语／耳语与音效 → 耳语来源」选择「本地 · Speech Studio」。这里可以选择引擎、填写声音库名称，并对 Drama 3 填写本段表演指示。声音库名称支持当前工作室声音列表的自动补全。

## 跨平台语音回复与播放

`/语音` 开启全平台语音回复，`/文本` 恢复文字；`/tts studio` 或 `/tts speech_studio` 切换到工作室并开启语音回复，`/tts status` 查看状态。配置仍统一位于 `config/tts_config.json`，其中沿用的 `qq_default_mode` 字段现在表示全平台回复模式。配音引擎由 `preferred_engine` 选择。

| 平台 | 回复方式 |
| --- | --- |
| 桌面端、本机浏览器 | 回复显示后由客户端播放；“更多 → 关闭语音播报”可单独静音，避免后端重复播放 |
| OneBot / NapCat | 原生语音消息；保留原群聊或私聊目标 |
| QQ 官方群聊 / C2C | 保留原生语音流程，需要可用的 Silk 编码器；无法编码或发送时回复文字 |
| Telegram | 转为 Ogg/Opus 后发送原生语音 |
| 飞书 | 上传 Opus，再发送 `audio` 消息，使用原消息所在聊天 ID |
| Discord | 在原频道发送可播放音频附件 |
| 微信 iLink | 发送可播放音频文件；当前 Python 环境没有 Silk 编码器，不冒充原生微信语音 |

其余平台也经过共享能力检查；实现了文件发送的适配器可使用音频附件，尚未实现媒体发送的平台保留文字回复。平台发送完成前持有音频副本，不会被引擎的临时文件清理计时器提前删除。合成或发送失败时保留文字，本地扬声器故障也不会抹掉已经送达的平台语音。

桌面端显式声明由客户端播放；新回复得到可见回执后才开始合成。旧客户端仍可使用后端本地播放，重复回执不会重复合成。局域网浏览器不能直接调用受本机访问检查保护的 Speech Studio 配音接口。

本地播放器会先把 MP3/WAV 等解码为 PCM，Windows 使用系统 `winsound`，不再要求安装 `simpleaudio`。音量设置会在解码时应用，播放异常会记录并向调用方报告。浏览器按实际音频类型播放，连续片段等待上一段结束后再开始，播放被浏览器拒绝时显示错误。

本机已验证 Speech Studio 新生成的 3.48 秒 MP3 经 Windows 播放进程正常结束；Edge 浏览器验证了回复显示后播放、关闭播报后不合成、重新开启后播放、连续音频依次播放、WAV 播放及播放失败提示，页面没有 JavaScript 异常。215 项配音、媒体发送、ASMR、配置面板、QQ 官方平台及桌面回执回归测试通过，前端类型检查与隔离构建通过。各远端平台使用模拟 SDK 回执验证发送契约，没有向真实平台账号发送测试消息。

配置统一保存在 `config/tts_config.json` 的 `engines.speech_studio` 节，ASMR 参数位于同一文件的顶层 `asmr` 节；配置面板也读写这两个位置。已填入当前声音库唯一的参考声音。该录音原先缺少参考台词，首次试音时工作室自动识别失败；本次已核对录音时长，并用弥娅 GPT-SoVITS 配置中对应的原有参考台词补齐。补齐前的声音信息保存在 `data/asmr/studio-setup-backup-*.json`。

工作室目前没有 API 密钥，无须配置密钥即可使用。如果以后在工作室创建了密钥，在「Speech Studio 本地声音」密钥分组或 `config/.env` 填写：

```dotenv
SPEECH_STUDIO_API_KEY=
```

适配器仅在配置了密钥时添加 `Authorization: Bearer ...`。密钥不会写进配音配置或发回前端。

## 接口

`POST /tts/speech` 支持显式指定工作室引擎：

```json
{
  "engine": "speech_studio",
  "model": "higgs",
  "input": "亲爱的，今天辛苦了。",
  "response_format": "mp3"
}
```

省略 `voice` 时使用配置里的声音库名称；填写 `voice` 可按请求覆盖。`model` 为 `higgs`、`drama3` 或工作室支持的兼容配音别名。`instructions` 会作为表演指示传给工作室。识别模型不作为配音模型接受。

`GET /tts/speech-studio` 返回连接状态、模型列表与声音名称，不返回密钥。工作室状态和合成接口沿用本机桌面访问检查；Base URL 也只接受 loopback 地址。显式选择本地工作室后，失败会返回错误，不会自动调用其他服务。

ASMR 片段示例：

```json
{
  "kind": "whisper",
  "provider": "speech_studio",
  "model": "higgs",
  "text": "亲爱的，慢慢放松下来。",
  "pan_start": -0.75,
  "pan_end": 0.75
}
```

ASMR 自动为 Higgs 加入工作室声明支持的 `<|style:whispering|>` 标记；Drama 3 使用 `[whisper]`，并传递耳语指示。Higgs 的自由表演指示支持情况以工作室为准，当前工作室能力信息显示 `direction=false`，耳语主要由标签控制。最终听感需要试听确认。

## 本次验证与现有限制

本机实际验证了工作室版本、模型列表与声音库，Higgs 普通配音返回有效 WAV；再通过弥娅 ASMR 流程生成了 6.38 秒、24 kHz 双声道 WAV，包含左右耳移动。

日常 `/tts/speech` 入口也已实测返回 MP3；浏览器在工作台选择 Speech Studio 后，通过真实本机服务生成并加载了 3.32 秒耳语音频。94 项配音、ASMR 和配置面板相关测试通过，页面类型检查、ESLint 与 Vite 构建通过。

Drama 3 请求已发到工作室，但当前工作室的模型初始化返回 `sample init: unsupported shape (launcher returned 1)`。这是本机 Drama 3 引擎／模型的加载问题；适配器保留模型选项并显示明确错误，暂不能算作已经实测可用的配音来源。本次没有替换其 DLL、模型或重新下载大文件。

2026-12-06 第三轮 ASMR 试听发现部分 Higgs 整句请求被工作室导出检查拦截，项目记录包含 `runaway`；按句合成已生成有效试听。适配器会解析导出失败的 JSON 消息并显示重试短台词／按句合成提示，保持工作室检查生效。ASMR 工作台新增自然轻声、轻缓短句、留白陪伴方案，配置仍集中在 `tts_config.json`，具体参数和样片见 `docs/ASMR.md`。额外情绪标签的实验没有进入最终方案，不把能力声明等同于已经验证的表演效果。

本次接入的是配音能力。用户提供的工作室识别接口仍可供其他程序使用，弥娅现有语音识别流程未在此改动。

验证命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\unit\test_speech_studio.py tests\unit\test_asmr.py tests\test_config_panel.py -q
```

测试覆盖可选密钥、实际本地 HTTP 请求、模型别名、耳语标签、表演指示、声音覆盖、音频大小限制、本机访问检查、日常配音路由、注册表及 ASMR 接入。
