# 自适应本地 RTL 等价性验证（Yosys + EQY + Python）

本版本取代了此前的 V0/V1 证明缓存流程，仅接收两个 RTL 文件：

- `gold.v`：参考 RTL。
- `gate.v`：修改后的 RTL。

本工具**不会**读取或写入证明缓存，也不要求此前已经运行过验证。

## 工作流程

1. Yosys 导出 Gold/Gate JSON。Python 检测时序或歧义结构、端口角色、输入/输出
   bit alias、修改影响锥以及 EQY 产物成本上界。
2. 对确认是组合逻辑的设计，首先运行带时间限制的完整设计 miter。找到模型即确认
   `FAIL`；证明 UNSAT 即确认 `PASS`。
3. 如果 miter 无法得出结论，则运行 `equiv_make + equiv_simple`。该步骤只能确认
   `PASS`；存在未证明的 `$equiv` 单元表示 `UNKNOWN`，而不是 `FAIL`。
4. 如果完整设计检查仍无结论，并且分区模型安全且未超出预算，EQY 只执行一次 setup。
   只有同时满足以下条件，分区才会被标记为 `PASS / structural_identity`：
   - 依赖分析完整，不存在时序、环或歧义结构；
   - 分区能够映射到两个设计中同名的网络；
   - 该网络位于修改影响锥之外
   - 递归结构签名完全相同。
5. 需要形式验证的分区直接使用第一次 setup 生成的 `strategies.mk` 运行，不重复执行
   match 或 partition setup。
6. EQY 分区的 `FAIL` 只记为 `CANDIDATE_FAIL`。只有完整设计 miter 能确认最终
   `FAIL`；否则最终结果为 `UNKNOWN`。

该流程有意采用保守策略。结构签；名要求精确匹配且对顺序敏感，因此功能等价但结构不同
的逻辑可能被不必要地提交给 EQY。这只会导致优化层面的假阴性，不会产生不可靠的 PASS。

## 环境要求

环境的 `PATH` 中必须包含 `yosys`。使用增量回退路径时，还需要版本兼容的 `eqy`、
`sby` 和 `yosys-abc`。

## 单次运行

```bash
python3 incremental_eqy.py \
  --gold gold.v \
  --gate gate_v1.v \
  --top top \
  --workdir build/local_run \
  --force
```

默认情况下，工具会从 Gold/Gate 中方向和位宽兼容的同名顶层**输入**，以及最多 256 个
自动选择的内部匹配 ID 中构造显式 EQY match 集合，并生成 `nodefault`。自动内部候选
必须满足：同名、同宽、唯一驱动、位于修改影响锥之外，并且局部与递归结构签名均完全
一致。优先选择修改影响锥稳定边界上的候选，其余候选按拓扑深度分散采样。这样可以增加
有效的内部切点，同时避免恢复 EQY 对所有命名内部网络隐式执行的 `gold-match *`。
生成的配置会显式设置 `splitnets off`，因此一个 packed vector 只对应一个匹配 ID，
预算不会依赖不同 EQY 版本的默认行为。

使用 `--auto-match-limit N` 可以修改自动匹配 ID 的预算，硬上限为 4096；使用
`--no-auto-match` 或 `--auto-match-limit 0` 可以关闭自动匹配。用户可以重复指定
`--match-net`，添加经过确认的额外切点；这些显式切点不占用自动预算。如果轻量级分析
检测到时序逻辑、环、黑盒或歧义驱动，则会保守地关闭自动内部匹配，但保留顶层输入和
显式内部匹配。顶层输出属于比较目标，顶层输出以及与其 bit ID 互为 alias 的内部
netname 都不能作为用户切点。

