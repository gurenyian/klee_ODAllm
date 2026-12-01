# 兼容入口：在线自动化流程

当前入口已固定为 [离线链接与新进程重启](offline-workflow.md)。本文仅保留历史在线 ABI 说明，旧在线 CLI 已禁用；新实验使用仓库根目录的 `run_offline.py`，且须事先确认模式和版本。以下旧命令不属于当前获准的实验流程。历史初版见 [通用离线指南](generic-runner.md)。

## 运行前准备

需要固定的 Git commit、与该版本一致的 `compile_commands.json`、构建产物、Clang/LLVM 13、应用[在线补丁](../examples/online_summary/klee-v3.2-online-c-complete.patch)并重新构建的 KLEE 3.2，以及模型配置。工具会检查编译数据库和对象文件；项目特有的外部库链接选项仍需提供。完整的安装、参数和能力边界见 [AUTO.md](../examples/online_summary/AUTO.md)。

## 单案例

```bash
python3 examples/online_summary/run_auto.py \
  --repo /path/to/repo --commit FULL_SHA \
  --compile-commands /path/to/build/compile_commands.json \
  --target-file src/target.c --target changed_function \
  --output evidence/new-online-run --budget 180
```

目标函数唯一时可省略 `--target-file` 和 `--target`；否则工具会列出歧义并停止。`--sources` 可显式列出翻译单元；省略时需要编译数据库对应的对象文件可供分析。预算和输入域由实验配置决定，不能把候选摘要加载成功等同于覆盖率提升。

## 完整链路

1. [自动 harness](../harness_auto.py)收集目标、修改行、类型、调用者、原测试、构造器和编译参数；LLM 生成初始化、符号输入映射、一次目标调用、结果观察及清理代码。编译、KLEE 探测和原代码回放通过后才使用该入口。
2. [在线选点](../examples/online_summary/dynamic.py)只把修改目标的直接仓库内调用列为候选站点；更深层调用仅提供状态与副作用上下文。无法绑定的跨层效果、受保护的修改区域和不支持的 ABI 会被记录并保留原函数。
3. KLEE 到达站点时导出当前实参、可解析的指针对象与有限嵌套字段；[摘要请求](../examples/online_summary/typed_request.py)还包含函数源码、调用映射、AST 推导的内存写入和修改区域目标。生成的 C stub 经检查、编译并尝试在同一 KLEE 状态加载；失败时执行原函数。
4. 基线和策略两组 KLEE 输入都在原始程序上回放。只用原代码回放的修改行覆盖、有效输入和完整耗时评价结果。[报告](../examples/online_summary/run_dynamic.py)分别记录扫描、候选、请求、加载、实际使用和覆盖，不把它们混为一个数字。

## 批处理

```json
[
  {
    "name": "case1",
    "repo": "/path/to/repo",
    "commit": "FULL_SHA",
    "compile_commands": "/path/to/build/compile_commands.json",
    "target_file": "src/target.c",
    "target": "changed_function",
    "budget": 180
  }
]
```

将 JSON 保存为 `cases.json`，然后运行：

```bash
python3 examples/online_summary/run_auto_batch.py \
  --cases cases.json --output-root evidence/new-batch \
  --klee /path/to/patched/klee
```

每个案例使用独立输出目录。一个案例拒绝 harness 或实验失败时，其他案例仍继续；`summary.json` 记录逐项状态，只有全部完成时命令返回成功。输出目录必须是新目录。

## 当前能力边界

- harness 需要有源码或测试支撑的初始化；真实文件、复杂构造器、回调和外部环境可能仍需补充配置或被拒绝。
- 通用 ABI 支持常见整数与部分指针；指针返回值、某些复杂声明、无法唯一解析的符号指针及一般 pthread/FLS TLS 尚未完整支持。
- 可绑定已有 KLEE 内存对象及部分嵌套指针；特定 `git_str_init` 适配器经原分配器执行分配与释放，但不代表通用动态内存所有权模型。
- 最新 graph 与 index 两例分别扫描到 7 和 5 个直接依赖，安全筛选后候选及实际使用摘要均为 0。它们验证了筛选与回退行为，未显示覆盖提升。

## 文件位置

| 位置 | 作用 |
| --- | --- |
| `harness_auto.py` | 自动收集上下文、生成及验证入口 |
| `examples/online_summary/run_auto.py` | 当前单案例主入口 |
| `examples/online_summary/run_auto_batch.py` | 多案例运行与汇总 |
| `examples/online_summary/{dynamic.py,generic_abi.py,typed_request.py,run_dynamic.py}` | 选点、参数绑定、摘要请求与执行 |
| `examples/online_summary/klee-v3.2-online-c-complete.patch` | KLEE 运行时状态接口补丁 |
| `tests/` | 自动化与边界条件检查 |
| `fixtures/`、`notes/` | 可复现样例与历史研究记录 |
| `evidence/`、`upstream/` | 本地运行结果与缓存，Git 忽略 |
