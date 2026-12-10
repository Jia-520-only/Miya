# ASMR 候选素材下载记录 · 2026-12-09

本轮实际下载了 24 条候选音效，保存于 `data/asmr/candidates/2026-12-09/`。尚未经过人工耳机试听，尚未进入正式素材库；下载成功、可解码及数字电平检查不代表 ASMR 听感合格。录音方式、麦克风距离、房间和具体材质未获来源明确说明的字段保持未知。

## 已下载的素材

| 类别 | 数量 | 动作及变体 | 本地技术参数 | 许可 |
| --- | ---: | --- | --- | --- |
| 木质敲击 | 10 | 来源命名 light / medium，各 5 个变体 | 44.1 kHz、双声道、约 0.266–0.333 秒 | Kenney，CC0 |
| 玻璃敲击 | 10 | 来源命名 light / medium，各 5 个变体 | 44.1 kHz、双声道、约 0.210–0.543 秒 | Kenney，CC0 |
| 布料动作 | 4 | ClothingMovement，4 个独立动作 | 48 kHz、16 位、单声道、约 0.707–1.229 秒 | Oculus VR, LLC，CC BY 4.0 |
| 刷毛 | 0 | 仍待找到符合要求且可下载的录音 | — | — |
| 连续轻摩擦 | 0 | 仍待补充，不把短布料动作计作已覆盖 | — | — |

力度标签来自发布方文件名，没有进行实际力度或主观响度标定。双声道不能据此标注为双耳录音；本轮所有空间类型均保持 `unspecified`。来源未明确制作方式，因此也不把这些候选全部宣称为已核验的真实近距离采录。

## Kenney：木质与玻璃

- 来源：[Impact Sounds 官方页面](https://kenney.nl/assets/impact-sounds)。
- 下载：使用官方页面的公开下载流程取得原 ZIP，无需登录或付费。先取得的[公开镜像](https://github.com/mge372585-png/kenney-audio-packs)与随后下载的官方包逐字节一致，最终以官方包为保存依据。
- 原包：`kenney/kenney_impact-sounds-official.zip`，800,850 字节。压缩包保留完整内容，仅提取与当前目标相关的 20 条轻／中击音效。
- 原许可：`kenney/License.txt`。包内明确写明 Creative Commons Zero / CC0，允许个人、教育和商业项目使用。
- 提取原文件：`kenney/originals/*.ogg`。
- 工作台兼容副本：`kenney/wav/*.wav`，保留采样率与声道，解码为 24 位 PCM。原包提供的是有损 OGG，转换为 WAV 不会恢复已经丢失的信息；这些 WAV 不是原生无损录音。
- 不直接使用 heavy、碎裂、脚步和其他冲击素材填充 ASMR 类别。light / medium 仍需试听确认是否尖锐、是否适合近耳呈现。

## Oculus：布料动作

- 发布方：[Meta Open Sound / Oculus Audio Pack](https://github.com/facebookincubator/Meta-open-sound/tree/main/corpora/oculus-audio-pack)。
- 原始下载：[官方 WAV 发布包](https://github.com/facebookincubator/Meta-open-sound/releases/download/oculus-audio-pack-v1.0.0/meta-open-sound-oculus-audio-pack-wav.zip)。
- 通过服务器公开支持的 HTTP Range 取得目标原始 WAV 和许可记录，没有下载整份约 360 MB 的发布包，也没有用预览音频替代原始 WAV。
- 文件：`meta_oculus/CLOTHMvmt_ClothingMovement_OS_01.wav` 至 `04.wav`。
- 四条 WAV 均通过 ZIP CRC 检查，并逐条匹配官方包中 `SHA256SUMS` 的 SHA-256。
- `meta_oculus/LICENSE` 与 `meta_oculus/ATTRIBUTION.md` 保留原文。该音效集合是 **CC BY 4.0**，不是仓库其他乐器集合使用的 CC0；发布、再分发素材或其成品时须按记录保留署名与许可，并说明修改。
- 未将 MovementWithGear、旗帜迎风拍打或木材／金属的恐怖摩擦音当成轻柔布料或连续轻摩擦。

## 试听与后续筛选

打开 `data/asmr/candidates/2026-12-09/audition.html` 可逐条播放本地 WAV，播放新条目会暂停其他条目。试听页不做响度归一化、自动播放、循环或空间加工，保留候选差异。

`manifest.json` 保存每条候选的文件路径、材质、动作、力度标签、作者、许可、来源和下载地址、日期、SHA-256、原格式、采样率、声道、时长、采样峰值与 RMS。原包另存 SHA-256。元数据中的未知项与 `pending_listening` 状态明确保留。

本轮验证 24 条文件全部可解码、样本有限、非全静音；24 个 WAV 哈希互不相同，无采样达到或超过数字满刻度。这不是完整质量分析，不能排除有损编码失真、底噪、刺耳频段、重建峰值超限或不舒服的瞬态。未声称完成 LUFS / 真峰值测量或人工试听。

下一步优先补刷毛与连续轻摩擦的长动作原始录音，再通过试听选出适合近耳编排的候选。木质与玻璃目前多为短促游戏音效，适合动作变体试验，是否保留到精选库取决于听感。正式导入时应带入来源、许可与正确空间类型；布料素材的署名记录应随使用它的成品保留。
