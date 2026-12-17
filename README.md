# agent-collab

轻量级多 Agent 协作框架（Python v0.2）：主 Agent（如 Gemini / Antigravity）通过 MCP + Skill 调度本地辅助 Agent（首期支持 DeepSeek Harness `dsh`）执行任务、实时观测进度与 Token 消耗、客观追踪变更（兼容 Git 与非 Git 项目）、自动校验汇报差异，并支持原生续聊返工与按轮次一键回滚。

## 架构概览

1. **主 Agent 接入层 (`src/agent_collab/host/` 与 `skills/`)**：
   - 运行时入口：标准 MCP Server（`MCPServer`）。
   - 内置技能套件（`skills/`）：
     - `agent-collab`：多 Agent 协作调度、路由门槛、双轨验收与回滚 SOP。
     - `dev-by-spec-make` / `dev-by-spec` / `dev-by-spec-coding`：分层规范驱动开发技能组，已与 `agent-collab` 双向打通（规范与计划审核由主 Agent 独占把关，批准后的编码 Task 阶段可无缝委派辅助 Agent 执行）。
   - 宿主安装适配器（`HostAdapter` + `agent-collab-install`）：自动发现并挂载全部内置技能与 MCP 配置到目标主 Agent（内置 Antigravity 全局插件适配，预留 Codex / DeepSeek / Claude Code 等扩展接口）。
2. **统一控制器 (`src/agent_collab/controller/`)**：
   - `WorkerRegistry`：辅助 Agent 注册与健康检查。
   - `TaskManager`：异步任务状态机、跨进程持久化恢复（`load_task` / `list_workspace_tasks`）、返工轮次调度、按轮次回滚（`rollback_round`）及防递归守卫（星型拓扑，禁止辅助 Agent 嵌套调用）。
   - `WorkspaceTracker`：Git（尊重 `.gitignore`）与非 Git（纯文件树快照 + `difflib`）双轨精准增量 Diff，自动过滤系统噪音（`.DS_Store` / `Thumbs.db`），并对客观变更与辅助 Agent 自报摘要做交叉差异校验（`discrepancies`）。
   - `HandoffStore`：将交接文件统一收口在 `<workspace>/.agents/.agent-collab/`，辅助 Agent 临时产物收口在 `<workspace>/.agents/<worker>/`。
3. **辅助 Agent 适配层 (`src/agent_collab/adapters/`)**：统一 `WorkerAdapter` 接口，首期内置 `DeepSeekHarnessAdapter`（`dsh --profile headless --json`，自动复用桌面端账号登录态、可配 `model` / `reasoning_effort`、总超时 + 静默双超时保护、实时 `step`/`last_tool`/`usage` 进度解析与 `--session-id` 续聊）。

## 安装与测试

```bash
uv sync --extra dev
uv run pytest -v
```

## 接入主 Agent

### 方式一：一键安装到 Antigravity（推荐）

安装器默认采用 **`standalone` 独立自托管模式**，会在 `~/.gemini/config/plugins/agent-collab/` 下创建独立虚拟环境并拷贝内置 Skill，彻底与本地开发仓库解耦——即使后续移动、重命名、切分支或修改开发仓库，全局协作 MCP 依然稳定可用，且重启反重力时无需每次执行 `uv run` 同步：

```bash
# 默认 standalone 独立自托管安装（开发修改仓库后重新执行本命令即可原子升级）
uv run agent-collab-install --host antigravity

# 如需开发调试并热同步源码/Skill，可显式切换到 link 模式
uv run agent-collab-install --host antigravity --mode link

# 查看安装状态与健康自检（自动排查断链、缺失目录或失效命令）
uv run agent-collab-install --host antigravity --status

# 卸载
uv run agent-collab-install --host antigravity --uninstall
```

### 方式二：通用 MCP 手动配置示例

在任意支持 MCP 的主 Agent（如 Claude Code / Cursor / Codex）配置中添加，并将 `/path/to/Agents` 替换为本机克隆后的仓库绝对路径：

```json
{
  "mcpServers": {
    "agent-collab": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/Agents",
        "run",
        "agent-collab-mcp"
      ]
    }
  }
}
```
