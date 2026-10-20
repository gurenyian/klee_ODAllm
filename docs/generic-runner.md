# 通用 Commit 初版

输入仓库、commit、目标 C 函数及构建配置，使用手动驱动或 [LLM 自动生成并验证驱动](harness-auto.md)，再建立依赖清单、探测成本、请求 LLM 摘要、检查和选择摘要，随后运行普通 KLEE 与摘要策略两组，用真实实现回放并输出修改行覆盖率及总测试成本。

这是离线初版。支持普通直接调用的 C 源文件；用户提供源文件列表、编译/链接选项及合法初始化。没有自动适配任意构建系统，也没有 KLEE 运行时摘要注入。不保证覆盖率提高。

## 1. 环境

首次配置请先读 [Windows + WSL 环境配置 README](environment/README.md)，完成 KLEE、原生回放和覆盖工具检查后再运行实验。

沿用 README 的 Clang/LLVM 13、KLEE 3.2、Python 3.10+、Git 和 `requirements.txt`。需要 `clang-13`、`opt-13`、`llvm-link-13`、`llvm-cov-13`、`llvm-profdata-13`，以及 KLEE 安装中的 `include/klee/klee.h` 和 `lib/libkleeRuntest.so`。

新入口默认 `--libc=klee`，两组均只输出覆盖新代码的测试；与旧实验默认 uclibc/全部路径输出不同，不能直接混合统计。保留未解析声明的警告证据；实际发生未建模外部调用则停止，不允许将符号值静默具体化后当成功。

Snap 的 KLEE 使用独立 `/tmp`；源码和输出请放在可见的项目目录或用户目录，避免放到系统 `/tmp`。`max_tests` 是 KLEE 的停止阈值，停止时可能额外导出未完成状态，不能当作严格文件数量上限。

## 2. 准备自己的驱动

自动方式将 `harness` 设为 `"auto"` 或省略该字段，按 [自动 harness 指南](harness-auto.md) 运行；手动方式继续使用下面的规范。

驱动必须有 `main`，使用 `klee_make_symbolic` 和 `klee_assume` 明确输入范围，通过真实初始化建立指针、结构体和资源状态，再调用目标。用 `oda_observe` 逐个记录需要保留的返回值、输出参数、修改缓冲区或状态字段。该 API 在 KLEE 中为空操作，在原生回放中输出稳定的十六进制值。

```c
#include "oda_harness.h"
#include "project.h"

int main(void)
{
    unsigned input;
    klee_make_symbolic(&input, sizeof(input), "input");
    klee_assume(input < 4096);
    int result = process(input);
    oda_observe(&result, sizeof(result));
    return 0;
}
```

不要观察地址或结构体未初始化填充字节；输出必须可重复。没有观察输出、驱动无效或真实回放失败时会停止。原测试可以作为初始化和调用序列来源，但需要包装为这样的独立入口。覆盖结论只适用于该驱动，不能证明完整应用入口可达。

## 3. 配置自己的仓库

创建 `experiment.json`，路径使用 `/`：

```json
{
  "repo": "https://github.com/OWNER/PROJECT.git",
  "commit": "完整提交 SHA",
  "target": "process",
  "target_file": "src/process.c",
  "sources": ["src/process.c", "src/helpers.c"],
  "cflags": ["-std=c11", "-Iinclude", "-Isrc"],
  "ldflags": [],
  "harness": "harness.c",
  "input_contract": "描述真实初始化、符号输入范围、对象大小、别名条件、观察字段和未建模环境",
  "budget_seconds": 180,
  "probe_seconds": 5,
  "max_tests": 128,
  "max_candidates": 2
}
```

- `repo` 可为远程 URL，或相对于配置文件的本地 Git 仓库路径。源码复制到输出目录，以精确 commit 分离检出；原仓库不变。远程只获取该提交及父提交。
- `harness` 相对于配置文件；`sources`、`target_file`、`cflags` 中的相对路径相对于检出的源码根。编译器选项来自用户，不猜测项目配置。需要生成头文件的项目应先提供对应支持，初版没有通用 configure 步骤。
- 只编译列出的完整翻译单元。保留其真实代码和头文件，通过不可达代码删除清理无关链接引用，不做人工函数语义切片。原生链接也删除未引用代码。
- 目标必须在 commit 中有新增/修改的可执行行。纯删除、宏生成的目标定义、间接调用、C++、复杂链接依赖暂不属于已验证范围。
- `input_contract` 是说明，实际输入范围由驱动约束决定。工具不会从自然语言自动推导 `klee_assume`。
- 可选覆盖工具路径：`clang`、`opt`、`llvm_link`、`llvm_cov`、`llvm_profdata`、`klee`、`klee_root`；KLEE 路径也读取 `ODA_KLEE_BIN/ODA_KLEE_ROOT`。

