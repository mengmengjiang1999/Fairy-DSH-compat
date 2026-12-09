# Fairy 语音引擎（MOSS-TTS-Nano 适配层）

这个目录不属于本仓库原有的插件套件，而是给 **SkyWingDN/dsh-fairy-zzz** 皮肤插件的
本地语音引擎补上的一条 MOSS-TTS-Nano 路线（CPU 可跑，适合无显卡的 macOS 用户）。

## 为什么需要它

`dsh-fairy-zzz` 对引擎的约定是「引擎目录里有 `fairy_server.py`，由插件用
`<python> fairy_server.py --port 9800` 拉起」，原设计绑定 GPT-SoVITS。
本适配层实现了同一个约定，但把合成请求转发给本机的 MOSS-TTS-Nano（`18083`），
从而满足「没有 GPT-SoVITS 权重 / 没有显卡」的场景。

```
dsh-fairy-zzz ──POST /tts──> fairy_server.py ──POST /api/generate──> MOSS-TTS-Nano(18083)
```

## fairy_server.py

只依赖 Python 标准库。实现：

- `GET /health` → 200（并探测 MOSS 是否可达，附在 `moss` 字段）
- `POST /tts` `{text, out, speed}` → 调 MOSS `/api/generate`（multipart：
  `text` / `enable_text_normalization=0` / `enable_normalize_tts_text=1` /
  `cpu_threads=4` / `prompt_audio=参考音频`），把返回的 wav 写到 `out`

参考音频查找顺序：`FAIRY_REF_AUDIO` → `<引擎目录>/reference/fairy_ref.wav` →
`~/.dsh/fairy-voice/reference/fairy_ref.wav`（与本仓库 `dsh-fairy-voice` 的约定一致，
两个引擎共用同一段参考音频）。

## 部署清单（引擎目录）

```
<引擎目录>/
  fairy_server.py        # 本目录的适配层
  MOSS/                  # 空目录即可，插件用它识别「MOSS 路线」
  py311/                 # Python 虚拟环境（bin/python3），装好 MOSS-TTS-Nano 依赖
  reference/fairy_ref.wav # 3-10 秒 Fairy 干净人声（自备，不要分发）
  MOSS-TTS-Nano/         # 官方仓库 clone + ONNX 权重（约 760MB，脚本/手动下载）
```

然后把引擎目录填进 dsh-fairy-zzz 的「设置 → Fairy → 语音引擎目录」即可。

## 注意

- **参考音频（Fairy 音色）不是代码，请自备，不要提交进仓库。**
- MOSS-TTS-Nano 代码与权重为 Apache-2.0；官方 ONNX 服务在启动预热时强制加载
  WeTextProcessing（Windows 装不了），本仓库 `tools/moss-tts-server/server.py`
  提供了绕开它的同接口服务端，macOS 亦可使用。
