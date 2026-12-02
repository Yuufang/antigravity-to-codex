<p align="center">
  <img src="assets/logo.png" alt="Antigravity to Codex 标志" width="96" height="96" />
</p>

# Antigravity to Codex

[English](README.md) | 简体中文

让 Antigravity 把任务派发到你已打开的 Codex 桌面会话，并将回复和进度带回 Antigravity。

- 复用会话上下文和工作目录，在 Codex 桌面端实时查看进度。
- 随时在桌面窗口补充指令、审批操作或中止任务。
- 长任务可凭回执分段续等，也可以同步桌面上的手动续聊。

```mermaid
flowchart LR
    A[Antigravity] -->|MCP| B[本地桥接]
    B -->|codex queue| C[Codex 桌面端]
    C --> D[会话日志]
    D -->|只读| B
    B -->|回传状态与回复| A
```

## 环境要求

- macOS，已安装 Antigravity 和 Codex 桌面端
- 支持 `codex queue` 的 Codex CLI，可用 `codex queue --help` 检查
- Python 3.10+，无需安装第三方包

## 安装

```bash
git clone https://github.com/Yuufang/antigravity-to-codex.git
cd antigravity-to-codex
python3 install.py install
```

安装后，在 Antigravity 中输入“列出我最近活跃的 Codex 桌面会话”。升级后，在 **Customizations → Plugins** 中关闭再开启插件即可重新加载。

```bash
python3 install.py status
python3 install.py uninstall
```

升级会保留自定义环境变量。卸载仅移除插件管理的文件，保留你自行添加的文件。

派发任务沿用目标 Codex 桌面会话的权限和模型，如需修改代码，可在该会话底栏切换到可写权限（也可在此切换模型），或在 **设置 → 配置 → 打开 config.toml** 中将默认沙盒设为 `sandbox_mode = "workspace-write"`。

## MCP 工具

| 工具 | 用途 | 完整名称长度 |
| --- | --- | ---: |
| `list_codex_threads` | 列出最近活跃的本地 Codex 会话 | 50 |
| `dispatch_to_codex_desktop` | 派发任务并返回结果或回执 | 57 |
| `read_codex_thread_status` | 凭回执续等，或同步最近回合 | 56 |

完整名称以 `mcp_antigravity-to-codex_bridge_` 开头，均在 64 字符以内。工具结果可能包含会话内容和操作摘要，并将它们带入 Antigravity 对话。

## 配置

编辑 `~/.gemini/config/plugins/antigravity-to-codex/mcp_config.json` 中的 `mcpServers.bridge.env`。

- `ANTIGRAVITY_TO_CODEX_WAIT_SECONDS` 默认 `180`。单次调用预算为 170 秒，可凭回执续等。传入 `wait_seconds=0` 可在提交后直接返回。
- `ANTIGRAVITY_TO_CODEX_PREFIX` 默认 `【AGY】`，设为空字符串即可省略前缀。
- 若 CLI 或会话目录位于自定义位置，可设置 `CODEX_CLI_PATH` 或 `CODEX_HOME`。

## 测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```
