# agent-collab

轻量级多 Agent 协作框架（Python v0.3）：主 Agent（如 Gemini / Antigravity）通过 MCP + Skill 调度本地辅助 Agent（首期支持 DeepSeek Harness `dsh`）执行任务，支持无冲突模块并行派发（`allowed_paths` 作用域隔离 + `wait_tasks` 流水线等待）、沙箱缓存自动重定向与本地虚拟环境直达提示、低上下文开销的紧凑轮询遥测（耗时 + 缓存命中率）、兼容 Git 与非 Git 项目的客观变更追踪与越界/差异告警，以及原生续聊返工与并行安全回滚。

## 架构概览

1. **主 Agent 接入层 (`src/agent_collab/host/` 与 `skills/`)**：
   - 运行时入口：标准 MCP Server（`MCPServer`），提供 `dispatch_task`、`wait_task`（默认 60s 紧凑视图）、`wait_tasks`（多任务并发等待，支持 `first_completed` / `all_completed`）、`get_task_diff`、`request_revision`、`rollback_round`、`accept_task` 等工具。
   - 内置技能套件（`skills/`）：
     - `agent-collab`：多 Agent 协作调度、路由门槛、无冲突并行派发、轮询节奏与双轨验收 SOP。
     - `dev-by-spec-make` / `dev-by-spec` / `dev-by-spec-coding`：分层规范驱动开发技能组，已与 `agent-collab` 双向打通（规范与计划审核由主 Agent 独占把关，批准后的编码 Task 阶段可按文件白名单串行或并行委派辅助 Agent 执行）。
   - 宿主安装适配器（`HostAdapter` + `agent-collab-install`）：自动发现并挂载全部内置技能与 MCP 配置到目标主 Agent（内置 Antigravity 全局插件适配，预留 Codex / DeepSeek / Claude Code 等扩展接口）。
2. **统一控制器 (`src/agent_collab/controller/`)**：
   - `WorkerRegistry`：辅助 Agent 注册与健康检查。
   - `TaskManager`：异步任务状态机、同工作区并行写任务作用域冲突守卫（`allowed_paths` + `ParallelConflictError`）、批量并发等待（`wait_tasks`）、沙箱可写缓存目录自动注入（`UV_CACHE_DIR` / `PIP_CACHE_DIR` / `XDG_CACHE_HOME` / `TMPDIR` 等指向 `.agents/.agent-collab/cache/`）、跨进程持久化恢复（`load_task` / `list_workspace_tasks`）、并行安全回滚（`rollback_round`）及防递归守卫。
   - `WorkspaceTracker`：Git（尊重 `.gitignore`）与非 Git（纯文件树快照 + `difflib`）双轨精准增量 Diff，自动过滤系统噪音（`.DS_Store` / `Thumbs.db`），支持并行兄弟任务领地自动剥离（`excluded_concurrent_changes`）、白名单越界告警（`out_of_scope_changes`）与自报摘要交叉差异校验（`discrepancies`）。
   - `HandoffStore`：将交接文件统一收口在 `<workspace>/.agents/.agent-collab/`，辅助 Agent 临时产物收口在 `<workspace>/.agents/<worker>/`，并在派发提示词中自动探测本地虚拟环境（如 `.venv/bin/python -m pytest -q`）与注入文件白名单红线。
3. **辅助 Agent 适配层 (`src/agent_collab/adapters/`)**：统一 `WorkerAdapter` 接口，首期内置 `DeepSeekHarnessAdapter`（`dsh --profile headless --json`，自动复用桌面端账号登录态与模型默认配置、默认 `reasoning_effort="high"` 并自动兼容归一化 `deepseek-flash` 不支持的 `medium`、透传 `--add-dir`、总超时 + 静默双超时保护、实时 `step`/`last_tool`/`usage` 进度解析与 `--session-id` 续聊）。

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
