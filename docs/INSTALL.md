# 安装与排错

## 前置条件

- macOS、Python 3.11 或更新版本、可用的终端。
- 安装 [Codex CLI](https://developers.openai.com/codex/cli/) 和 [Antigravity CLI](https://antigravity.google/docs/install/)，分别在官方客户端完成登录。通过 `codex login status` 和 `agy models` 检查连接。
- Chrome 可选。检测到 Chrome 时用独立应用窗口，否则使用系统默认浏览器。

## 安装与运行

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
bash launcher/launch_room.sh
```

默认地址为 [127.0.0.1:8843](http://127.0.0.1:8843/)。如果端口已有应用在用，通过 `DUAL_ROOM_PORT=8844 bash launcher/launch_room.sh` 选择其他空闲端口。已有会议室实例会复用原窗口。

想在终端查看日志，可用：

```bash
DUAL_ROOM_FOREGROUND=1 bash launcher/launch_room.sh
```

在浏览器打开对应本机地址。按 Control-C 关闭前台服务器。

## 可选的 Mac 应用入口

安装 Xcode Command Line Tools（`xcode-select --install`），在项目根目录运行：

```bash
bash launcher/build_desktop_app.sh
```

双击生成的 `Dual Model Meeting Room.app`。应用依赖同一目录的源码和虚拟环境。如想放到桌面，请创建 Finder 替身。应用在本机生成并使用临时签名。

## 常用配置

| 环境变量 | 功能 |
| --- | --- |
| `DUAL_ROOM_PYTHON_BIN` | 指定已装依赖的 Python |
| `DUAL_ROOM_CODEX_BIN` | 指定官方 `codex` 可执行文件 |
| `DUAL_ROOM_AGY_BIN` | 指定官方 `agy` 可执行文件 |
| `DUAL_ROOM_DATA_DIR` | 指定本机数据目录，推荐绝对路径 |
| `DUAL_ROOM_PORT` | 自定义本机端口 |
| `DUAL_ROOM_NO_OPEN=1` | 启动后台服务后省略自动打开窗口 |

程序找不到模型时，先检查官方客户端的登录、额度和模型目录，再在会议室刷新模型列表。服务无法启动时查看 `data/logs/server.log` 或改用前台模式。CLI 更新后若出现协议错误，可从回复中的调用详情查看实际通道和错误信息。

公开分享项目时，排除 `data/` 和自生成记录。日志和回执可能涉及本机路径或会议材料，分享前逐项检查。
