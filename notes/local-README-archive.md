# libgit2 提交级 KLEE + 按需摘要试验

**2026-10-17 研究目标已确认：在有限总测试预算内，用 LLM 按需内部依赖摘要辅助 KLEE 提高新 Commit 修改区域的真实覆盖率，并降低复杂依赖执行成本。** 完整输出 Oracle 和漏洞发现不再是主目标或选例前提，详见[需求确认](notes/research-requirements-20261017.md)。下文保留已有离线原型与历史验证结果；这些结果尚未证明修改区域覆盖率提高。

**单例自己运行**：在 Windows PowerShell 的本目录执行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\run_int64.ps1`。它在新目录重新构建、检查、运行 KLEE 并回放真实库；默认复用已验证的历史 LLM 输出，加入 `-FreshLlm` 则重新请求项目模型。固定原案例的摘要候选，单独保留本次实测选择判断；完整分步命令和查看结果方式见 [整数案例复现说明](notes/int64-reproduction-20261020.md)。

**2026-10-19 多提交策略实验已完成**：入口 `commit_policy_experiment.py`，三个真实 commit、六次新的 `deepseek-chat` 请求，采用两个依赖摘要；叶函数候选未改善探测成本，回退真实实现。真实库回放的所选修改行覆盖率基线与策略均为 100%，本轮覆盖提升为零；计入模型与检查成本后总计费耗时增加。完整过程、原始目标代码、逐项选择及证据见 [三例实验报告](notes/multicommit-policy-20261019-report.md)，数据见 [results.json](evidence/multicommit-policy-20261019/results.json)。当前仍为离线探测后摘要，未实现 KLEE 运行时注入。

此前的单依赖入口是 `workflow.py`：AST 上下文包 → 项目 LLM 生成结构化关系 → 程序生成 C 摘要 → 限定域关系核验 → KLEE 与真实库回放。详见 [流程调整说明](notes/workflow-adjustment-20261015.md)。该历史原型保留；Clar 由 `--clar` 可选导出。

新流程已实际运行：19 份 KTest，去重为 7 个字符串；fix 真实库 19/19 符合预期，parent 10/19。见 [新结果](evidence/workflow-v2-20261015-r2/validation.json) 和 [输入输出](evidence/workflow-v2-20261015-r2/testcases.md)。结构/适用性检查 7 项通过；故意错误的结束指针关系被 KLEE 检出；255 份历史证据文件哈希保持不变。

```powershell
Set-Location D:\libgit2-klee-oda
# 回读核验新流程证据，不重新调用模型或运行 KLEE
python audit_workflow.py
```

下面的 `fullflow.py` / `generate_fullflow.py` 实验作为历史基线保留。见 [原流程与实例讲解](notes/fullflow-20261015-report.md) 和 [历史输入输出](evidence/fullflow-20261015/testcases.md)：19 个 KTest 在 fix 真实库上 19/19 通过，parent 10/19；当时 8 个不同输入的 Clar 测试 fix 8/8、parent 3/8。新旧代表输入不同，统计分开记录。

复核当前保存的证据（PowerShell；本机 WSL）：

```powershell
wsl -d Ubuntu-22.04 --user root --cd /mnt/d/libgit2-klee-oda -- python3 fullflow.py verify
```

下文保留旧实验的生成方式和结果。本轮 `strlen` 使用 libc 原实现，溢出宏保留编译器内建操作，只有诊断副作用作 No-op，另有经限定域等价检查的解析摘要用于对照。历史章节中的四函数摘要及 32 字节 strlen 上界不适用于本轮实现。

本目录是独立项目。目标是从 libgit2 提交的目标函数和直接依赖出发，由 LLM 生成依赖函数摘要及 KLEE 入口，再比较修复提交与父提交。这里没有复制 Wine 源码或 Wine 专用的 RAG 索引。

## 当前固定案例

- 修复提交：`1e9bbdc068642beb7cecd780d4c58e9571a0d787`
- 父提交：`95ff8c2baceb270469657663ded9934d5faf5627`
- 目标：`git_config_parse_int64`，配置整数带 K/M/G 后缀时的溢出处理
- 上游测试：`config::read::number_suffix_overflow`

`pilot.py` 从 `artifacts/fix` 和 `artifacts/parent` 提取两版原始目标函数；通过 `llm_integration/llm_client.py` 调用 LLM，生成四个直接依赖的摘要和测试入口。生成时保存 prompt、原始回复和 JSON 到 `artifacts/`。已有 JSON 时会复用它们，便于复现同一试验。`artifacts/harness_*.c` 中的依赖函数和 `main` 均来自 LLM 输出，目标函数来自上游源码。

## 目录

| 路径 | 内容 |
| --- | --- |
| `workflow.py` | 当前上下文、结构化摘要生成和离线验证入口 |
| `audit_workflow.py` | 新流程证据回读、数学期望和历史保留检查 |
| `pilot.py` | 单案例生成与组装入口 |
| `llm_integration/llm_client.py` | 从原项目复制的 OpenAI 兼容客户端 |
| `llm_integration/local_llm_config.py` | 本机配置副本，含凭据，已列入 `.gitignore` |
| `artifacts/` | 上游源码片段、LLM 输入输出、生成的 C 文件 |
| `upstream/` | 两个精确提交的完整源码归档，供独立重建 |
| `evidence/` | KLEE 日志、KTest 与断言错误归档 |
| `notes/` | 候选选择、实验过程和结果 |

## 本机重新组装

在该目录运行：

```powershell
python -m pip install -r requirements.txt
python pilot.py
```

两份已有的 LLM JSON 会被复用。要对新提交重新生成，需要先替换源码片段、目标函数及上游测试，并配置 `ODA_LLM_API_KEY`、`ODA_LLM_MODEL` 等环境变量或本机配置。当前 `pilot.py` 固定服务于这一提交，还不是通用提交扫描器。

## Ubuntu 上重跑 KLEE 与真实库回放

将 `upstream/*.tar.gz`、`artifacts/harness_*.c` 和 `artifacts/native_main.c` 复制到 Ubuntu 上同一个空目录，在该目录运行（需要 Clang 15、KLEE 及 libkleeRuntest）：

```bash
mkdir -p fix parent
tar -xzf fix.tar.gz -C fix --strip-components=1
tar -xzf parent.tar.gz -C parent --strip-components=1
cmake -S fix -B build_fix -DBUILD_TESTS=ON -DBUILD_CLI=OFF -DBUILD_EXAMPLES=OFF -DUSE_SSH=OFF -DUSE_HTTPS=OFF -DUSE_AUTH_NTLM=OFF -DCMAKE_BUILD_TYPE=Debug
cmake --build build_fix --target libgit2_tests libgit2package -j 4
./build_fix/libgit2_tests -sconfig::read::number_suffix_overflow -t
cmake -S parent -B build_parent -DBUILD_TESTS=OFF -DBUILD_CLI=OFF -DBUILD_EXAMPLES=OFF -DUSE_SSH=OFF -DUSE_HTTPS=OFF -DUSE_AUTH_NTLM=OFF -DCMAKE_BUILD_TYPE=Debug
cmake --build build_parent --target libgit2package -j 4
clang-15 -fno-builtin -I/usr/local/include -emit-llvm -c -g -O0 -Xclang -disable-O0-optnone harness_fix.c -o harness_fix.bc
clang-15 -fno-builtin -I/usr/local/include -emit-llvm -c -g -O0 -Xclang -disable-O0-optnone harness_parent.c -o harness_parent.bc
klee --libc=uclibc --max-time=60 --output-dir=klee_fix harness_fix.bc
klee --libc=uclibc --max-time=60 --output-dir=klee_parent harness_parent.bc
clang-15 -I fix/include -I/usr/local/include native_main.c -Lbuild_fix -L/usr/local/lib -lgit2 -lkleeRuntest -o native_replay
KTEST_FILE=klee_parent/test000002.ktest LD_LIBRARY_PATH="$PWD/build_fix:/usr/local/lib" ./native_replay
KTEST_FILE=klee_parent/test000002.ktest LD_LIBRARY_PATH="$PWD/build_parent:/usr/local/lib" ./native_replay
```

最后两行使用同一个失败 KTest：修复版应以 0 退出，父提交应在 `ret != 0` 断言处失败。`evidence/evidence_20261010.tgz` 保存了本次运行的 KTest、日志和断言文件。

## 已验证的结果

在 Ubuntu 上用 Clang 15 编译生成的两份 harness，以 KLEE 运行：修复版完成 6 条路径，生成 6 个测试，无断言错误；父提交触发 `ret != 0` 断言，生成的失败 KTest 对应输入 `51539607552G`。再将同一批 6 个 KTest 经 `artifacts/native_main.c` 连接真实 libgit2 动态库回放：修复版 6/6 通过；父提交的 4 个溢出输入失败，2 个合法输入通过。修复版上游回归测试也通过 1/1。

这些结果验证了此固定案例的提交差异。6 条路径来自上游测试的 6 个输入选择，不能当作整个函数或仓库的完整分支覆盖率。摘要中的 `git_error_set` 是 No-op，因此本试验不验证错误文本和线程局部错误状态。`strlen` 摘要限制在 32 字节内，适用于本案例的输入长度。

## KLEE 自主探索符号字符串（2026-10-12）

为修正上面的固定回归输入选择，本轮通过 `pilot.py` 调用同一 LLM 客户端生成了 `artifacts/harness_main_symbolic_strings_v4.json`。入口用 `klee_make_symbolic(input, sizeof(input), "input")` 符号化完整字符串对象；约束域为“首位 1–9、后九位 0–9、后缀 G/g、结尾 NUL”。没有 `case_idx`，也没有从上游用例数组选输入。harness 用无符号 128 位乘积作独立 oracle。

本机 WSL Ubuntu 22.04 使用 Clang 13 和 KLEE 3.2 执行。修复版 4/4 条路径完成，0 条部分路径、0 个断言错误，生成 4 个测试。父提交生成 3 个测试，KLEE 找到一个 `ret != 0` 断言失败，另有 2 条路径完成、2 条部分路径。生成的输入是：

| KLEE 运行 | 字符串 | 数学结果 | 修复库回放 | 父提交库回放 |
| --- | --- | --- | --- | --- |
| fix | `9100000000g` | 溢出 | 通过，返回错误 | 失败，错误接受 |
| fix | `1000000000g` | 有效 | 通过，结果正确 | 通过 |
| fix | `9100000000G` | 溢出 | 通过，返回错误 | 失败，错误接受 |
| fix | `1000000000G` | 有效 | 通过，结果正确 | 通过 |
| parent | `9000000000g` | 溢出 | 通过，返回错误 | 失败，错误接受 |
| parent | `1000000000g` | 有效 | 通过，结果正确 | 通过 |
| parent | `1000000000G` | 有效 | 通过，结果正确 | 通过 |

这里的字符串字节由 KLEE 求解并写入 KTest，不是仓库原有的六条测试输入。真实库回放使用相同的 KTest：修复版生成的 4 个测试在修复库上 4/4 通过；其中 2 个溢出测试在父提交库上失败、2 个有效测试通过。父提交生成的 3 个测试在修复库上 3/3 通过，在父提交库上溢出反例失败、2 个有效输入通过。父提交的失败也出现在 KLEE harness 与 `.assert.err` 中。

可复核材料位于 `evidence/symbolic-strings-v4/`，包括 KTest、KLEE 运行数据、断言错误、native replay 结果和 bitcode。重跑时复制最新 `artifacts/harness_*.c` 到 WSL 实验目录，再执行：

```bash
clang-13 -fno-builtin -I/snap/klee/current/usr/local/include -emit-llvm -c -g -O0 -Xclang -disable-O0-optnone harness_fix.c -o harness_fix.bc
clang-13 -fno-builtin -I/snap/klee/current/usr/local/include -emit-llvm -c -g -O0 -Xclang -disable-O0-optnone harness_parent.c -o harness_parent.bc
klee --libc=uclibc --max-time=60 --output-dir=fix-symbolic-v4 harness_fix.bc
klee --libc=uclibc --max-time=60 --output-dir=parent-symbolic-v4 harness_parent.bc
```

本轮输入域刻意只覆盖无前导零的十进制 G/g 字符串；它能验证目标修复的乘法溢出路径，但不能代表 K/M 后缀、八进制/十六进制、符号、空白或任意配置字符串的覆盖情况。依赖摘要仍有 `strlen` 32 字节上界，`git_error_set` 仍为 No-op。

## 本机 WSL 重跑（2026-10-12）

按用户要求，后续实验运行在本机 Ubuntu-22.04 WSL，不使用远程实验机。KLEE 3.2 和 Clang 13 已在该 WSL 中运行。本轮从当前 `artifacts/harness_fix.c`、`harness_parent.c` 重新编译 bitcode，并将新 KTest 回放到 WSL 中保留的两版真实 libgit2 动态库。

结果与上次一致：fix 为 4/4 完成路径、0 断言错误；parent 生成 3 个测试并找到 `ret != 0` 断言失败。fix 库通过 7/7 个输入；parent 库对三个溢出输入断言失败，合法输入通过。完整日志、输入映射和逐项回放状态保存在 `evidence/symbolic-strings-wsl-rerun-20261012/`。

新证据目录包括两版 KLEE 输出、KTest、KLEE 日志、bitcode、native replay 程序和逐输入日志。汇总见 `evidence/symbolic-strings-wsl-rerun-20261012/testcases.md`。可从 Windows PowerShell 启动本机 WSL 命令，不依赖远程主机；复跑时先选择新的输出目录，避免覆盖既有证据。

## 归档校验

| 文件 | SHA-256 |
| --- | --- |
| `upstream/fix.tar.gz` | `d836c4043b20f3377d9d967f0d476903ff2b66a9d74ce71b2670b67048373113` |
| `upstream/parent.tar.gz` | `c35e4244b50a398dbdc1fb6e550b99de17fada4dc46b829d322827279874096a` |
| `evidence/evidence_20261010.tgz` | `92d5dc9e47e461d8a17e61c40cb3edceeb16b3385b7a3c17cc97784343aaca59` |
