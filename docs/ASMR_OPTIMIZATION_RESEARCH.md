# 弥娅 ASMR 听感优化调研

调研日期：2026-12-06。范围：现有实现审查、ASMR 原始研究、双耳渲染与音频工程官方资料。本文件是实施建议；文献结论、代码事实和待试听的设计假设分别说明。

本报告保留调研时的代码状态；第一轮已经实施的音频处理、编排与试听功能见 [ASMR 使用说明](ASMR.md)。HRTF、精选实录素材库与实时陪伴仍属于后续工作。

## 结论

建议优先投入声音素材、耳语表演和音频处理，再扩展空间渲染与长时陪伴。现有本地／云端提供者接口和片段混音接口可以继续复用。第一轮目标建议是做出三段可重复比较的 60–90 秒作品：耳语、纯刷拭、耳语与音效混合。

## 代码中已经确认的问题

| 位置 | 事实 | 建议 |
| --- | --- | --- |
| `core/asmr/audio.py:decode_audio` | 使用 `np.interp` 改变采样率，降采样没有专门的抗混叠低通滤波 | 改用带低通滤波的多相重采样，并加入频谱回归验证 [S1] |
| `config/tts_config.json:asmr` 与素材导入 | 默认 24 kHz；导入时转换并以 16 位 PCM 保存 | 保留原始素材，建议使用 48 kHz 浮点混音、无损成品；24 kHz 人声升采样不会恢复原本不存在的高频 |
| `core/asmr/audio.py:mix_clips` | 通过声道增益实现左右移动，没有 HRTF、到达时间差及距离维度 | 增加可选双耳渲染；保留旧声像模式作为对照 [S2, S3] |
| `procedural_effect` | 敲击主要是固定频率衰减振荡；刷拭／摩擦主要是平滑噪声与周期包络 | 用实录或经筛选的生成素材承担主要材质，程序预览继续用于检查流程 |
| `ASMRService.generate_clip` | 短素材以固定交叉淡化循环；同一素材重复使用 | 增加多个变体、动作片段、选区与可复现随机种子，试听控制变化程度 |
| `miya_frontend/src/views/AsmrView.vue` | 统一片段间隔 0.6 秒；混合模式主要为一句话后接一个音效；声像沿单条直线移动 | 增加场景编排：停留、换耳、靠近／离开，以及独立的人声和音效轨道 |
| `mix_clips` | 只有全局增益与采样峰值缩减，没有响度和真峰值测量 | 增加渲染质量报告及保守的动态控制；避免每片段自动拉到同一响度 [S4] |
| `engines.speech_studio` | 当前参考声音名称为“开心…”；ASMR 依靠耳语标签和指示控制 | 试听验证真实输出是否耳语、是否保持弥娅音色，再建立专用耳语参考；名称不能证明最终表演质量 |

### 已完成的重采样数值复现

内存中合成 48 kHz、18 kHz 单频 WAV，降为 24 kHz；没有播放测试音，也没有改动产品代码。

| 方法 | 输出结果 |
| --- | --- |
| 当前 `decode_audio` | 主要频率错误地落到 6 kHz，RMS 约 −16.99 dBFS |
| `scipy.signal.resample_poly` 默认滤波 | 去掉边缘后 RMS 约 −82.21 dBFS |

此测试中杂散成分降低约 65.22 dB。它证明当前降采样存在混叠风险，不代表实际 ASMR 素材主观评分提升 65 dB，也不代表所有输入都受到相同程度影响。SciPy 文档明确说明该方法先升采样、低通滤波，再降采样 [S1]。

## 专业资料如何转化成设计

### 1. 耳语需要独立的表演控制

Barratt 与 Davis 的早期调查将耳语、个人关注、清晰细小的声音与缓慢动作列为常见触发因素 [S5]。这是自选受试者的调查，不能据此保证某种声音对所有人有效。

建议把“轻声说话”和“气声耳语”作为可分别试听的风格，分别保存适合弥娅的参考与参数。保留自然换气和句间停顿，支持单段重生成与多版本挑选；音量旋钮只调整响度，耳语质量单独验收。

ElevenLabs 官方指南指出，音色已有的表演特征会影响标签控制的可靠性；同一风格仍应在实际音色上测试 [S6]。这支持专门试听的流程，但不能直接证明本机 Higgs 有相同标签能力。Speech Studio 的引擎版本、实际转发参数与标签支持，需要以本机能力和输出核实，不能套用其他版本模型的新文档。

### 2. 近耳感需要方向、距离和连续运动

Valve 的官方指南说明，HRTF 同时编码头、耳廓等引起的幅度、到达时间和频谱变化；也指出移动声源直接切换相邻滤波器可能产生可闻跳变，应使用平滑插值 [S2]。近场 HRTF 原始研究另外测量不同距离，说明仅有方向数据不足以完整描述近场变化 [S3]。

建议新增 `spatial_mode`、方位／仰角／距离轨迹，提供“左耳停留—缓慢离开—右耳停留”预设，先做离线卷积对比。距离通常以头部中心为参考，不能把数据库的 0.25 m 写成“距离耳道 25 cm”；也不能把远场 HRTF 加大音量后宣称精确模拟耳道附近。

素材应区分 `mono_dry`、`stereo` 和 `binaural`。干声可以空间化；原生双耳录音默认保留左右关系，避免重复套 HRTF。通用 HRTF 的实际贴耳感需要用户用耳机评估。

