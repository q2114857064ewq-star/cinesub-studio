# alass 2.0.0：随包二进制的来源与源码说明

[返回 README](../README.md)

字幕工坊的 `tools/alass-cli.exe` 是上游 **alass** 的命令行接口，用于自动同步字幕时间轴。

## 上游信息

- 项目：https://github.com/kaegi/alass
- 版本：`v2.0.0`（上游 release 名称为 “Alass 2”）
- tag 对应 commit：`c438ff6344b24319e6804ed42cceb606d63961ea`
- 许可证：GNU General Public License v3.0（全文见 [alass-LICENSE.txt](alass-LICENSE.txt)，也来自上游源码包中的 `LICENSE`）
- 上游 release：https://github.com/kaegi/alass/releases/tag/v2.0.0

## 本仓库收录的文件

| 文件 | 大小（字节） | SHA-256 |
| --- | ---: | --- |
| `alass-cli.exe` | 3,502,680 | `9bc1f13a923590047603858149414d49d718a0629738cccf1bb35a2a6cee3f60` |
| `alass-2.0.0-source.tar.gz` | 3,999,274 | `ce88f92c7a427b623edcabb1b64e80be70cca2777f3da4b96702820a6cdf1e26` |

- 可执行文件报告版本：`alass-cli 2.0.0`（在本机执行 `tools\alass-cli.exe --version`）。
- 源码包是从上述 tag 下载的未经修改的源码快照：`https://codeload.github.com/kaegi/alass/tar.gz/refs/tags/v2.0.0`。
- 本仓库只随附 `alass-cli.exe`（不带上游 Windows 包里的 FFmpeg 副本）；运行时使用系统 PATH 中的 `ffmpeg` / `ffprobe`，也可以用上游的环境变量 `ALASS_FFMPEG_PATH` / `ALASS_FFPROBE_PATH` 指定。
- CineSub Studio 未修改 alass 的源代码或命令行行为。

## 从源码重建

上游源码包顶层包含 `alass-cli/`、`alass-core/`、`Cargo.toml`、`README.md` 和 `LICENSE`。按照上游 README：

1. 安装 [Rust 与 Cargo](https://www.rust-lang.org/tools/install)，以及 C 编译器（gcc 或 clang，alass 的语音活动检测模块用 C 编写）。
2. 解压 `alass-2.0.0-source.tar.gz`，进入 `alass-2.0.0/`。
3. 执行 `cargo build --release`（或在已安装 Rust 的环境执行 `cargo install alass-cli`）。
4. 对齐原视频时还需要 `ffmpeg` 与 `ffprobe`。

上游还提供 `MakefileWindows64` 用于构建 Windows 64 位发布包；完整细节以上游 README 和 Makefile 为准。
