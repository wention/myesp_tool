# BUGS 登记表

> 来源:2026-12-20 对 pyproject.toml 打包改动(`[build-system]` / `[project.scripts]`)的代码审查。规则:先标记,批量修复阶段再统一处理。

## BUG-001 入口脚本启动时 DEBUG/INFO 日志全部丢失(警告)

- **状态**:已修复(2026-12-20:`basicConfig` 移入 `main()`,格式串复用 `utils.LOG_FORMAT`;已验证入口路径 INFO 写入文件日志)
- **位置**:`myesp_tool/main.py:26`(main 函数)、`myesp_tool/main.py:28`(`__main__` 块)、`myesp_tool/utils.py:11`(setup_file_logging)
- **现象**:经 `uv run myesp-tool` 入口启动时,`logging.basicConfig(level=DEBUG)` 不会执行(它只在 `if __name__ == "__main__"` 块内),root logger 保持默认 WARNING;`setup_file_logging()` 只给 root 挂 handler 不设级别,因此所有子 logger 的 DEBUG/INFO 记录在到达文件 handler 前即被丢弃,连 `utils.py:28` 自己的 `getLogger().info("Log file: ...")` 也写不进文件。文件日志几乎为空,与 `uv run myesp_tool/main.py`(脚本模式有 basicConfig)行为分叉。该路径随本次入口点改动引入。
- **建议修复**:把 `basicConfig(level=DEBUG, ...)` 移入 `main()` 开头,两条启动路径即恢复一致。

## BUG-002 `myesp_tool/test.py` 手工探测脚本随包发布(轻微)

- **状态**:已修复(2026-12-20:移至 `scripts/test.py`,已验证 `myesp_tool.test` 不可导入;构建 wheel+sdist 检查归档,均不含 `myesp_tool/test.py`)
- **位置**:`pyproject.toml:27-28`(`[tool.setuptools.packages.find]`)、`myesp_tool/test.py`
- **现象**:项目从 virtual 包变为可安装包后,包内的手工 RPC 探测脚本 `test.py` 会被一并打进 wheel/sdist。无运行时副作用,仅多余文件。`packages.find` 的 `exclude` 只能过滤包,无法排除包内单个模块。
- **建议修复**:将脚本移出包目录(如仓库根 `scripts/`),或接受现状。
