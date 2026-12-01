# 当前工具完整流程：从 Commit、Harness 到摘要、KTest 和覆盖率

核对日期：2026-11-30。本文依据当前工作区代码和已保存的实验文件编写，不是理想设计图。后续按用户要求已删除生成前的基线见证门槛，并同步更新本文和提示词快照；未请求真实模型、重跑 libgit2 实验或删除历史实验文件。

**一句话：工具先准备真实程序和 Harness，分析依赖及调用条件，让 LLM 离线生成受限输入范围的 C 摘要，编译链接后启动 KLEE；KLEE 退出后，再检查它生成的具体输入，并用原代码回放统计覆盖。**

这句话有三个容易误解的地方：

1. A 只保留实验对照作用。生成摘要不再要求 A 的 KTest，也不再请求见证输入或进行生成前的原程序见证回放；A 超时或没有测试输入不会因此挡住摘要生成。
2. 当前已采用的摘要会用 `klee_assume` 限定输入范围，**没有原函数处理剩余输入的回退**。没有成功替换的函数则仍保留原实现。
3. 当前不具备“把任意目标谓词完整、可靠地反推成输入输出关系”的通用自动能力。代码分析提供线索，LLM 提出关系，实际路径检查提供有限证据；三者不能混为一谈。

## 阅读导航