### 3. 音效要有可辨识的材质与动作

当前程序纹理可以出声，但缺少木、玻璃、布料、刷毛及接触动作的录音变化，这是本次代码审查的工程判断。

建议先整理小而精的素材包：木／玻璃轻敲、布料摩擦、刷毛扫动、棉签接触仿真耳。每类收集数个不同动作与力度版本，记录原始采样率、单／双耳类型、材质、动作、来源和授权。AI 生成作为补充来源，每段先单独筛选，避免未经试听就直接进入长时间循环。

素材随机化建议先从选择不同录音、不同起点和动作间隔开始；是否改变速度、音高与声像，应通过同素材对比决定。已经带有空间运动的双耳录音需要按其动作组织，不能任意打乱左右声道。

### 4. 响度和音色处理要服务于细节

ITU-R BS.1770 提供节目响度与真峰值的测量方法 [S4]。它不是 ASMR 专用响度处方，不能据此声称所有 ASMR 必须使用某个 LUFS 数值；数字电平也不等于用户耳机的实际声压。

建议记录整段及短时响度、真峰值、削波和静音分布；响度测量遇到低于门限的片段应记录为不可测，而不是自动大幅增益。对齿音、低频碰撞和突发尖峰采取按需处理，控制器左右声道联动，保留空间比例。

Terashima 等人的 2024 年研究发现，酥麻评分和愉悦评分具有不同的声学预测特征 [S7]。有关频段的统计关联不能直接变成固定均衡器处方；建议保留原版并试听轻度处理版本，避免无差别削除刷毛细节。

### 5. 场景与偏好要能被记录

2017 年的触发因素研究强调内容细节与个体偏好 [S8]。建议保存“喜欢／不喜欢”“舒服度”“触发感”“贴耳感”以及不喜欢的时间位置，让下一次场景选择有依据。

第一版建议提供三个可编辑场景：近耳安慰、无对白刷拭、轻敲与耳语。场景控制独立声轨、留白、交叉淡化和移动轨迹；具体停顿和比例属于待试听的创作参数，不能写成科学证明的最佳值。

## 实施顺序与验收

| 顺序 | 工作 | 验收方式 |
| --- | --- | --- |
| P0 | 抗混叠重采样、保留源素材、可配置高质量混音／导出 | 频谱测试、左右同步、时长及峰值回归；源素材可追溯 |
| P1 | 专用耳语试听、精选音效库、同段多版本选择 | 同一句台词／同一动作盲听；分别评价舒服度与触发感 |
| P2 | 人声／音效独立轨道、场景编排、可复现变体 | 三段 60–90 秒作品；重渲染参数可回放，接缝无明显突变 |
| P3 | 可选 HRTF／近场渲染、轨迹平滑 | 同干声比较旧声像与双耳渲染；检查原生双耳素材不被二次处理 |
| P4 | 片段缓存、后台预生成、可中断播放及长时场景 | 首段准备时间、连续播放间隙、取消和恢复；随后再扩大时长上限 |

建议整体版本做响度匹配后随机顺序试听；不要逐个距离位置拉平响度，避免破坏待比较的距离线索。主观分数与技术质量指标分别记录。以上优先级是基于本项目现状的建议，不是文献给出的通用排名。

建议配置继续集中在 `config/tts_config.json` 的 `asmr` 中，密钥沿用 `.env`。新增素材索引保存到 `data/asmr/`；先评估空间渲染和数据集，再决定依赖，避免提前安装大模型。

## 资料索引

- [S1] SciPy 官方文档，`scipy.signal.resample_poly`。低通滤波与多相重采样的具体行为。https://docs.scipy.org/doc/scipy/reference/generated/scipy.signal.resample_poly.html
- [S2] Valve，Steam Audio C API Programmer’s Guide，HRTF、HRTF interpolation、Distance attenuation。https://valvesoftware.github.io/steam-audio/doc/capi/guide.html
- [S3] Marschall et al. (2023), *A database of near-field head-related transfer functions based on measurements with a laser spark source*, Applied Acoustics 203, 109173。测量距离为 0.2–0.5 m。https://www.sciencedirect.com/science/article/pii/S0003682X22005473
- [S4] ITU-R BS.1770-5 (2023), *Algorithms to measure audio programme loudness and true-peak audio level*。https://www.itu.int/rec/R-REC-BS.1770/en
- [S5] Barratt & Davis (2015), *Autonomous Sensory Meridian Response (ASMR): a flow-like mental state*, PeerJ 3:e851。https://pubmed.ncbi.nlm.nih.gov/25834771/
- [S6] ElevenLabs 官方 Best practices，Voice selection、Audio tags、Prompting Eleven v3。在线指南会更新；此处只采用“按音色验证表演能力”的原则，不推荐直接替换本机引擎或模型。https://elevenlabs.io/docs/overview/capabilities/text-to-speech/best-practices
- [S7] Terashima, Tada & Kondo (2024), *Predicting tingling sensations induced by autonomous sensory meridian response (ASMR) videos based on sound texture statistics: a comparison to pleasant feelings*, Philosophical Transactions B 379:20230254。https://pmc.ncbi.nlm.nih.gov/articles/PMC11444235/
- [S8] Barratt, Spence & Davis (2017), *Sensory determinants of the autonomous sensory meridian response (ASMR): understanding the triggers*, PeerJ 5:e3846。https://pubmed.ncbi.nlm.nih.gov/29018601/
