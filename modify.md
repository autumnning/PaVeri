# 大网表分区优化记录

## 1. 2026-11-27 最终实现

当前默认流程为自适应完整设计验证，而不是无条件进入 EQY：

```text
一次 Verilog 解析，同时导出 JSON + RTLIL
        ↓
组合设计完整 miter（限时）
  ├─ UNSAT → PASS
  ├─ 完整模型 → 确认 FAIL
  └─ 无结论 → equiv_make + equiv_simple
                    ├─ 全部 $equiv 证明 → PASS
                    └─ 无结论 → 安全、预算检查后的单次 EQY setup
```

已实施的正确性边界：

- 顶层输入是共同环境，顶层输出只作为比较目标；默认 match 不再包含输出，显式切点也
  拒绝与输出 bit alias 的内部 netname。
- 自动内部切点仍按真实 Gold/Gate bit tuple 去重，并排除所有端口 bit。
- 检测 input/output 共享 Yosys bit ID 的跨角色 alias；命中时禁止 EQY 分区裁决。
- setup 后审计每个 `partition.inbits`；顶层输出自由化、未登记切点或损坏元数据均
  使分区模型失效。
- EQY 分区 `FAIL` 只记为 `CANDIDATE_FAIL`。完整 miter 复现后才是最终 `FAIL`；
  `equiv_simple` 完整证明可推翻伪反例；其他情况返回 `UNKNOWN`。

已实施的性能与资源修改：

- JSON 导出阶段同时写 RTLIL，后续完整验证和 EQY 读取该 RTLIL，不重复解析大 RTL。
- EQY 只执行一次 setup；Python 分类后直接运行同一 `strategies.mk` 中选中的
  `strategies/<partition>/prove/status`，删除第二次 selected setup 和 `eqy -c` 路径。
- setup 前估算分区产物上界：
  `max(cell_count) × (自动切点数 + 共同输出 bit 数 + 1) × 1024`；默认预算 5 GiB。
- 所有外部阶段使用独立进程组、流式日志、阶段超时、进程树 RSS、单日志和工作目录
  上限；超限杀死整个进程组并返回 `UNKNOWN`，不产生孤儿进程。
- PASS/确认 FAIL 后删除可再生成的 JSON、RTLIL 和分区 JSON/RTLIL；保留报告、配置、
  日志、状态和完整设计反例。`--keep-artifacts` 可关闭清理。

当前 EQY CLI 在 setup 内仍无条件物化全部分区 RTLIL。本轮没有修改外部 EQY/Yosys
二进制；真正的 metadata-only/按需 `write_rtlil` 仍是后续工作，现由前置预算避免失控。

## 2. 当前源码验证结果

| 用例 | 最终结果 | 路由与耗时 | 峰值 RSS | EQY setup | 产物 |
|---|---:|---|---:|---:|---:|
| `demo/gate_v1` | PASS | full miter，0.61 s | 子秒阶段未采样 | 0 | 已清理分析缓存 |
| `demo/gate_bug` | FAIL | full miter，0.61 s，完整反例确认 | 子秒阶段未采样 | 0 | 保留反例 |
| 强制增量 demo | PASS | 单次 setup + 仅 `top.y_edit` strategy，1.21 s | 子秒阶段未采样 | 1 | 可再生产物已清理 |
| `large` | FAIL | JSON/RTLIL 92.81 s + miter 149.68 s；总计 242.49 s | 12.37 GiB | 0 | 清理 1.43 GiB，保留约 120 KiB |
| `stress_3000` | PASS | miter 300.28 s TIMEOUT + `equiv_simple` 362.03 s；总计 664.32 s | 2.33 GiB | 0 | 48,879/48,879 已证明 |

`large` 的 EQY 产物估算为 154.4 GiB，明显超过默认 5 GiB 预算；实际完整 miter
直接找到反例，因此完全没有进入分区路径。旧增量运行 3600 秒仍未进入正式证明，并曾
生成约 107.8 GB 文件；当前终态目录约 120 KiB。