- [1. 谁在做什么](#1-谁在做什么)
- [2. 两条实际运行路线](#2-两条实际运行路线)
- [3. 从头到尾的输入输出清单](#3-从头到尾的输入输出清单)
- [4. Harness 如何生成与检查](#4-harness-如何生成与检查)
- [5. 依赖、谓词、入口状态怎么获得](#5-依赖谓词入口状态怎么获得)
- [6. LLM 如何生成摘要](#6-llm-如何生成摘要)
- [7. 编译、执行、后置检查和修复](#7-编译执行后置检查和修复)
- [8. 全部提示词及模型参数](#8-全部提示词及模型参数)
- [9. 报告应该怎样读](#9-报告应该怎样读)
- [10. 最近实验中我实际做过哪些操作](#10-最近实验中我实际做过哪些操作)
- [11. 自动化仍然缺什么](#11-自动化仍然缺什么)
- [12. 文件索引与本次整理操作](#12-文件索引与本次整理操作)

## 1. 谁在做什么

| 角色 | 实际职责 | 不代表什么 |
|---|---|---|
| 我，也就是对话中的助手 | 查代码和日志、准备实验配置、按授权修改工具或 Harness、执行命令、核对结果、解释原因 | 我手工推导过的公式、改过的 Harness，不自动成为工具已实现的能力 |
| 项目配置的 LLM 服务 | 按请求生成 Harness JSON、C 摘要及修复后的摘要 | 模型输出不是执行结果，也不是正确性证明 |
| Python 工具 | 收集上下文、拼提示词、调 API、解析 JSON、生成文件、管理预算和轮次 | 文件名包含 relation，不代表它已经自动证明了输入输出关系 |
| Clang / LLVM | 解析 AST、预处理类型和宏、编译 C、链接 bitcode | 编译和链接成功不证明行为正确，也不保证运行时没有外部调用问题 |
| KLEE | 对当前 bitcode 和 Harness 的符号输入进行探索，产生具体 `.ktest` 输入及执行统计 | KTest 不是完整分支轨迹；运行退出不一定是全部原始输入探索完成 |
| 后置路径检查器 | 比较实际 KTest 对应调用中的返回值、可采集的输出和状态 | 只检查这些调用，不证明其他输入或全部全局状态等价 |
| 原代码原生回放及覆盖工具 | 将测试输入交给原实现，统计真实执行到的行和分支 | 单独回放成功不等于摘要已经通过所有检查 |

**例如：**我读日志后发现 `git_cache_store_raw` 的 guard 排除了全部七个场景，这属于人工诊断。工具记录了 guard 和执行标记，并不意味着它已经自动分析并修复了这种“多个摘要组合后无路可走”的问题。

## 2. 两条实际运行路线

### 2.1 通用自动入口

入口是 [run_offline.py](../../run_offline.py)，主要控制代码在 [run_auto.py](../../examples/online_summary/run_auto.py)、[run_dynamic.py](../../examples/online_summary/run_dynamic.py) 和 [direct_link.py](../../examples/online_summary/direct_link.py)。

```text
确认 Commit、目标、编译配置、预算、轮数
  ↓
隔离源码，读取 diff / 编译数据库 / 原始测试
  ↓
生成并验证 Harness，或核对后复用已验证的 Harness
  ↓
分析依赖、目标谓词、调用关系，编译原程序
  ↓
运行原始基线 A，保留 KTest 和原代码覆盖信息
  ↓
独立入口探测进程：采集部分真实调用状态，然后退出
  ↓
逐候选生成摘要
  ├─ 有目标谓词：依据源码、调用条件和可获得的入口观察直接生成
  └─ 无目标谓词：依据源码直接尝试简化
  ↓
LLM 生成 C / 解析关系 / 生成 guard / 编译与链接
  ↓
启动新的策略 KLEE 进程 B
  ↓ 进程结束
检查生成的 KTest 对应实际调用；原代码回放
  ↓
有配置的修复轮且有预算？
  ├─ 是：把错误/反例/覆盖反馈交给 LLM，重编译，启动新进程
  └─ 否：汇总候选状态、执行成本、回放覆盖和限制
```

这是一条有分支和失败出口的流水线，不是每次所有步骤都会成功执行。

通用脚本仍按顺序先跑 A，再准备并运行 B；这是执行顺序，不是要求 A 完成所有路径或先提供 KTest。两组从 Harness 开头独立执行。已删除的是每个候选的生成前见证请求和回放，不是基线对照本身。

### 2.2 冻结实验和“只重跑 B”

[frozen_ab.py](../../examples/online_summary/frozen_ab.py) 将准备阶段和正式计时分开：先生成摘要、冻结文件及哈希，再用固定配置运行 A/B，随后检查和回放。

最近 `aa5994b0` 的重跑走的是已经核对过的专用 [run_b.py](../../evidence/complex-diff-aa5994b0-dispatch-20261129/run_b.py)：

```text
核对确认文件、计划、工具指纹和冻结文件哈希
  → 直接运行已有 policy.bc，B 的预算为 400 秒
  → 收集执行统计和目标函数执行证据
  → 后置检查
  → 原代码回放与报告
```

**这次没有重新生成 Harness，没有重新请求 LLM，没有重新生成 106 个摘要，也没有同时重跑 A/C。**“运行了 B”不能理解成“从头自动做了一遍所有步骤”。

另外，C 不是统一固定的含义。早期 C 曾指“带分支反馈的策略”；后来的 C 指“随机一个输入的原生回放”。必须看该实验计划，不能把两个 C 放在一起比较。

## 3. 从头到尾的输入输出清单

下面是通用路线中所有主要阶段。某些中间文件名会被专用实验脚本调整，实际路径以报告为准。

| 步骤 | 输入 | 具体操作 | 输出 / 失败出口 | LLM 是否参与 |
|---|---|---|---|---|
| 0. 确定实验 | 用户要求、仓库、目标、已有结果 | 确认离线模式、Commit、Harness、预算、轮数、比较指标 | 实验计划、配置和版本记录；比较条件改变时重新说明确认 | 我参与配置；项目模型通常不参与 |
| 1. 环境和模式检查 | CLI 参数、Python/Clang/KLEE、配置 | 拒绝在线热加载和 ABI 注入选项；读取工具指纹；检查输出位置 | `.execution-mode.json` 等；错误则停止 | 否 |
| 2. 准备源码和构建信息 | Commit、`compile_commands.json` | 核对 checkout HEAD；创建实验源码副本；提取 diff、编译单元和依赖构建闭包 | 源码副本、manifest、编译参数 | 否 |
| 3. 选择目标 | diff、AST、显式目标参数 | 使用指定目标；未指定时仅在能唯一确定修改函数等条件下自动选择，否则要求明确 | 目标文件、函数、修改行 | 通用入口不是让 LLM 随意选目标 |
| 4. 收集 Harness 上下文 | 源码、类型、调用者、测试、fixtures、构建信息 | 选择相关测试及目标调用附近片段，受上下文长度限制 | context、候选可调用函数、测试和 fixture 信息 | 否 |
| 5. 生成 Harness | 上述上下文、输入字节预算、反馈 | 请求结构化 JSON，将各段 C 组装为 Harness | `prompt.txt`、`response.txt`、`candidate.json`、`receipt.json`、Harness C | 是；提示词 H |
| 6. 检查 Harness | 候选 Harness、原代码 | 静态规则/证据检查、编译、短时 KLEE、原生回放、覆盖/观察检查；可修复重试 | 已验证 Harness、输入契约、失败反馈、`generated-experiment.json` | 检查否；重生成是 |
| 7. 分析依赖 | 目标和 AST 调用图 | 扫描可解析的仓库内部直接及传递依赖；保护修改代码；记录未解析项 | `dependency-inventory.json`、`selection-audit.json`、`site-inventory.json` | 否 |
| 8. 提取谓词与绑定线索 | 目标修改区域、调用点、函数参数、条件 AST | 提取条件方向、前置条件、调用链、实参/形参关系；尝试输出关系求解 | 每个候选的 `target_goals`、`target_relation_analysis`、调用上下文等 | 否；不是完整输入逆推 |
| 9. 编译原程序 | Harness、原实现、原构建参数 | 编译 baseline bitcode 和用于回放的原生程序 | `.bc`、原生程序、编译日志 | 否 |
| 10. 原始基线 A | baseline bitcode、预算和 KLEE 参数 | 运行原始依赖，保存测试和成本供对照；不为摘要生成设置 KTest 门槛 | 基线测试输入（可能为空）、日志、成本 | 否 |
| 11. 独立入口探测 | 原实现、候选、相同 Harness | 临时插桩并启动独立 KLEE；采集入口参数、对象、约束；进程退出 | `entry-contracts/`、`entry-contract-inventory.json`；也可能没有入口或部分采集 | 否 |
| 12. 原生成前见证阶段（已删除） | 不再接收 A 的 KTest | 不再提议具体见证、不再原程序见证回放 | 报告明确 `pre_generation_witness=disabled`、`baseline_ktest_required=false` | 否 |
| 13. 生成 C 摘要 | 源码、谓词、调用上下文、可获得的入口观察、实际类型宏、旧反馈 | 模型提出受限输入类、返回/写入关系和 C 函数体；无谓词走源码简化分支 | `prompt.txt`、`response.txt`、关系和候选 C | 是；提示词 S |
| 14. 解析并构造可执行摘要 | 模型 JSON | 检查字段、必要输出和方向 ID；将 guard 并集变成 `klee_assume`；构造 case 调度 | `body.c`、关系信息、`c-stub-report.json`；格式/关系失败记录 | 否 |
| 15. 编译链接摘要 | 原声明、候选函数体、原编译单元 | 在副本中替换函数体，使用原类型/宏/参数编译，隔离失败项，链接可用摘要 | policy bitcode、编译/调用检查日志、实际链接清单 | 否 |
| 16. 正式策略 B | 冻结 policy bitcode、相同 Harness、预算 | 启动新 KLEE 进程；执行受限摘要及未替换原函数 | KTest、错误、query、统计、摘要执行标记 | 否；进程里不生成摘要 |
| 17. KTest 后置路径检查 | B 的具体 KTest、原实现和摘要实现 | 进程退出后编译检查版本，在两边回放，比较可观察调用状态 | accepted/rejected/unverified、反例、缺失采集说明 | 否 |
| 18. 轮间修复 | 错误、旧函数体、反例、可选覆盖反馈、剩余预算 | 挑选需修复项，重新请求 C，编译，下一轮启动新 KLEE | 新一轮摘要、日志；预算耗尽/无修改等停止 | 是；提示词 R |
| 19. 原代码覆盖回放 | A/B KTest、原生原实现、目标区域 | 对真实原代码回放，收集行/分支集合；区分观察值和检查通过值 | coverage、首次可观测覆盖时间等 | 否 |
| 20. 汇总解释 | 以上全部证据 | 统计扫描/生成/链接/执行/通过数量，核对新增和丢失覆盖，解释限制 | `report.json`、对比报告、失败清单 | 程序汇总；我结合证据写解释 |

## 4. Harness 如何生成与检查

### 4.1 给 LLM 的不只是函数源码

主要代码：[harness_auto.py](../../harness_auto.py) 的 `prepare`、`context`、`generate`、`validate`。

上下文包括目标源码及修改信息、相关类型/头文件、调用者、仓库原始测试、目标调用附近的测试片段、初始化参考、可用 fixture 路径及部分元数据、可链接函数、构建特性、输入字节数和观察要求。

**不是把整个仓库无限量送进去。**当前默认上下文上限为 140000 字符、相关测试文件最多 4 个；选择和截断会影响模型真正看到的内容。原始测试是生成依据，不会直接变成全部测试场景。

默认符号输入预算是 16 字节，具体实验可不同。字符、长度、标志位、场景选择怎样映射，取决于生成的 `input_code` 和 `input_contract`。相同 16 字节也能被映射成完全不同的可达范围，所以必须冻结 Harness 才能比较 A/B。

### 4.2 模型返回什么

| JSON 字段 | 通俗解释 |
|---|---|
| `includes` | 需要哪些头文件 |
| `setup_code` | 分配/初始化真实对象，准备确定性的环境 |
| `helper_code` | 必要的、符合真实签名的 Harness 回调 |
| `seed_code` | 原测试确有状态依赖时，先执行一次具体的种子调用 |
| `input_code` | 把工具管理的 `oda_input` 映射成目标参数 |
| `call_code` | 一次无条件的被测调用，保存返回值 |
| `observation_code` | 记录返回值、输出和被修改状态 |
| `cleanup_code` | 合法的清理 |
| `input_contract` | 输入范围、映射、初始化、别名和观察规则 |
| `source_evidence` | 用源码原文支撑上述决定 |
| `unknowns` | 缺失但必要的信息 |

组装顺序大致是：

```c
/* 这是流程示意，不是当前实验 Harness 的逐字源码。 */
int main(void) {
    /* setup_code：真实初始化 */
    /* seed_code：可选的具体种子调用 */
    unsigned char oda_input[N];
    klee_make_symbolic(oda_input, N, "oda_input");
    /* input_code：按输入契约映射 */
    /* 有种子调用时，在测量调用前重置相应原生覆盖 */
    /* call_code：真实目标调用 */
    /* observation_code */
    /* cleanup_code */
    return 0;
}
```

模型不能自行把 `main`、任意假设和替代被测函数塞进去。检查器会核对部分结构规则、源码证据、目标调用、输入使用和编译/回放结果；**这些检查仍不等价于证明 Harness 已覆盖所有有价值的输入。**

默认最多尝试 4 次，短探测默认 5 秒。`--harness-required-line`、`--harness-require-zero-return` 是显式配置，不是每次都强制有“100% 覆盖”门槛。复用 `--validated-harness` 时，核对来源、哈希和配置后跳过新模型生成。

### 4.3 为什么相同源码可能生成不同 Harness

输入映射不是函数签名唯一决定的。例如同一解析接口，可以传任意字节，也可以构造有效头部后改变内部字段；同一 diff 接口，可以只建空 diff，也可以加载七组真实对象。它们能到达的深度不同。

因此 LLM 的生成稳定性、上下文中的测试质量、输入映射，以及前置初始化成本，都会影响覆盖。不能只冻结 Commit 而每组重新生成 Harness。

## 5. 依赖、谓词、入口状态怎么获得

### 5.1 扫描范围

[dynamic.py](../../examples/online_summary/dynamic.py) 等模块依据 Clang AST 建图。当前默认纳入目标可解析的仓库内部直接及传递依赖，不只取耗时第一名，也不默认只保留一层。显式 `--max-requests` / `--focus-candidate` 会改变范围，必须记录。

这不意味着任意函数指针、外部库、动态回调都能完整解析。静态“在依赖图里”和运行中“确实调用过”是两个事实。受保护的修改代码不作为替换对象。

### 5.2 谓词依赖的实际含义

主要来源：[target_goals.py](../../examples/online_summary/target_goals.py)、[predicate_relations.py](../../examples/online_summary/predicate_relations.py)。

```c
int rc = dependency(x, &out);
if (rc < 0) return -1;
if (out > 10) do_something();
```

工具可以收集：`rc < 0` 的真假方向、到达第二个条件的前置要求、`dependency` 调用实参和返回/输出变量的联系。一个依赖可能关联多个谓词，一个谓词也可能涉及多个依赖。

这里有两层不同的问题：

| 问题 | 当前如何处理 |
|---|---|
| 要进入 `rc < 0`，输出应满足什么？ | AST 和关系分析能提供输出侧必要条件 |
| 哪些真实 `x` 和内存状态能让原函数返回负值？ | 仍主要交给 LLM 结合源码提出 guard 与行为；一个见证只能确认一次调用 |

求解了 `rc < 0`，不等于求解了原函数的完整反函数。`target_relation_analysis` 或 Z3 可用，也不保证所有循环、指针和状态关系已反推完成。

另一个范围差异：当前自动 `target_goals` 提取以目标修改行等信息为锚点；它**不等于修改函数全部未覆盖分支的完整清单**。所以“统计整个修改函数的行覆盖”和“生成上下文中的谓词集合”可能不完全同范围。

### 5.3 独立入口探测给了什么

[entry_contract.py](../../examples/online_summary/entry_contract.py) 编译临时插桩版本，启动独立原程序探测，记录部分入口参数、指针对象和路径条件，退出后供离线生成使用。

当前不再固定只有 32 条记录，报告里 `max_records=None`；但仍受探测时间、内存、对象可采集性及提示词截断约束。入口提示上下文和约束文本也有长度边界。“不固定记录条数”不等于无限完整采集。

单候选时通常在选中入口停止该探测路径；多候选时继续原函数以采集更多入口。探测没有执行到某函数，就不能为它提供真实入口状态。

这些观察不自动成为其他调用的通用前置条件，也不意味着捕获了全部全局变量。命令中的 `--oda-online-generic-abi` 是历史命名的采集支持开关；当前使用它不表示在正式 KLEE 内调用 LLM 或热加载摘要。

## 6. LLM 如何生成摘要

### 6.1 已删除：生成前的基线见证

旧流程先从 A 的 KTest 提议一个具体输入和预期输出，再回放原代码确认候选调用。没有 KTest、没有实际调用、采集失败或超时，都可能导致 `witness_unverified`，阻止生成摘要。

按用户要求，当前 direct-C 生成已完全移除这一步：不读 A 的 KTest，不发送见证提案请求，不调用见证回放，不要求先确认某次输入输出。旧候选遗留的 `confirmed_witness` 也会清除，避免把历史观察当作新生成的验证证据。

有目标谓词的路线记为 `predicate_guided_c`，无目标谓词仍为 `source_simplification`。两条路线均先产生暂用 C，完成格式/接口/编译后用于 B；B 退出后才用实际 KTest 检查行为。独立入口探测仍保留，它提供可选的观察上下文，不是基线 KTest 见证门槛。

历史 `witness.py`、历史实验和独立见证检查测试仍保留，不能据此判断新实验仍在执行该步骤。

### 6.2 摘要模型实际收到哪些上下文

| 上下文 | 用途 | 限制 |
|---|---|---|
| 候选原函数 | 理解要替换什么计算和副作用 | 代码本身不直接给出简化公式 |
| 直接被调函数、支持源码、传递语义上下文 | 解释内部调用 | 有上下文预算，不保证整个仓库都包含 |
| 目标函数与修改区域 | 说明研究目标 | 摘要不能改目标代码 |
| 调用链、实参/形参、源条件 | 将调用者需求映射到候选入口 | 有未知或间接关系无法确定的情况 |
| 多方向义务和前置路径 | 提醒模型同时考虑不同结果方向 | 标注方向 ID 不证明该方向可达 |
| Harness | 说明实际输入映射及初始化 | Harness 本身决定可探索输入范围 |
| 可获得的原始入口观察 | 提供独立探测获得的状态 | 不要求 A 有 KTest；不代表其他状态已验证 |
| 编译器当前类型、宏和预处理上下文 | 避免凭印象猜类型/宏 | 摘要提示中的该上下文有长度限制，默认截取到 120000 字符量级 |
| 必须保留的返回/写入通道 | 避免只改返回值而漏掉输出状态 | 静态识别和动态采集均有能力边界 |
| 历史函数体、错误、反例、成本/覆盖反馈 | 针对性修复 | 只包含已取得的证据，不能自动补全缺失状态 |

### 6.3 当前输出是“关系说明 + 真正的 C”

当前不是强制经过旧的关系 IR 类型白名单。模型保持原声明，在原编译单元里给出 C 函数体；JSON 中仍要有 `relation.cases` 表达输入输出联系。

每个 case 包含：`when` 输入/入口状态条件、`return`、`writes`、`source_evidence`。有多方向义务时，还要求每个 case 自己的 `body`、`direction_ids`；未能建模的方向写入 `unmodeled_directions`。部分方向成功仍可能采用，**没有自动保证全部方向已建模**。

下面仅是解释格式的教学例子，不是实验生成结果：

```c
/* 假设原函数本来就在 x >= 0 时返回 1，x < 0 时返回 -1。 */
int example(int x) {
    klee_assume((x >= 0) || (x < 0));
    if (x >= 0) return 1;
    else return -1;
}
```

如果模型只给 `x >= 0` 这一类，工具会生成 `klee_assume(x >= 0)`，负数就被排除了。即使正数类摘要完全正确，也可能损失原来需要负数的目标路径。

对真实函数，guard 必须来自输入和可读入口状态，输出必须由这些输入决定。不能把“希望输出为负”直接当输入假设；也不能随意使输出符号化后只限制它满足目标分支。

### 6.4 工具如何把 JSON 变成摘要

[parse_generated_body](../../examples/online_summary/direct_link.py) 会：

1. 去掉允许的代码围栏，解析 JSON；处理与原签名一致的声明包装。
2. 检查 case 字段、必要输出通道、源码写入项、case ID、方向 ID 和 case 返回等结构要求。
3. 将所有 `when` 用 `||` 合并，插入 `klee_assume(条件并集)`，保留 C 短路顺序。
4. 多 case 时生成按顺序“第一个满足条件的 case”执行的调度。
5. 插入 `ODA_MODELED_DOMAIN`、`ODA_MODELED_CASE`。历史兼容解析仍能处理见证标记，但当前生成先清除旧见证，不产生新的 `ODA_WITNESS_FAST` 证明。
6. 保存关系、输入域声明及 C 函数体，交给原编译单元编译。

**注意：**`writes` 中写“unchanged”或 `source_evidence` 写得像证明，并不代表工具已证明 C 真正遵守它。结构检查、编译、后置行为检查负责不同层次。输入输出绑定是生成契约和部分实际检查，不是任意情况下都已被形式化证明。

### 6.5 环境安全提示词做了什么

当前提示词明确要求新计算尽量内联为普通 C，不凭空新增 helper、猜宏、猜结构体布局，不重复之前 `kh_size` 缺定义这类做法；必要的原有分配、错误处理和回调行为仍应保留。

这是给模型的要求，后面仍要看编译和调用检查。提示词说“不要引入新外部调用”，不能直接记作“已经不存在外部调用问题”。

### 6.6 一个真实请求到摘要的完整入口

最近实验候选 94 是 `src/libgit2/cache.c::git_cache_store_raw`。它走的是**无目标谓词的源码简化**路线，文件可以按顺序直接打开：

1. [真正发送的完整用户提示词](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/offline/direct-round-1/94/prompt.txt)：包含原函数、支持源码、Harness、编译器上下文等。
2. [模型原始响应](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/offline/direct-round-1/94/response.txt)。
3. [解析出的输入输出关系](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/offline/direct-round-1/94/relation.json)。
4. [最终摘要 C](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/offline/direct-round-1/94/body.c)。
5. [生成阶段报告](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/offline/direct-round-1/94/c-stub-report.json)。

生成并复用的函数体如下，仅为方便阅读换行：

```c
{
    klee_assume(
        (!git_cache__enabled && cache->used_memory == 0) ||
        (git_cache__enabled &&
         entry->cached.type == GIT_OBJECT_BLOB &&
         entry->cached.size >= git_cache__max_object_size[GIT_OBJECT_BLOB])
    );
    klee_print_expr("ODA_MODELED_DOMAIN src/libgit2/cache.c::git_cache_store_raw", 1);
    entry->cached.flags = GIT_CACHE_STORE_RAW;
    git_cached_obj_incref((git_cached_obj *)entry);
    return entry;
}
```

通俗地说，它只保留“缓存关闭且没有已用内存”或者“缓存开启但这个 blob 太大”的输入类，执行标记设置、引用计数更新并返回对象；其他状态都被 `assume` 排除。对最新运行中实际需要的 commit 对象状态，这个范围不够用。

这也展示了各文件的区别：`response.txt` 是模型说了什么；`body.c` 是工具最终交给编译器什么；`c-stub-report.json` 的 `provisional` 只表示暂时生成；正式运行日志才能回答是否真的走过 guard。

## 7. 编译、执行、后置检查和修复

### 7.1 编译链接

[build_policy](../../examples/online_summary/direct_link.py) 在实验源码副本中替换函数体，复用原声明、头文件、宏、每个编译单元的参数；Clang 生成 bitcode，LLVM 链接成策略模块。

支持隔离编译失败项，避免一个候选失败阻塞其他可用候选。链接后的清单才是“实际替换数量”。未生成/未编译成功的项通常仍由原实现执行，必须看最终构建清单确认。

直接 C 路线不使用旧 IR 返回类型白名单提前拒绝结构体/指针/可变参数；不过 C 编译、ABI、可用符号和后置状态采集仍有真实技术限制。“不提前按类型排除”和“所有类型已经完整支持验证”不是一回事。

当前还有一个与旧版不同的地方：direct-C 路线记录 `changed_body`，但不是简单以“正文不变”硬性拒绝；编译后检测到已识别的耗时调用仍然存在，也主要记录为需要运行测量，当前 `retention_allowed=True`。因此不能把旧版“原样代码或保留耗时调用必定拒绝”的表格当成现在的全部采用规则。当前没有一个证明符号执行成本必定下降的前置关卡。

### 7.2 正式 KLEE 与预算

正式 B 启动时摘要已经在 bitcode 中。运行途中没有 LLM 请求，没有暂停后向同一进程注入参数，没有同进程更换摘要。

预算要区分：

| 预算 | 当前含义 |
|---|---|
| 通用 `--budget` | 不是默认每阶段都享有这个完整时间；Harness、生成、检查和轮次分配会影响剩余预算 |
| `--offline-rounds` | 当前入口允许 1～3 轮，默认 3；不表示每轮自动都有完整 400 秒 |
| 单候选生成预算 | 由总剩余量和待处理候选分摊；当前控制代码还包含最高 3600 秒等上限 |
| 模型请求超时 | 还受候选剩余预算和请求包装器限制；配置 1800 秒不保证每次实际等待 1800 秒 |
| 生成前见证验证 | 已删除，不再分配这一阶段的模型/回放预算 |
| 常规 KTest 后置检查 | 总检查预算之外，单次正常差分回放仍有 KLEE 5 秒、solver 2 秒限制；本次没有改变后置预算 |
| 冻结 A/B 的正式计时 | 由实验计划单独规定，例如各 400 秒，准备/后置成本另列 |

通用入口会先扣掉 Harness 生成时间，把剩余预算交给实验；基线 A 是独立原代码运行，策略侧再核算生成、构建、运行和检查成本。`total_budget_seconds` 不能直接理解为整个 A+B 工作流从启动到结束的严格墙钟上限。当前离线直接入口还会检查 Z3 依赖，不应再把“没有安装求解模块”当成正常完成的关系分析。

因此不能把“模型配置超时提高”说成“所有候选必定生成”。不能把未耗尽 400 秒就结束说成必定加速：可能是全部状态完成，也可能是错误、假设剪枝或其他停止条件。

### 7.3 当前检查与已删除的旧检查

| 检查 | 时间点 | 输入哪里来 | 实际回答什么 |
|---|---|---|---|
| 原程序见证确认（已删除） | 新版不执行 | 不再从 A 的 KTest 生成见证输入 | 历史结果中的此阶段保留原义，不是新版采用条件 |
| KTest 路径差分检查 | B 主进程退出之后 | B 已生成的 KTest，必要时合并已保存回归输入 | 同一具体输入下，原版/摘要版实际可观察调用行为是否一致？ |
| 原生原代码覆盖回放 | 获得测试输入后 | A/B 的 Harness 输入；摘要新增内部符号对象按规则去除 | 原代码到底走到哪些目标行/分支？ |

后置检查在 [ktest_validation.py](../../examples/online_summary/ktest_validation.py)。通常为原版和摘要版分别准备插桩模块、在新进程回放，处理指针身份/偏移等可比较表示，比较可采集的调用结果。它不是把模型输出作为正确答案。

对组合摘要，检查重点是实际可观察调用边界，不要求所有内部实现调用序列完全相同；否则任何计算简化都可能被误判。但对象采集、全局/TLS、复杂接口以及插桩编译仍有边界。

- `accepted` / `path_checked`：所检查的输入与可观察范围通过。
- `rejected`：得到可指认的行为差异或相关错误。
- `unverified`：证据不够，如编译/回放失败、超时、缺失或不完整采集。不能翻译成“已证明不等价”，也不能翻译成“通过”。

没有进入任何替换函数的输入可能被标记为 `original_only`。它不能证明摘要起到了作用。

### 7.4 离线修复到底反馈什么

依据 [collect_feedback / candidate_feedback / implicated](../../examples/online_summary/direct_link.py) 等代码，可能包含：

- 旧摘要、原始响应或失败提案、明确的格式/编译错误；
- 具体 KTest、原始入口和出口、摘要出口、差异与相关文件；
- 查询、路径约束、超时/错误位置、调用及成本线索；
- 未建模方向，以及启用时的原代码未覆盖分支反馈；
- 未知状态/采集不足的说明。

模型基于反馈再生成 C，随后重复解析和编译。主进程已经退出，修复成功后另起新进程。

**修复不保证成功：**没采到反例不能凭空修出正确关系；找到一个正确 case 不保证其他 case 或连续多次调用正确；总预算不足、响应无效、没有实质改变等都可能停止。

当前 direct-C 路线的 JSON 解析失败主要进入候选失败/后续轮反馈。旧 `structured_relations.parse_candidate_response` 中的多次 JSON 专项修补逻辑，不能因为它存在于仓库就认为当前路径每次都会调用。

原先仅供见证选择的准备阶段 `baseline-branch-feedback` 回放也已删除。A 的最终覆盖对照保留，配置启用时 B 的轮间原代码覆盖反馈保留；专用冻结脚本自身的诊断步骤应另看其计划。

## 8. 全部提示词及模型参数

### 8.1 提示词不是一段固定文本

每次请求由“固定要求 + 当前候选上下文 + 条件追加段 + 当前反馈”拼成。最可靠的逐次证据是那次目录里的 `prompt.txt`；旧实验的 `witness-prompt.txt` 属于已删除阶段，不会在新版生成流程中新建。

本次把**当前完整提示词构造函数**直接从源码提取成附录，保留原文和分支；没有手工改写成看似逐字的模板。它们是源码快照，不是本次新发出的 API 请求。来源行号及 SHA-256 在 [prompt-sources.json](prompt-sources.json)。

| 提示词 | 何时调用 | system 原文 / 核心要求 | 完整原文来源 |
|---|---|---|---|
| H：Harness | 新建 Harness 或修复 | `You generate evidence-grounded C test harness candidates.`；用户提示从 `Generate a bounded C harness for the real target, not a dependency summary.` 开始 | [完整 Harness 构造函数](prompts/01-harness-generate.py.txt) |
| W：见证提案（已删除） | 新版不调用 | 不再要求模型生成基线 KTest 的输入提案 | 历史实验文件保留；当前函数已无 `witness_prompt` 构造 |
| S：直接 C 摘要 | 有目标谓词和无目标谓词的候选均直接请求 | 默认 JSON system；用户提示从 `Generate a cheaper same-signature C stub for ...` 开始，明确无需基线 KTest / 前置见证，要求 `relation.cases` 与实际 C | [完整生成函数](prompts/02-summary-and-witness-generate.py.txt)，`if direct` 及后续追加段 |
| R：摘要修复 | 有旧 body / feedback 的下一轮 | S 加 `PREVIOUS REPLACEMENT BODY`、`OFFLINE RESTRICTED-DOMAIN REPAIR` 等；要求根据具体差异修正 guard、返回和写入 | [同一完整文件](prompts/02-summary-and-witness-generate.py.txt) |
| 请求包装 | 摘要请求 | `Follow the supplied generation request. Return one valid JSON object only.`；特定 JSON 传输兼容分支使用 `Return one valid JSON object only; no Markdown.` | [请求 worker](prompts/04-summary-request-system.py.txt) |

摘要构造函数附录也保留历史非 direct 分支，方便逐字审计。**当前 `validation_mode='ktest_paths'` 对应 direct 分支**；不要把 `else` 下的关系 IR 生成要求或旧入口规则误读成当前全部启用。

S 的主要追加段包括：无目标谓词说明、多方向格式与义务、必须保留的输出、源谓词和实参绑定、已观察入口状态、传递源码、编译器上下文、内联 C 环境限制、旧 body、修复反馈。生成前见证追加段已删除。实际缺什么上下文，就不会凭空出现相应真实观察。

中文解释版如下，**不是 API 逐字请求**：

> 保持这个函数原签名。根据源码、调用者条件和真实入口观察，给出若干有依据的输入类；对每类生成更便宜的 C，精确保留返回值和调用者可见写入。分别考虑需要的不同结果方向。只探索这些输入类，类外不回退原函数。不能把想要的输出当成输入条件。不要新增环境里不存在的函数/宏。修复时使用具体错误和反例，而不是原样复制旧实现。

### 8.2 当前配置快照与实际请求不是一回事

以下模型参数是 2026-11-30 首次整理文档时加载到的非敏感快照，未调用模型。协议已更新为 `offline-direct-c-field-guard-ktest-v7`；删除前置见证后的工具指纹见更新后的 `verification.json`，旧实验冻结指纹不修改。

| 项目 | 2026-11-30 本次读取值 |
|---|---|
| model | `gpt-6-sol` |
| temperature | `0.2` |
| max_tokens | `393216` |
| timeout_s | `1800` |
| retries | `2` |
| chat_token_parameter | `max_tokens` |
| 删除见证前的历史工具指纹 | `a7d7139dda56a6b3c0f7cdeebf21bbfc26335aea529ae68eba754727b148b940` |
| 指纹纳入文件数 | `42` |

这表示配置值，不证明该模型服务支持这个输出上限，也不证明当前 API 调用成功。历史记录可能用不同模型、参数或环境覆盖。

配置来自 [llm_client.py](../../llm_integration/llm_client.py) 的本地配置加载及 `ODA_LLM_*` 等环境覆盖；摘要请求还受 worker、总 token 账本（仅显式启用时）和剩余时间限制。凭据不写入本文。

**两条请求路径存在差异：**

- Harness 当前直接调 SDK：固定 `temperature=0`、`max_tokens=4500`、JSON 响应，单次超时最多 90 秒且受剩余预算约束，关闭 SDK 自动重试。它不是自动使用上面 393216 的输出配置。
- 摘要通过统一模型包装器；对服务明确反馈的不支持 `max_tokens` 或温度设置，代码可调整参数后再请求。详见 [参数适配源码](prompts/05-summary-api-parameters.py.txt)。请求可能由独立 Python worker 执行，超时后终止。

因此不能简单说“提高配置 token，所有 LLM 阶段都同步提高了”。模型名、实际参数、响应 usage 与耗时应以该次请求记录为准。

## 9. 报告应该怎样读

### 9.1 摘要从候选到有效作用有多个层次

```text
扫描到 → 入队/尝试 → 模型返回 → JSON 可解析 → C 编译成功
      → 最终链接 → 本轮实际进入 → guard 后实际执行
      → 产生可检查输入 → 原代码路径检查通过 → 带来覆盖/成本收益
```

这些数字必须分别报告。特别是“链接 106 个”不等于“106 个都运行”；“进入函数”不等于越过 `klee_assume`；“执行摘要”不等于提高覆盖。

### 9.2 覆盖率的分母

用户现在关注的是**修改函数内部的行覆盖率**：

```text
修改函数内行覆盖率 = 原代码回放执行过的该函数可执行行数 / 该函数可执行行总数
分支方向覆盖率   = 原代码回放命中的统计分支方向数 / 同一统计口径的总方向数
```

它不同于只统计 diff 新增/修改的几行，也不同于整个仓库覆盖。物理源码 326 行可以只有 214 个可执行行；分母要从当前构建的覆盖信息读取。项目中历史和通用报告可能并存 changed-line 等字段，不能只看一个叫 `coverage` 的数字就认定口径相同。

原生测试框架、随机单输入、A、B 必须用同一目标范围和原代码构建口径比较。随机一次覆盖低只说明那一个输入，不能证明随机策略总体效果。

### 9.3 观察覆盖与检查通过覆盖

冻结实验会区分：

- raw：将取得的输入放回原代码，实际看到的覆盖。
- eligible / accepted：在该实验要求的路径检查条件下可纳入的方法结果。

原代码能运行某输入，只能支持 raw；摘要路径检查仍 `unverified` 时，不应把 raw 宣称为已验证摘要收益。另一方面 `unverified` 也不证明 raw 覆盖是假的，需要分别陈述。

比较时还要看 B 新增、B 丢失的具体行/分支集合，不能仅看四舍五入后的百分比。

### 9.4 时间与成本

同时保留主 KLEE 墙钟时间、SolverTime/QueryTime、完成/部分路径、分叉/状态、目标调用、摘要 guard 后标记，以及准备和检查费用。只有证明同样目标达成、范围可比时，才解释为加速。

按 KTest 生成时间再回放得到的“首次覆盖时间”，是**该测试可用时能确认的覆盖时间**，不一定是 KLEE 在内存中第一次执行分支的精确时刻。当前不能把它冒充逐分支精准计时。

## 10. 最近实验中我实际做过哪些操作

这一节将有文件证据的操作和工具默认流程分开。不是把聊天历史中每条建议都写成已实现；也不能从现有文件恢复所有历史 shell 命令。

### 10.1 当前复杂 diff 场景

Commit：`aa5994b0174b8042d3d5a3887c162b6be2cab74f`。目标：`src/libgit2/diff_tform.c::git_diff_find_similar`，源码范围 802～1127，共 326 个物理行；该次覆盖口径为 214 个可执行行、162 个分支方向。

| 操作 | 是自动能力还是人工辅助 | 验证/实际影响 |
|---|---|---|
| 参考原生测试和真实对象准备七个场景 | 上下文收集有自动部分，复杂实验准备也有人工作业 | 保留真实 Git 对象与场景，不能称为任意 Commit 一键生成同等质量场景 |
| 将准备改为内存对象库和只读配置快照，并处理对象所有权问题 | 人工实验工程修改 | 不是 LLM 摘要本身的效果；保留真实对象和哈希校验 |
| 使用共同的可移植排序构建处理环境兼容 | 人工共同构建调整 | A/B 若比较必须使用同样构建，不能算为 B 独有算法收益 |
| 优化内联 C 提示后离线生成摘要 | 工具调用 LLM | 保存了生成及链接记录；后续重跑复用这些产物 |
| 把只影响目标函数的符号选项移到读取对象/构造 diff 后 | 人工 Harness 调整 | 目的为减少前置准备的重复执行；不是摘要自动完成 |
| 将七场景选择改为显式 switch，场景参数用对应常量 | 人工 Harness 调整 | 保留七场景；1270 个具体输入的原生对照观察一致，不是全域形式证明 |
| 对最新 Harness 只重跑 B 400 秒配置 | 执行冻结脚本 | 没有重新生成摘要，没有同步新跑 A/C |
| 读日志、IR、调用标记，定位 guard 剪枝 | 人工诊断 | 定位实际阻塞点，不等于自动修复机制已完成 |

最新文件：

- [Harness 完整源码](../../evidence/complex-diff-aa5994b0-dispatch-20261129/harness.c)
- [Harness 修改补丁](../../evidence/complex-diff-aa5994b0-dispatch-20261129/harness.patch)
- [1270 输入原生对照](../../evidence/complex-diff-aa5994b0-dispatch-20261129/native-comparison.json)
- [冻结计划](../../evidence/complex-diff-aa5994b0-dispatch-20261129/experiment-plan-b.json)
- [本次 B 报告](../../evidence/complex-diff-aa5994b0-dispatch-20261129/experiment-b/report.json)
- [最终核对记录](../../evidence/complex-diff-aa5994b0-dispatch-20261129/final-b-verification.json)
- [复用的候选和上下文](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/prepared-candidates.json)
- [复用的摘要函数体全集](../../evidence/complex-diff-aa5994b0-b-inline-20261129/experiment-portable/generation/prepared-summaries.json)

最新 B 的配置是 400 秒，但实际约 **13.776 秒**结束，**0 个 KTest、目标函数没有进入**。报告记录 4 种摘要的 guard 后标记，共出现 7 次；不能把它说成全部摘要执行。

现有审计定位到 `git_cache_store_raw` 的摘要域没有覆盖实际需要的缓存开启、正常大小 commit 对象状态，剩余路径被排除。后置检查还存在 PCRE 插桩编译问题，报告为 `unverified`。这次不能解释为“耗时依赖被正确简化，所以加速了”。

### 10.2 之前成功的解析例子

Commit：`1e9bbdc068642beb7cecd780d4c58e9571a0d787`，目标 `git_config_parse_int64`，摘要依赖 `git__strntol64`。

该例子中人工明确了受限十六进制输入域、字符到数字的公式和溢出关系，并反馈给模型生成简短实现。历史记录的原代码回放覆盖为 A 17/30 行、B 28/30 行；本次整理前已有独立回放审计支持这些具体输入的结果。

它展示了“正确的计算关系能减少符号执行展开”的可能性；**不能当作当前自动工具已经能从任意源码独立推导出同样公式的证据**。人工推导、构建和各阶段预算也必须单列。

完整证据与人工/自动差异见：[例子与证据说明](../../evidence/positive-example-audit-20261129/例子与证据说明.txt)、[详细差距分析](../../evidence/positive-example-audit-20261129/手工成功与自动化差距分析.txt)。

## 11. 自动化仍然缺什么

| 已有的东西 | 仍然不能保证的东西 | 实际后果 |
|---|---|---|
| 依赖扫描及调用上下文 | 所有间接调用、回调都正确解析且实际会执行 | 候选很多，但真正参与目标的可能少 |
| 输出谓词和前置条件线索 | 任意源码的完整输入逆推和循环不变量推导 | 容易只得到输出要求，缺少便宜且正确的输入关系 |
| 可获得的入口观察和源码上下文 | 将观察正确推广成有用输入类 | 可能只建模初始化/立即返回，或过度推广；取消见证门槛并不自动解决这一点 |
| 多方向 JSON 和 C case | 所有方向真正可达，且连续多次调用的状态兼容 | 每个摘要局部看似合理，组合后却剪掉目标路径 |
| 输入域限制 | 在不丢目标覆盖的前提下减少计算 | `assume` 可以减少探索，也可以直接让全部状态消失 |
| 编译器上下文和环境安全提示 | 模型从不猜错类型、宏、外部调用 | 仍需编译及运行证据 |
| 原函数/摘要实际路径检查 | 所有类型、内存和全局/TLS 状态完整可比较 | 可能 `unverified`，不能自动确认收益 |
| 有错误反馈和轮间修复 | 反馈总能包含根因，LLM 总能修对 | 可能反复失败；提高预算并不能补足算法能力 |
| 执行统计和覆盖记录 | 自动定位唯一瓶颈并生成最佳摘要 | 目前关键诊断仍有人工参与 |

所以现在更准确的定位是：**一个离线、LLM 辅助、受限输入域的 C 摘要实验工具，带编译检查、实际输入后置检查和覆盖评估。**它还不是已完成通用输入输出逆推、摘要组合可达性保证、自动性能优化闭环的系统。

## 12. 文件索引与本次整理操作

### 12.1 到哪里查原始材料

| 想知道什么 | 看哪里 |
|---|---|
| 允许的模式和当前约定 | [AGENTS.md](../../AGENTS.md) |
| 自动入口、参数和模式校验 | [run_offline.py](../../run_offline.py)、[run_auto.py](../../examples/online_summary/run_auto.py) |
| Harness 上下文、生成、组装和验证 | [harness_auto.py](../../harness_auto.py) |
| AST、Commit、基础构建/回放 | [oda_commit.py](../../oda_commit.py) |
| 候选分析和主实验分派 | [dynamic.py](../../examples/online_summary/dynamic.py)、[run_dynamic.py](../../examples/online_summary/run_dynamic.py) |
| 谓词提取和关系线索 | [target_goals.py](../../examples/online_summary/target_goals.py)、[predicate_relations.py](../../examples/online_summary/predicate_relations.py) |
| 独立入口探测 | [entry_contract.py](../../examples/online_summary/entry_contract.py) |
| 摘要生成、guard、编译、预算和修复 | [direct_link.py](../../examples/online_summary/direct_link.py) |
| 历史见证提案与确认（当前生成不调用） | [witness.py](../../examples/online_summary/witness.py) |
| 后置检查 | [ktest_validation.py](../../examples/online_summary/ktest_validation.py) |
| LLM 配置和 HTTP 参数适配 | [llm_client.py](../../llm_integration/llm_client.py) |
| 请求进程包装 | [structured_relations.py](../../examples/online_summary/structured_relations.py)、[request_worker.py](../../llm_integration/request_worker.py) |
| 冻结 A/B | [frozen_ab.py](../../examples/online_summary/frozen_ab.py) |
| 当前提示词完整快照和原文件行号 | [prompt-sources.json](prompt-sources.json) 及 [prompts](prompts/) |

常见的单候选证据目录结构如下；不是承诺每轮都有全部文件，未到该阶段就不会生成：

```text
offline/direct-round-<轮数>/<候选编号>/
  prompt.txt              # 此次摘要请求真正发送的用户提示
  response.txt            # 此次原始响应
  body.c                  # 成功解析并组装的函数体
  c-stub-report.json       # 本候选阶段、失败原因、上下文和耗时
  ...                     # 关系、预处理上下文、编译/检查证据
```

检查某个函数时建议顺序：候选是否入队 → 是否真的发出摘要请求 → 响应是什么 → C 是否生成 → 编译/链接是否通过 → 本轮是否执行 → 是否越过 guard → KTest 后置结果 → 原代码新增覆盖/成本。旧实验可能还含见证失败，新版不再有该生成前门槛。

### 12.2 本次为写这份 README 实际进行了什么

1. 阅读项目规则、已有规划记录和相关历史索引，确定本次只做说明文档。
2. 沿当前入口逐段阅读 Harness、依赖/谓词、见证、C 生成、编译、KLEE、后置检查和修复代码；核对函数调用关系，而不是仅根据文件名判断模式。
3. 阅读最近冻结 B 的脚本、计划、报告及历史正例审计，区分复用、人工改动和新生成。
4. 在 WSL 中只加载配置和计算工具指纹，输出非敏感字段；没有请求模型，也没有测试 API 可用性。
5. 从 Python AST 定位五个实际函数，逐字提取完整源码附录，记录原文件行号与哈希；附录中的历史条件分支另行说明。
6. 新建本文，逐项标明输入、输出、提示词、检查时点、预算、限制和当前实际结果；保留原有文档及实验文件。
7. 回读文档，核验本地链接、源码快照与哈希、关键报告数字；将核对结论写入当前规划记录。

随后按用户要求删除前置见证请求、回放和 A 的 KTest 依赖，并更新报告字段、协议版本、回归测试和本文。保留 A 对照、独立入口探测、B 后置检查和原代码回放。测试包含模拟 A 超时且没有 KTest 的调度场景，以及实际 Clang/KLEE 的小型回归用例；没有请求真实模型、重跑 libgit2 实验或改变历史结果。
