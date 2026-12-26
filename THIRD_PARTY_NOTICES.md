# 第三方组件与外部依赖声明（THIRD_PARTY_NOTICES）

本项目的自有源码采用 MIT 许可（见 `LICENSE`）。下列第三方组件的许可与归属不因本项目而改变。

## 随本发布包分发的组件：alass 2.0.0

- 文件：`tools/alass-cli.exe`（命令行程序）
- 用途：通过独立子进程对字幕与视频音频进行自动时间轴对齐。
- 许可：GNU General Public License v3.0（全文：`tools/alass-LICENSE.txt`）。
- 上游与版权：https://github.com/kaegi/alass ，版权归 alass 作者及其贡献者所有。
- 对应源码：`tools/alass-2.0.0-source.tar.gz`（上游 v2.0.0 tag 的源码快照，SHA-256 与重建说明见 `tools/ALASS-SOURCE.md`）。
- 本发布版随附 alass 的许可证与对应源码，以满足 GPLv3 对二进制再分发的要求。重新分发本包时请保留这些文件。

## 可选在线字幕源（不随本包分发）

本软件内置的在线查询是**可选、可关闭**的：只有目标语言为简体中文且开启“优先套用现成字幕组译文”时才会使用；默认顺序为 迅雷字幕 → 射手网(伪) Assrt，可在设置中取消勾选某个来源或用 ↑ ↓ 调整顺序。启用时会发送从片名 / 文件名提取的关键词与集数，并把匹配的字幕缓存到本机 `data\subtitle_library\`，不上传视频、音频或账号。

- **迅雷字幕**（v2.6.0 起，默认优先级第 1）：通过公开字幕索引接口 `api-shoulei-ssl.xunlei.com` 查询关键词，并按返回的直链下载匹配的字幕文件，缓存到 `data\subtitle_library\thunder\`。不需要登录；本项目不附带其客户端或 SDK。
- **射手网(伪) Assrt**（v2.2.0 起，v2.6.0 起为默认第 2 个来源）：访问 https://assrt.net 搜索字幕包，下载缓存到 `data\subtitle_library\assrt\` 后解压并评分。

本包不包含上述站点的源码、网页、字幕文件或下载缓存。站点的可用性、条款与字幕版权归原站点、字幕组及原作者所有；下载的字幕仅供个人学习与本地字幕制作，请勿商用。如不希望联网，可把两个来源都取消勾选，或关闭“优先套用现成字幕组译文”。本项目与这些站点无隶属或背书关系。

## 不由本包分发的外部依赖

下列软件/模型由用户按说明从各自上游单独安装；它们不在本仓库或发布 ZIP 中，受各自许可约束：

- **FFmpeg / ffprobe**：系统 PATH 中单独安装，用于音视频探测、音频提取与视频封装/重编码。请遵循所用 FFmpeg 构建的 LGPL/GPL 条款。
- **Python 3.14** 及 `requirements.txt` 中的 Python 包（faster-whisper、CTranslate2、NumPy、Hugging Face Hub、NVIDIA CUDA 运行库等）：安装时由 pip 从 PyPI 获取，具体许可见各包的发行说明与许可证文件。
- **Ollama**（本机模型运行时）：从 Ollama 上游单独安装；模型通过 `ollama pull` 下载。
- **Whisper large-v3 / faster-whisper-large-v3** 模型权重：通过 `_download_model.py` 从 Hugging Face / 镜像获取，未随包分发。
- **Qwen 模型**（qwen3.8:27b、qwen3:8b-q4_K_M、qwen3:32b-q4_K_M、qwen3.8:27b-q8_0 等）：通过 Ollama 拉取，未随包分发；请遵循模型各自的上游许可。
- **alass** 上游 Windows 完整发布包自带的 FFmpeg 等组件：本仓库仅收录 `alass-cli.exe` 与源码，不包含它们。

所有第三方名称或商标仅用于说明与互操作，归各自所有者所有。