`stress_3000` 的 Gate JSON 检出 64 个跨角色 alias group。旧分区模型有 257/318 个
分区把顶层输出作为自由 PI，曾产生 5/7 分区 FAIL；当前绕过该不安全模型，并由
`equiv_status -assert` 确认全部 48,879 个 `$equiv`，最终为 PASS。

验证命令：

```bash
python3 -m py_compile incremental_eqy.py tests/test_incremental_eqy.py
python3 -m unittest -v tests/test_incremental_eqy.py
```

结果为 25/25 单元测试通过；另完成上述 5 个端到端用例，结束后进程表无 Yosys/EQY/SBY
遗留进程。完整机器可读结果位于 `results/optimized_validation_20261127/`。

> 以下第 3～9 节是早期“受限 match + 两次 setup”方案的历史记录；当前行为以本节和
> `README.md` 为准。


## 3. 根因

1. 两份 large 输入各有 239,751 行、214,335 条组合 `assign`，但只修改了
   `n214713` 的一个运算符。
2. 旧配置没有 `[match]`/`nodefault`，EQY 自动使用 `gold-match *`，产生
   214,592 个 matched IDs。
4. `eqy_partition` 为约 214k 个 fragment/partition 输出稠密的
   Fragment-Partition-Matrix。其双层遍历约为 `214335^2`，即约 459 亿个关系项，
   所以在进入正式 SAT/PDR 之前就产生了数小时 CPU 开销和数十 GB 日志风险。

## 4. 本次已实施修改

### 4.1 受限 match 策略

`dependency_report()` 在已经加载的 Gold/Gate Yosys JSON 中提取方向和位宽均兼容的
同名顶层端口。正常运行时，discovery 与 selected 配置都写入：

```text
[match *]
nodefault
gold-match <shared-port-1>
gold-match <shared-port-2>
...
```

这样不会再静默退回 `gold-match *`。若没有任何兼容端口，流程 fail closed，直接
报错，不启动全内部网络匹配。顶层兼容端口始终保留；用户仍可通过重复的
`--match-net NAME` 添加经过确认的内部 cutpoint。

端口和自动候选通过 `eqy_net_pattern()` 输出。生成配置显式写入 `splitnets off`，因此
packed vector 和标量化名称都各自对应一个精确 ID。只有纯字母数字下划线名称裸写；
包含 `[]`、`.`、`*`、斜杠、空白等字符的名称统一转成单 token 锚定正则，避免目标
缺失时退化为通配匹配，也避免配置注入。

### 4.2 有界自动内部 match

默认开启内部 cutpoint 自动选择，但不会恢复无界的 `gold-match *`。候选必须同时满足：

- Gold/Gate 同名、同位宽；
- 不是顶层端口或其别名，也不是 `$` 开头的内部临时名；
- 每一位在两边都具有唯一驱动；
- 局部驱动结构指纹和递归结构指纹都完全一致；
- 位于变更影响锥之外；
- 组合依赖分析完整，不存在已识别的时序、环、黑盒、inout 或多驱动歧义。

同一组物理 bit 的多个别名只保留一个规范名称。选择时先取“稳定网络进入 affected
cone”的边界点，再按输入到节点的拓扑深度做确定性分散抽样，避免简单选择名称排序
最前面的连续节点。

默认 `--auto-match-limit 256`，预算按预计 EQY matched ID 数量计算；在当前
`splitnets=off` 配置下，一个 packed vector 也是一个 ID。硬上限为 4096。
`--no-auto-match` 或
`--auto-match-limit 0` 可关闭。显式 `--match-net` 不占自动预算。分析不完整时仅禁用
自动内部 match，顶层端口和用户显式规则仍保留。

对当前 large 设计，默认规模约为 384 个顶层端口 entity 加最多 256 个内部 entity，
即约 640 个匹配点；即使按平方矩阵估算也约为 41 万关系项，远低于旧配置的约 459 亿项。
自动 match 不自动产生 `join`，也不直接产生 PASS；每个切点仍由相应上游分区承担证明。

### 4.3 非硬编码 join 策略

