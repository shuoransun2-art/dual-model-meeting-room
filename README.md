# 双模会议室 · Dual Model Meeting Room

![27 秒会议室演示。GPT 和 Gemini 根据合成试跑表各自回答、交叉互评。用户中途加上 120 MB 的内存上限后，两边重新选择方案 B。](docs/media/meeting-demo.gif)

**27 秒演示** · 真实双模型调用，使用合成数据，等待已压缩。 [观看 MP4](docs/media/meeting-demo.mp4)

在一个窗口请 GPT 和 Gemini 讨论同一份材料。两边先并行独答，再各读对方原话互评一次。你可以中途插话、点名单方、切换模型，或展开回复下方的「调用详情」核对模型和耗时。

A local-first meeting room for GPT and Gemini on macOS. Models answer independently in parallel, then review each other's replies. You can interrupt, attach files, and inspect model receipts from one timeline.

## 快速开始

需要 macOS、Python 3.11 或更新版本，以及各自已登录的 Codex CLI 和 Antigravity CLI。模型可用性和额度取决于自己的账号。确认 `codex --version` 和 `agy --version` 可运行。

在项目根目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
bash launcher/launch_room.sh
```

在 [本机会议室](http://127.0.0.1:8843/) 选择两端模型，发一条消息。可切换「共同讨论」「快速回答」「只问 GPT」「只问 Gemini」。想做成可双击入口，或需要配置 CLI 路径和端口，见 [安装与排错](docs/INSTALL.md)。

## 一分钟演示

运行 `.venv/bin/python examples/make_demo.py` 生成一份无个人信息的 101 MiB 以上合成 CSV，以及一张无字示意图。拖入 CSV，问「首、中、尾三个标记分别在哪一行？数值是什么？请引用原行号。」然后在互评前插一句「先核查最末标记」。标准答案会由生成脚本打印在终端。

## 附件和隐私

- 可提交图片、PDF、文本、表格和 Word 文档。大表在本机解析，按问题提取带定位的材料。发送前可查看准备提交的范围。
- 本地服务绑定回环地址。会议、附件、回执及窗口配置存于 `data/`，可用 `DUAL_ROOM_DATA_DIR` 指定位置。
- 发送时，提问和选中的上下文由各官方客户端交给对应模型服务。两家服务的账号、配额和数据规则分别适用。
- Codex App Server 通道会创建临时会话。完整讨论记录在本应用内维护。

## 测试

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

自动测试使用替身模型覆盖编排、附件、目录刷新、UI 和本机接口行为，不需要模型账号。要验证当前客户端和账号是否可用，请通过界面发起一次短讨论并查看双方调用详情。

## 许可证

[MIT](LICENSE)。项目独立于 OpenAI 和 Google，所调用的客户端和模型服务适用各自条款。
