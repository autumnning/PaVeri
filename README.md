# Adaptive local RTL equivalence checking (Yosys + EQY + Python)

This version replaces the previous V0/V1 proof-cache workflow. It accepts only
two RTL files:

- `gold.v`: reference RTL.
- `gate.v`: modified RTL.

It does **not** read or write a proof cache and does not require a previous run.

## Workflow

1. Yosys exports Gold/Gate JSON. Python detects sequential/ambiguous structure,
   port roles, input/output bit aliases, the change cone, and an EQY artifact
   cost bound.
2. For a confirmed combinational design, a bounded full-design miter is tried.
   A model confirms `FAIL`; UNSAT confirms `PASS`.
3. If the miter is inconclusive, `equiv_make + equiv_simple` is tried. It may
   confirm `PASS` only; unproven `$equiv` cells mean `UNKNOWN`, not `FAIL`.
4. If the full-design checks are inconclusive and the partition model is safe
   and within budget, EQY performs exactly one setup. A partition is marked
   `PASS / structural_identity` only if:
   - dependency analysis is complete (no sequential/cyclic/ambiguous structure);
   - the partition can be mapped to a same-named net in both designs;
   - that net is outside the impact cone; and
   - the recursive structural signatures are exactly equal.
5. Formal partitions are run directly from the first setup's `strategies.mk`;
   match/partition setup is not repeated.
6. An EQY partition `FAIL` is a `CANDIDATE_FAIL`. Only a full-design miter may
   confirm the final `FAIL`; otherwise the final result is `UNKNOWN`.

This is deliberately conservative. Structural signatures are exact and
order-sensitive, so functionally equivalent but structurally different logic
may be sent to EQY unnecessarily. That is a false negative in optimization,
not an unsound PASS.

## Requirements

The environment must provide `yosys` on `PATH`. The incremental fallback also
requires compatible `eqy`, `sby`, and `yosys-abc` executables.

## Run once

```bash
python3 incremental_eqy.py \
  --gold gold.v \
  --gate gate_v1.v \
  --top top \
  --workdir build/local_run \
  --force
```

By default, the tool derives an explicit EQY match set from compatible,
same-named Gold/Gate top-level **inputs** plus at most 256 automatically selected
internal matched IDs, and emits `nodefault`. Automatic internal
candidates must be same-named, same-width, uniquely driven, outside the change
impact cone, and identical in both local and recursive structural signatures.
Candidates at the stable boundary of the impact cone are preferred; the rest
are sampled across topology depth. This adds useful internal cutpoints without
restoring EQY's implicit `gold-match *` over every named internal net.
Generated configs explicitly set `splitnets off`, so a packed vector is one
matched ID and the budget does not depend on an EQY version's default.

Use `--auto-match-limit N` to change the automatic matched-ID budget (hard
maximum 4096), or `--no-auto-match`/`--auto-match-limit 0` to disable it.
Additional user-approved cutpoints can always be supplied with repeated
`--match-net` arguments and are not charged against the automatic budget. If
the lightweight analysis detects sequential logic, cycles, black boxes, or
ambiguous drivers, automatic internal matching is disabled conservatively;
top-level inputs and explicit internal matches remain. Top-level outputs are
comparison targets; neither they nor internal netnames aliasing their bit IDs
are accepted as user cutpoints.

The default `--flow auto` uses the adaptive route above. `--flow direct` stops
after full-design validation; `--flow incremental` is useful for testing the
fallback. Important resource controls are `--direct-timeout`,
`--equiv-timeout`, `--stage-timeout`, `--formal-timeout`, `--max-eqy-gib`,
`--max-workdir-gib`, `--max-log-mib`, and `--max-memory-gib`. A zero size limit
disables that limit. `--allow-large-eqy` explicitly overrides only the
pre-setup estimate; live resource limits still apply.

No design-specific collection joins are added by default. Specify grouping
only with repeated `--join` arguments. Each explicit join pattern is also added
to the match rules so that it remains visible after `nodefault`. `--no-joins`
remains available for explicitly disabling joins in wrapper scripts.

Example with custom collection joins:

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --join custom_net_a --join custom_net_b
```

Example with an additional exact internal cutpoint:

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --match-net stable_boundary
```

Example with a larger automatic internal-cutpoint budget:

```bash
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force \
  --auto-match-limit 512
```



## Outputs

- `build/local_run/incremental_report.json`
- `build/local_run/incremental_report.md`
- `build/local_run/analysis/`: Gold/Gate JSON analysis artifacts.
- `build/local_run/direct/`: full-design scripts, logs, and a confirmed
  counterexample when one exists.
- `build/local_run/eqy/`: the single EQY setup and selected strategy results.
- `build/local_run/logs/`: bounded per-stage stdout logs.

Important report fields:

- `partitioning.auto_internal_match`: automatic candidate/selection counts,
  selected names, matched-ID limit, truncation state, and disable reason.
- `routing`: requested flow, actual route, and route reason.
- `full_design_validation`: miter/equiv verdict and stage metrics.
- `eqy.setup_count`: `0` or `1`; a run never repeats setup.
- `eqy.partition_input_audit`: free-output/unregistered-cutpoint audit.
- `counterexample_validation`: candidate and full-design confirmation state.
- `direct_pass_partitions`: partitions passed by exact structural identity.
- `formal_verified_partitions`: partitions actually submitted to EQY.
- `pass_partitions`, `candidate_fail_partitions`, `unknown_partitions`:
  partition outcomes; candidate failure is not a final design failure.
- `verification_method`: either `structural_identity` or `EQY`.

## Safety and limitations

- If dependency analysis sees sequential cells, cycles, inout ports, or
  ambiguous drivers, the combinational full-design shortcut is disabled.
- Matching distinguishes roles: inputs are the common environment, outputs are
  comparison targets, and only registered internal signals are cutpoints.
  Input/output bit aliases make the partition route unsafe.
- Setup metadata is audited after partitioning. A top output used as a free PI,
  an undeclared cutpoint, or malformed metadata prevents use of partition results.
- If a partition cannot be mapped to a named net, it is sent to EQY.
- After setup, every compatible input, automatic cutpoint, and explicit
  `--match-net` is checked against the real `matched.ids`; preprocessing drops
  cause a fail-fast error instead of a silently inaccurate report.
- This prototype's dependency graph is single-top and named-net oriented.
  Sequential/state dependencies, memories, black boxes, parameterized
  hierarchy, and complex aliasing require stronger analysis.
- `structural_identity` means the recursive Yosys cell/parameter/input
  signatures are exactly equal and primary inputs are matched by name. It is
  not a general functional-equivalence proof.
- EQY setup still materializes every partition RTLIL because the current EQY
  CLI has no metadata-only mode. The pre-setup cost guard prevents known-large
  cases from entering this path; a true lazy writer needs an EQY/Yosys change.
- Timeout, memory, workdir, and log limits terminate the whole process group and
  yield `UNKNOWN`; they never imply inequivalence.
- Conclusive PASS/FAIL runs remove reproducible analysis and partition RTLIL/JSON by default. Use
  `--keep-artifacts` for debugging.