- 删除四个示例名称的默认值。
- 无 `--join` 时，解析结果固定为 `[]`，配置中不生成 `[collect *]`。
- 只有显式 `--join PATTERN` 才生成 `join PATTERN`。
- 每个显式 join pattern 同时生成 `gold-match PATTERN`；否则 `nodefault` 会使内部
  join 目标在 collect 阶段不可见。
- 重复参数按首次出现顺序去重。
- `--no-joins` 保留，用于包装脚本显式清空规则。

`join` 只改变分区粒度，不直接产生 PASS。减少 match/cutpoint 可能让单个 formal cone
变大，因此需要根据实际设计在“分区数量”和“单分区难度”之间调节。

### 4.4 一致性与可观测性

- discovery 和 selected 两次配置使用完全相同的 resolved match/join 规则，防止两次
  setup 得到不同分区集合。
- `incremental_report.json` 的 `partitioning` 记录最终 match nets/patterns、兼容端口、
  自动候选数、自动选择数/entity 数、截断状态、禁用原因、显式 match 和 join patterns。
- setup 后解析真实 `matched.ids`，确认顶层、自动和显式 exact match 全部落地；任一点被
  `prep/opt` 删除都会 fail fast。报告同时记录实际行数与期望 exact 数量。
- Markdown 报告新增顶层、自动、显式 match 数量和 join 列表。
- CLI 解析被提取为 `parse_cli_args()`，便于直接回归默认行为。

## 5. 涉及文件

| 文件 | 本次作用 |
|---|---|
| `incremental_eqy.py` | 端口策略、自动内部候选过滤/抽样/上限、EQY pattern、配置、CLI、报告 |
| `tests/test_incremental_eqy.py` | 自动 match、规模上限、别名、拓扑分散、join、CLI 及两阶段一致性回归 |
| `README.md` | 更新默认 match/join 行为和命令示例 |
| `modify.md` | 事故、修改、风险、验证与后续路线记录 |
| `.local_run*.eqy` | 运行时生成文件；下次运行自动重建，不应手工作为源码维护 |
| `build/*` | 运行产物；不属于规则源码 |
| `/home/link/tools/oss-cad-suite/.../eqy_partition.so` | 外部工具；本次未修改，矩阵开关需要后续源码补丁和重编译 |

## 6. 正确性约束

- 所有 Gold/Gate 兼容顶层端口必须进入 match 集合。
- 自动内部 cutpoint 只能来自完整分析下局部及递归结构完全一致的保守候选；结构不同但
  功能等价的内部点仍需用户通过 `--match-net` 明确指定。
- packed 输入的结构标签包含位序，例如 `a[0]` 与 `a[1]` 不会再共享 `INPUT:a` 指纹。
- 依赖分析不完整、分区映射失败、位于影响锥内或结构签名不同的分区仍必须交给 EQY。
- 本次优化只缩小 discovery 的匹配/分区规模，不放宽 direct PASS 条件。
- 不允许在自动规则失败时静默回退到 `gold-match *`。

## 7. 后续优化路线

### P0：防止再次失控

1. 为 `eqy_partition` 增加 `-no-matrix`，或仅在 debug 模式打印矩阵；必须跳过双层
   遍历，不能只把日志重定向到 `/dev/null`。
2. setup 前统计 resolved matched IDs，按 `fragments x partitions` 的预测规模设置阈值，
   超限时 fail fast。
3. 改造 `run_timed()`：独立进程组、wall-clock timeout、KeyboardInterrupt/异常时终止
   整个进程树、流式日志和日志大小上限，避免再次出现孤儿 Yosys。

### P1：真正使用增量信息

1. 已完成第一步：在 EQY discovery 之前选择少量结构相同的边界及拓扑分散 cutpoint；
   后续可根据真实 setup/formal 数据继续调整打分和默认预算。
2. 复用 discovery 的 `combined.il`、`partition.list` 和 `partitions/*.json`，仅重建
   strategy/makefile，避免 selected 阶段第二次完整 partition。
3. 让 `dependency_report()` 返回已构建的 `YosysJsonDesign`/signature map，供
   `classify_partitions()` 复用，避免再次读取和解析两份约 451 MiB JSON。

### P2：前端与求解优化