默认的 `--flow auto` 使用上述自适应流程。`--flow direct` 在完整设计验证后停止；
`--flow incremental` 可用于测试增量回退路径。主要资源控制参数包括：
`--direct-timeout`、`--equiv-timeout`、`--stage-timeout`、`--formal-timeout`、
`--max-eqy-gib`、`--max-workdir-gib`、`--max-log-mib` 和 `--max-memory-gib`。
大小限制设为 0 表示关闭对应限制。`--allow-large-eqy` 只会显式覆盖 setup 前的成本
估算，运行时资源限制仍然生效。

默认不会添加任何设计相关的 collect join。只有重复指定 `--join` 才会执行分组。
每个显式 join pattern 也会加入 match 规则，确保使用 `nodefault` 后该信号仍然可见。
包装脚本可以使用 `--no-joins` 显式关闭 join。

使用自定义 collect join 的示例：

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --join custom_net_a --join custom_net_b
```

添加一个精确内部切点的示例：

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --match-net stable_boundary
```

增大自动内部切点预算的示例：

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --auto-match-limit 512
```

## 输出文件

- `build/local_run/incremental_report.json`
- `build/local_run/incremental_report.md`
- `build/local_run/analysis/`：Gold/Gate JSON 分析产物。
- `build/local_run/direct/`：完整设计验证脚本、日志，以及存在时的已确认反例。
- `build/local_run/eqy/`：单次 EQY setup 和选中策略的运行结果。
- `build/local_run/logs/`：受大小限制的各阶段标准输出日志。

重要报告字段：

- `partitioning.auto_internal_match`：自动候选数、选择数、选中名称、匹配 ID 上限、
  是否截断以及禁用原因。
- `routing`：请求的流程、实际采用的路径和选择原因。
- `full_design_validation`：miter/equiv 结论和阶段指标。
- `eqy.setup_count`：值为 `0` 或 `1`；单次运行永远不会重复 setup。
- `eqy.partition_input_audit`：自由输出和未登记切点审计。
- `counterexample_validation`：候选反例及完整设计确认状态。
- `direct_pass_partitions`：通过精确结构一致性检查的分区。
- `formal_verified_partitions`：实际提交给 EQY 的分区。
- `pass_partitions`、`candidate_fail_partitions`、`unknown_partitions`：分区结果；
  候选失败不等于最终设计失败。
- `verification_method`：取值为 `structural_identity` 或 `EQY`。

## 安全性与限制

- 如果依赖分析发现时序单元、环、inout 端口或歧义驱动，则禁用组合逻辑完整设计
  快速路径。
- 匹配过程严格区分信号角色：输入是共同环境，输出是比较目标，只有已登记的内部信号
  才能作为切点。输入/输出 bit alias 会使分区路径被判定为不安全。
- 分区后会审计 setup 元数据。顶层输出被作为自由 PI、出现未声明切点或元数据损坏时，
  分区结果不会被采用。
- 无法映射到命名网络的分区会被提交给 EQY。
- setup 后会根据真实 `matched.ids` 检查每个兼容输入、自动切点和显式
  `--match-net`。如果预处理删除了任何目标，流程会立即失败，而不会生成静默失真的报告。
- 当前原型的依赖图以单顶层模块和命名网络为中心。时序或状态依赖、存储器、黑盒、
  参数化层次结构和复杂 alias 需要更强的分析能力。
- `structural_identity` 表示递归 Yosys 单元、参数和输入签名完全一致，并且主输入按名称
  匹配；它不是通用的功能等价性证明。
- 当前 EQY CLI 没有仅生成元数据的模式，因此 EQY setup 仍会物化每个分区的 RTLIL。
  setup 前的成本守卫会阻止已知超大设计进入该路径；真正的惰性写出需要修改 EQY/Yosys。
- 超时、内存、工作目录或日志限制会终止整个进程组并返回 `UNKNOWN`，绝不表示设计不等价。
- 得到确定的 PASS/FAIL 后，默认删除可再生成的分析和分区 RTLIL/JSON。调试时可使用
  `--keep-artifacts` 保留这些文件。