## 4. 运行

Ubuntu/WSL 中设置模型环境变量后执行：

```bash
export ODA_LLM_API_KEY='自己的密钥'
export ODA_LLM_MODEL='服务提供的模型名称'
export ODA_LLM_BASE_URL='OpenAI兼容接口地址'
python3 oda_commit.py run --config /path/to/experiment.json \
  --output evidence/my-commit-01
```

可通过 `--repo`、`--commit`、`--target` 覆盖配置对应字段，换函数时也要更新 `target_file`、源文件和驱动。输出目录必须全新，防止旧证据混入。

Windows PowerShell 可复用现有 Windows 模型配置，编译/KLEE 在 WSL 执行：

```powershell
$env:ODA_LLM_API_KEY = '<自己的密钥>'
$env:ODA_LLM_MODEL = '<模型名称>'
$env:ODA_LLM_BASE_URL = '<接口地址>'
.\run_commit.ps1 -Config .\examples\libgit2_unescape\experiment.json `
  -Output .\evidence\libgit-generic-01
```

本地 Windows 仓库可用 `-Repo D:/path/to/project`，运行器会转换为 WSL 路径。配置文件直接填写本地仓库时，应填写 WSL 路径或相对于配置文件的路径。

分阶段运行也可以，`summarize` 在 Windows 和 Linux 均可运行，其余阶段使用 Linux：

```bash
python3 oda_commit.py prepare --config experiment.json --output evidence/run-01
python3 oda_commit.py summarize --output evidence/run-01
python3 oda_commit.py finish --output evidence/run-01
```

`prepare` 成功后若模型配置缺失，可以配置后继续 `summarize`，再执行 `finish`。若编译/探测未完成则修复后用新输出目录运行，不把残缺数据恢复成成功。没有昂贵相关候选时不会请求模型，也不要求 API key。模型请求失败或摘要不合格则记录原因，继续保留真实依赖。

## 5. 不依赖 libgit2 的演示仓库

```bash
python3 examples/simple_commit/create_demo.py \
  --directory evidence/demo-project
python3 oda_commit.py run --config evidence/demo-project.json \
  --output evidence/demo-experiment
