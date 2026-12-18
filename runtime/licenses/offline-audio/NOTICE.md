# 离线提示音解码器 · Windows x64

`runtime/audio/wcr-decode.exe` 是项目用 `decode-stdin.c` 与 FFmpeg **8.1.4** 静态链接自编的独立进程，不是来自下载站的 FFmpeg EXE。桌面应用不链接 FFmpeg；只通过匿名标准输入管道交付子进程内的只读文件句柄，通过标准输出管道接收分块 PCM。运行无需安装播放器、第三方 codec、Windows Media Foundation 或 VC++ 运行库。播放 PCM 使用 Windows 音频输出设备。

## 对应源码、许可证与校验

- FFmpeg 版权归 FFmpeg 开发者；本二进制的配置未启用 GPL、version3、nonfree 或外部 codec。该 FFmpeg 构建及 `decode-stdin.c` 按 LGPL 2.1 或更新版本提供。`COPYING.LGPLv2.1` 包含许可证正文；未改动的上游源码随二进制提供（压缩档同目录），`build-source.ps1` 可重编/链接含本适配器的独立程序。FFmpeg 部分不归本项目所有；许可证授予的修改、重建、调试许可不变。对 AAC/WMA 等编解码器的专利状态未作法律判断。[FFmpeg 许可说明](https://ffmpeg.org/legal.html)
- [`ffmpeg-8.1.4.tar.xz`](https://ffmpeg.org/releases/ffmpeg-8.1.4.tar.xz) SHA-256 `8155BDAF6640BFCEC206D543A152832D1737A225EB64EDF7D9E4F912F0F04BAC`；随附 [签名](https://ffmpeg.org/releases/ffmpeg-8.1.4.tar.xz.asc) 和 [公钥](https://ffmpeg.org/ffmpeg-devel.asc)。在独立临时 keyring 中验证 `VALIDSIG FCF986EA15E6E293A5644F10B4322F04D67658D8`，与 [官方下载页指纹](https://ffmpeg.org/download.html#releases) 一致。
- `wcr-decode.exe` SHA-256 `68C1E179153C67339A9678013F380B790DECDE369CFD792C69883FFC51AD050B`。PE 导入表只有 Windows 自带 `KERNEL32.dll`、`bcrypt.dll`、`msvcrt.dll`；编译器未随软件分发。
- 构建工具： [w64devkit 2.11.0 x64](https://github.com/skeeto/w64devkit/releases/tag/v2.11.0) 的 `w64devkit-x64-2.11.0.7z.exe`（发布 API 提供 SHA-256 `54C2BB9962E8A30C8270E34C5EFC3D5FEE579F53087FA7D435B95FBBA2AF7B2B`，本地用系统 `tar.exe` 解包，未执行自解包器），另用 Git for Windows 的 `usr/bin` 提供 configure 所需 POSIX 工具。将两个 `bin` 路径传给 `build-source.ps1 -W64DevkitBin … -PosixToolsBin …`；输出留在系统 TEMP，脚本不联网/打包。更新来源时需重新核对许可、安全编译选项及测试，并一起更新程序和便携配置内的哈希 pin。

## 音频范围与资源上限

- 按实际数据探测，而非文件后缀：已启用 AIFF/常用 PCM、FLAC、Ogg Vorbis/Opus、MP3、ADTS AAC、M4A/MP4 中的 AAC/ALAC、ASF/WMA1/2/Pro/Lossless、WAV PCM/部分 ADPCM，以及部分 CAF、AC-3、APE、WavPack、Matroska/WebM 音轨。未列出的容器/编码组合、DRM、播放清单、外部引用和超限输入不在承诺范围；即便后缀相同，也要以实际验证结果为准。
- 桌面端先检查进程处于普通权限，再打开明确选择的本机普通文件；不接受 URL、UNC、映射盘、设备路径、替代数据流或重解析位置。辅助进程加入 Job 后才收到 8 字节只读句柄值，无文件路径参数。FFmpeg 仅通过该句柄分块读取和在 64 位文件范围内 seek，不启用网络或任何 FFmpeg 协议，外部 I/O 回调恒返回 `EACCES`。导入用同一只读句柄完整验证后再复制、绑定。
- 播放和导入不设固定时长或文件字节数上限；容器、可用磁盘空间及解码资源限制仍然适用。最终 PCM 为 48 kHz 双声道 32 位浮点，按 32 KiB 块处理；播放队列最多保留 6 个待播 PCM 块，满后施加背压。单个桌面进程同时只运行一个 helper；播放期间验证遇到占用会提示先停止。Windows Job 仍限制 256 MiB 和一个进程，关闭即回收。原整次 15 秒墙钟和 10 秒用户 CPU 限额已改为 I/O 无进展超时（启动完整性校验、等待一个 PCM 块或退出各 15 秒，不计播放背压）；允许持续有进展的长音频，累计 CPU 时间不再封顶。管道和 Job 限额不是对任意原生代码的 OS 网络隔离。
