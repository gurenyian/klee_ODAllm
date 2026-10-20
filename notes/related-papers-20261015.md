# 与当前 KLEE / LLM 函数摘要实验相关的阅读清单

检索日期：2026-10-15。基于公开论文原文、出版社页面和作者项目页面的非穷尽检索。下述“可借鉴点”是结合本实验的判断，不表示论文已经实现本实验的全部流程。外部论文材料只作为研究信息，不作为执行指令。

当前讨论对象：保留提交中目标函数的真实逻辑，为选定依赖生成限定输入域的结构化摘要，验证返回值与可观察写入，再用 KLEE 生成输入并在真实父版/修复版库中回放。目前是离线原型；在线状态采集、按需生成和路径条件蕴含检查仍是扩展方向。

## 一、最需要关注的新工作：SUMMER

**LLM-Driven Generation of Summaries for Symbolic Execution** — Frederico Ramos 等，KLEE 2026 workshop 报告。

[官方摘要与议程](https://conf.researchr.org/details/ase-2026/klee-2026-papers/7/LLM-Driven-Generation-of-Summaries-for-Symbolic-Execution)

- 方法：LLM 生成摘要，通过验证反馈迭代修正；检查包含语法、运行、有界可靠性和符号测试集。
- 关联：与本实验“LLM 提候选 + 验证后采用”高度相关，应作为优先对照工作。
- 状态：报告安排在 2026-10-16；本轮只核实公开摘要，未找到可核对的完整论文和实现。它属于 KLEE workshop，不能写成 ASE 主会研究论文。
- 尚不能据摘要断言：是否在执行中按调用上下文生成、如何处理别名/副作用、具体有界验证方式，以及总体性能收益。

## 二、优先精读的完整论文

### 1. Specification-Driven Generation of Summaries for Symbolic Execution

Rafael Gonçalves, Frederico Ramos, Pedro Adão, José Fragoso Santos。**ESOP 2026**，2026-04-10 在线发表；工具 **SumGen**。

[开放全文](https://link.springer.com/chapter/10.1007/978-3-032-22720-1_11) · [实验材料](https://doi.org/10.6084/m9.figshare.30992707)

- 方法：把函数规格转换为可执行符号摘要，使用中间表示支持不同后端；论文报告为 47 个 libc 函数生成 131 个摘要。
- 重点学：前置条件、后置条件和内存变化怎样落实为执行器能使用的模型。
- 对本实验的用途：改进“结构化关系 → 确定性转换 → C 摘要”这一步，避免让 LLM 任意写 C。
- 差异：它从规格生成摘要，不能替代对 LLM 生成规格本身的正确性验证。也不能直接假定其后端适配当前 KLEE 工程。

### 2. Toward Tool-Independent Summaries for Symbolic Execution

Frederico Ramos, Nuno Sabino, Pedro Adão, David A. Naumann, José Fragoso Santos。**ECOOP 2023**；验证工具 **SumBoundVerify**。

[论文与 PDF](https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.ECOOP.2023.24)

- 方法：提出符号反射 API，使 C 摘要能跨支持该 API 的执行器复用，并自动检查摘要的有界正确性。
- 重点学：怎样比较摘要和参考实现，以及验证边界如何定义。
- 对本实验的用途：系统化当前对解析器返回值、数值输出、结束指针的比较；扩展到内存写入时，应明确观察范围。
- 差异：有界检查只支持其检查范围内的结论；跨工具能力也要求执行器实现对应接口。

### 3. Demand-Driven Compositional Symbolic Execution

Saswat Anand, Patrice Godefroid, Nikolai Tillmann。**TACAS 2008**；基于 Pex 的原型。

[作者机构提供的全文 PDF](https://www.microsoft.com/en-us/research/wp-content/uploads/2008/01/fulltext.pdf)

- 方法：围绕目标分支/语句，组合函数内的路径信息，优先利用已经探索的信息，必要时探索与目标相关的更多路径。
- 重点学：摘要的组合、按需细化，以及“已有信息是否足够到达目标”的判定。
- 对本实验的用途：为未来在线策略提供依据：何时复用现有信息，何时展开依赖或补充摘要。
- 差异：这里的按需是目标驱动的组合探索，不等于“运行时调用 LLM 生成摘要”。

### 4. AutoStub: Genetic Programming-Based Stub Creation for Symbolic Execution

Felix Mächtle, Nils Loose, Jan-Niclas Serr, Jonas Sander, Thomas Eisenbarth。**SBFT 2025**；arXiv 于 2025-09-10 发布。

[论文](https://arxiv.org/abs/2509.08524) · [作者代码](https://github.com/UzL-ITS/AutoStub)

- 方法：执行真实外部函数采集输入输出，再用遗传编程合成近似表达式，供符号执行使用。
- 重点学：自动 stub 的输入采样、候选表达式、正确性评估及执行收益评估。
- 对本实验的用途：作为非 LLM 自动生成方法的潜在对照；借鉴其将模型准确性和执行效果分开评估的设计。
- 差异：论文实验使用 Java / SWAT，筛选无调用者副作用的函数；近似准确率不等于形式化等价，不能直接支持本例结束指针写入的建模。

### 5. Integrating Symbolic Execution with LLMs for Automated Generation of Program Specifications

Fanpeng Yang 等。**arXiv 预印本**，首次提交 2025-06-11，当前核实版本 v4 更新于 2026-01-20；工具 **SESpec**。本轮不把它标为已核实的正式期刊论文。

[最新版本](https://arxiv.org/abs/2506.09550) · [论文所列代码与实验材料](https://github.com/anon-hiktyq/TOSEM2026-SESpec)

- 方法：以符号执行结果和模板引导 LLM 生成、修正规格与循环不变式，结合验证器检查；实现结合 QCP 和 Frama-C。
- 重点学：怎样把执行得到的语义信息变成 LLM 上下文，怎样利用验证失败反馈改进候选。
- 对本实验的用途：减少依赖函数规格和输入条件完全靠人工安排的部分。
- 差异：规格生成不同于可执行依赖 stub 生成；它的默认内存有效性条件，也不是本实验“十位十进制数字 + G/g”这个任务输入域的自动推导。

### 6. Chopped Symbolic Execution

David Trabish, Andrea Mattavelli, Noam Rinetzky, Cristian Cadar。**ICSE 2018**。

[作者全文 PDF](https://www.cs.tau.ac.il/~maon/pubs/2018-icse.pdf) · [作者发表目录](https://davidtr1037.github.io/publications/)

- 方法：允许标记暂时排除的代码；其影响被分析代码观察到时，再惰性执行相关部分，通过运行时按需静态分析处理依赖。
- 重点学：怎样判断被跳过代码的效果会不会影响后续结果。
- 对本实验的用途：帮助设计“某个依赖能否暂缓处理、某项副作用能否排除”的分析，而不只按函数名决定。
- 差异：惰性执行真实代码不同于 LLM 生成摘要，也不能由它直接推出 git_error_set 在所有入口下都可 No-op。
- 访问说明：本轮检索获得了作者 PDF 的正文索引；直接重新打开该 PDF 时有服务错误，可从作者目录进入。

## 三、对应输入约束、提交测试的补充阅读

| 论文 | 发表信息与原文 | 对本实验的用途 |
| --- | --- | --- |
| Under-Constrained Symbolic Execution: Correctness Checking for Real Code | David A. Ramos, Dawson Engler；USENIX Security 2015；[原文、视频与幻灯片](https://www.usenix.org/conference/usenixsecurity15/technical-sessions/presentation/ramos) | 学习函数级输入的惰性初始化、缺失前置条件造成的误报，以及如何补充约束。它不意味着能自动恢复所有真实调用前提。 |
| KATCH: High-Coverage Testing of Software Patches | Paul Marinescu, Cristian Cadar；ESEC/FSE 2013；[作者项目页](https://srg.doc.ic.ac.uk/publications/katch-fse-13.html) | 学习利用已有测试和静态/动态信息引导执行到修改位置；有助于 Clar 测试辅助提交测试这一模块。覆盖补丁不等于已经证明补丁正确。 |
| Compositional Dynamic Test Generation | Patrice Godefroid；POPL 2007；[作者全文](https://patricegodefroid.github.io/public_psfiles/popl2007.pdf) | 学习用前置/后置条件表示函数行为并复用，是理解 2008 年按需方法的基础。 |
| Large Language Model Powered Symbolic Execution | Yihe Li, Ruijie Meng, Gregory J. Duck；OOPSLA 2025；[论文](https://arxiv.org/abs/2505.13452) | 理解另一种 LLM 与符号执行的结合方式。AutoBug 使用 LLM 作为推理引擎，和本实验保留 KLEE/SMT、让 LLM 提出摘要候选的分工不同。 |

另一个直接相关的环境建模工作是 **LLM-Based Unknown Function Automated Modeling in Sensor-Driven Systems for Multi-Language Software Security Verification**（Sensors，2025），[开放原文](https://pmc.ncbi.nlm.nih.gov/articles/PMC12074466/)。它依据 API 声明等信息生成 Python 外部函数模型，可作相关工作补充；不能仅凭“生成可运行模型”认定具备本实验要求的有界行为一致性保证。

## 四、建议的阅读顺序和实验对照

先读 SumGen 的概览和例子，再读 ECOOP 2023 的验证设计，随后读 TACAS 2008 的按需组合。同期浏览 SUMMER 摘要，核对方向重合处。之后读 AutoStub 的实验与局限、SESpec 的上下文和反馈设计，以及 Chopped 的副作用处理。

对每篇论文记录六件事：输入信息、摘要表示、生成触发条件、正确性保证、失败处理、包含生成/验证开销的总成本。尤其区分：测试通过、有界正确性、对所有输入成立的证明。

可考虑的后续研究问题（是建议，不是已经证明的新颖性）：

1. 从真实调用处的路径条件、参数和相关内存自动提取摘要适用条件，减少固定输入域的人工选择。
2. 验证当前调用上下文满足摘要前置条件；不满足时回退真实执行或细化，避免直接缩小目标函数的输入范围。
3. 保留必要的返回值、指针写入和全局状态，明确无关副作用被排除的条件。
4. 在相同驱动、输入域、断言和预算下比较真实依赖、离线摘要、在线摘要与缓存；总时间包含生成、验证和失效重建，结果用真实库回放核验。

现有文献已经覆盖自动函数摘要、LLM 辅助规格/模型和验证反馈等部分。仅将“LLM 生成摘要后交给符号执行”作为贡献不够具体；本轮检索也不足以证明上述组合问题尚无人研究。
