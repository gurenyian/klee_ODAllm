# Commit 级 KLEE 3.2 覆盖率基线实验（`formal-commit-01`）

本分支仅保留本次针对 `zlib`、`lz4`、`libgit2` 共 **30 个真实 Commit** 的独立 KLEE Harness 实验代码、清单与正式评测结果，方便直接定位与查阅（不含 `main` 分支其余代码）。

## 目录结构

```text
.
├── README.md                          # 本说明文档
├── baseline.py                        # 核心评测流水线（双目标构建、ext4 8线程回放、llvm-cov、归档）
├── author_commit_harnesses.py         # 30 份 commit 级 harness.c 生成脚本与符号域元数据
├── commit-harnesses-manifest.json     # 30 个主选 commit 的可移植实验清单（相对路径）
├── commit-harnesses/                  # 30 个 commit 独立目录（各含 harness.c / commit.diff / context.json）
│   ├── zlib/<sha>/
│   ├── lz4/<sha>/
│   └── libgit2/<sha>/
├── results/
│   └── formal-commit-01/              # 120s × 3 串行正式实验结果（90/90 有效运行）
│       ├── summary.csv                # 30 commit 中位数与范围汇总表
│       ├── summary.json               # 结构化汇总 JSON
│       └── runs.csv                   # 全部 90 次单次运行明细
├── coverage_counts.py                 # llvm-cov 改动行 / 改动分支 / 模块行统计口径实现
├── freeze.py / review.json            # 提交冻结与 API 审阅映射
├── test_coverage.py                   # 覆盖率统计单元测试
├── verify_llvm.py / verify_budget.py  # LLVM 覆盖口径与时间预算自检脚本
└── zlib.c / lz4.c / libgit2.c         # 旧版固定模板对照驱动（formal-02 参考）
```

## 实验配置与核心结果（`formal-commit-01`）

- **环境**：WSL Ubuntu 22.04，KLEE 3.2 Snap（revision 22，默认搜索策略 + `klee-uclibc`），Clang/LLVM 13.0.1。
- **预算**：30 commits × 3 次串行重复 × 120 s 时间预算 / 2 GiB 内存上限（共 90 次正式运行）。
- **核心结果**：
  - 有效运行：**90 / 90**（24 次 `finished` + 66 次 `budget_exhausted: time`，0 次失败）
  - 测试用例：**187,170 / 187,170** 个 `.ktest` 全部通过原生覆盖率回放（100%）
  - 改动行覆盖率（对比旧模板 `formal-02`）：
    - `zlib`：中位 **100.00%** / 均值 **100.00%**（10/10 满分，旧版均值 22.50%）
    - `lz4`：中位 **100.00%** / 均值 **98.81%**（8/10 满分，旧版均值 28.36%）
    - `libgit2`：中位 **100.00%** / 均值 **95.00%**（9/10 满分，旧版均值 67.93%）

## 复现方式

在 WSL Ubuntu 22.04 中，确保 `--sources` 目录下已克隆 `zlib`、`lz4`、`libgit2` 三个 Git 仓库并包含 `commit-harnesses-manifest.json` 所列 SHA：

```bash
python3 baseline.py   --sources /path/to/sources   --manifest commit-harnesses-manifest.json   --output /path/to/output-repro   --seconds 120 --repeats 3 --per-project 10
```

单仓库 5 秒快速预试跑示例：

```bash
python3 baseline.py   --sources /path/to/sources   --manifest commit-harnesses-manifest.json   --output /path/to/pilot-zlib   --project zlib --seconds 5 --repeats 1 --per-project 10
```