1. 单次 Yosys 同时输出 JSON 与 RTLIL；Gold/Gate 可在内存允许时并行。
2. 按 `RTL SHA256 + top + 工具版本 + pass 配置` 缓存未变化 Gold 的预处理产物。
3. 对纯组合设计评估 Yosys SAT、`equiv_*` 或 AIG/ABC CEC。调整 engine 无法解决
   discovery 的矩阵问题，必须在 P0/P1 之后进行。
4. 正式证明存在多个独立分区时，再增加受控的 EQY/SBY jobs 和每分区 timeout。

## 8. 验证计划

本次已执行：

```bash
python3 -m unittest -v tests/test_incremental_eqy.py
python3 -m py_compile incremental_eqy.py tests/test_incremental_eqy.py
```

结果：21 个单元测试全部通过，`py_compile` 通过；CLI `--help` 也已检查。
没有重新启动 large 的完整 EQY/formal 流程。

另外完成两项受控验证：

1. 对 `data/demo/gold.v` 与 `gate_v1.v` 执行 EQY setup-only。真实
   `matched.ids` 包含自动内部点 `top keep_sum keep_sum`，共匹配 `a/b/c/y_edit/y_keep`
   和 `keep_sum`；生成 3 个分区，`partition.log` 为 16 KiB。此验证同时确认
   `splitnets=off` 时 packed vector 应按基名精确匹配。另一个含标量转义名 `a[0]`、
   `y[0]` 的微型 setup 也确认锚定正则分别只产生一个真实 matched ID。
2. 直接复用 `.incremental_eqy_inputs` 中两份约 451 MiB 的 large JSON，仅运行
   `dependency_report()` 和自动选择器，不启动 EQY。结果为：依赖分析完整、384 个兼容
   顶层 ID、1 个直接变更网络、214,206 个安全内部候选、选择 256 个，其中 4 个为
   变更锥边界点（`n140191`、`n140204`、`n214712`、`n214718`）；耗时约 43.8 秒，
   Python 峰值 RSS 约 3,309,236 KiB（约 3.16 GiB）。该峰值仍较高，是继续优化两份
   451 MiB JSON 解析与签名存储的已知限制。

回归点包括：

- 默认 CLI 不包含四个旧 join 名称；
- 无 join 时没有 `[collect *]`；
- 自定义 join 只输出调用方提供的规则并去重；
- 配置包含 `[match *]`、`nodefault` 和全部兼容端口，不包含 `gold-match *`；
- 只自动选择同名同宽、唯一驱动、结构完全一致且在影响锥外的内部 net；
- 自动预算按 entity 计数并有硬上限，别名会去重，长链选择在拓扑上分散；
- 分析不完整或显式关闭时不生成自动内部 match；
- packed input 位序参与局部和递归指纹，不同 bit 接线不能直接 PASS；
- 配置显式固定 `splitnets off`，setup 后真实 `matched.ids` 必须覆盖全部 exact 规则；
- discovery/selected 的 match/collect 前缀完全一致；
- escaped/indexed 名称保持精确匹配。

大网表验收应先做受控 setup，而不是直接等待完整 formal：

1. 设置外层 timeout。
2. 检查 `matched.ids` 是否接近端口/cutpoint 数量，而不是 214k。
3. 检查 `partition.list` 能生成且 `partition.log` 不再平方增长。
4. 记录工具版本、resolved 规则、阶段耗时、峰值内存和产物大小。

## 9. 使用方式

默认行为（自动匹配兼容顶层端口，加最多 256 个安全内部 entity，无 join）：

```bash
python3 incremental_eqy.py \
  --gold data/large/base.v \
  --gate data/large/new.v \
  --top top \
  --workdir build/local_run_1119 \
  --force
```

调整或关闭自动内部 match：

```bash
python3 incremental_eqy.py \
  --gold data/large/base.v \
  --gate data/large/new.v \
  --top top \
  --workdir build/local_run_1119 \
  --force \
  --auto-match-limit 512

# 或添加 --no-auto-match
```

追加可信 cutpoint 和设计相关合并规则：

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate.v --top top \
  --workdir build/local_run --force \
  --match-net stable_boundary \
  --join result_bus
```