```

创建器生成一个独立的两次提交 Git 仓库和配置。目标先保存 `classify` 返回值、再用它判断分支；`classify` 调用有分支循环的 `count_bits`；另有修改输出参数的 `save_flag` 和返回值不影响分支的纯函数 `ignored`。

期望的是：清单能解释不同依赖的相关性；模型有真实回执；候选通过检查才采用，两组完成真实回放。具体速度和覆盖收益取决于模型响应、预算和运行环境，不设置必须提升的预期。

## 6. 自动依赖清单和候选规则

1. Clang AST 扫描用户列出的翻译单元，建立目标可达的直接调用图；区分仓库内部定义、标准库/外部声明和内建操作。
2. 记录函数调用位置；识别直接条件调用，以及返回值经局部变量赋值后影响 `if/while/for/switch/?:` 的调用。将这些调用的依赖子树保守列为控制相关。
3. 记录指针解引用、数组、字段、全局/静态状态写入；对非 const 指针参数调用保守标记可能写入，并向调用者传播。局部数组写入也可能入选，这是保守近似，尚非完整别名/程序切片分析。
4. 清单保留全部已扫描函数，候选只取目标可达且控制/写入相关的内部函数。目标、修改过的函数，以及依赖子树包含受测修改的函数受保护。若 commit 修改头文件或所列源文件的全局变量声明/初始化，初版保守地保护所有函数，避免摘要绕过这些修改。非叶优先排序，叶函数也可以因实测成本进入候选。
5. 完整真实驱动先运行短探测；对各候选构建“到达该依赖入口就 `klee_silent_exit(0)`”的截断探测。输入和初始化保持一致。它衡量停止该调用及后续执行造成的整体差异，**不是该依赖独占耗时或严格因果贡献**，可能把昂贵后续代码归给较早的依赖。
6. 默认真实探测到时间限额、耗时至少为限额的 90%，或完成加部分完成路径至少 64 时视为有整体压力；同时截断探测需至少减少 `max(0.1秒,真实探测的10%)`，或路径数减少至少 64，才请求摘要。最多请求 `max_candidates` 个，预算不足则停止筛选。阈值尚未系统校准。

截断探测只用于筛选，**从不进入普通组、摘要组或原生覆盖回放**。

## 7. 摘要生成、核验和回退

每个选中的依赖请求一次真实模型，保存函数、真实支持源码、调用关系、驱动、输入约定、版本及成本理由。返回结构包含函数名、适用范围、函数体、保留行为、未建模效果和未知项。只替换原函数体，保持签名和其他代码。

工具核对原始回复/候选/回执哈希、适用范围、未知项和 API 限制；编译并用 AST 检查没有逃逸函数体、添加函数或修改声明。允许的普通调用仅 `strlen/memcpy/memmove/memset`，另外允许编译器内建；其他情况先回退。

用真实探测产生的具体 KTest 在真实原生程序和候选原生程序上比较 `oda_observe` 输出及退出状态。真实输出还会重复执行检查基本可重复性。默认最多取 32 个验证输入，至少 1 个；这只是有界样本检查，不是等价证明。用户必须观察所有必要输出/状态，工具不会自动发现遗漏字段。

再运行候选 KLEE 探测，并对候选自己生成的输入追加真实/摘要对照。错误、超时、行为不一致、上下文未知或成本未降低至少 10%时，不采用摘要。多个摘要逐个累计验证。单次整体驱动计时不构成统计稳定的性能结论。

最终策略组的所有输入均交给真实实现回放；若采用摘要，还会对最终输入做摘要/真实观察审计。发现新不一致时结果标记 `incomplete/summary_mismatch`，不能作为有效成功结果。摘要的覆盖率不作为研究指标。

## 8. 覆盖率、成本和产物

真实回放程序由**原始源码**构建，链接真实依赖，通过 LLVM 插桩产生 profile。`llvm-profdata` 合并后，`llvm-cov` 导出目标函数，取可执行行与 commit 新版本新增/修改行的交集。另报告目标函数分支两侧覆盖；没有新增“修改区域分支覆盖”指标。

每组使用相同总预算。普通组计入正式 KLEE 和真实回放；策略组额外计入 AST/diff、真实/截断探测及其编译、模型请求、验证、策略构建及最终观察审计。使用自动 harness 时，其上下文收集、模型请求、失败尝试及编译/探测/回放验证成本全额计入两组。预留回放时间；耗尽预算则如实报告未完成，不借用另一组的输入填补。后续实验阶段的共同 Git 准备、初始真实程序构建，以及事后覆盖导出/报告不计入测试预算，单独记录。

```text
dependency-inventory.json  定义、调用位置、控制数据流、写入和保护依据
selection.json             成本探测与请求模型的决定
llm/*/                     上下文、提示、模型原始回复、回执、结构化候选
adoption.json              采用/拒绝及原因
klee/                      全部探测、正式两组的 KTest 和结果
replay/                    真实回放、观察对照、LLVM profile 和覆盖导出
commands.jsonl             实际命令、退出码、时间与日志位置
state.json                 精确提交、驱动哈希、配置和阶段
summary.json / report.md   两组真实覆盖率、总成本和局限
failure.json               阶段异常；不冒充完成
```

失败报告中可能没有覆盖率；只有两组有效且未超预算，顶层才是 `passed`。`passed` 表示这次流程完成，并不表示覆盖提升、没有缺陷或摘要全域正确。

本次实际运行摘要和真实模型回执见 [初版验证记录](../fixtures/generic-v1-20261020/README.md)。当前回归检查：

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

其中原生/KLEE 集成检查需要上述 Linux 环境。测试中的受控错误候选明确标记为 fixture，与研究运行的真实 LLM 回执分开。

## 9. 后续任务

- 自动读取复杂项目编译数据库/构建配置，支持生成头文件和更广的链接依赖。
- 跨函数控制/数据流、别名、回调、宏影响和更精确的状态前提。
- 比截断探测更准确的依赖成本归因及阈值校准；净收益预测包含模型/验证成本。
- 扩大自动驱动的复杂对象/fixture 支持、必要状态观察和额外验证输入。
- 自动带反例反馈重试摘要、通用缓存及适用条件失效检查。
- 在线按需摘要；更多真实 commit、多次重复、消融和同预算覆盖评估。
