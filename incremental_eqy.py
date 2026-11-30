#!/usr/bin/env python3
"""Adaptive full-design and incremental RTL equivalence checking.

For combinational designs a bounded full-design proof is tried first.  EQY is
used only when that proof is inconclusive and its partition model is safe and
within budget.  A partition FAIL is never accepted as a design FAIL without a
full-design confirmation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import signal
import shutil
import subprocess
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Iterator

# sys.setrecursionlimit(10000)
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def yosys_quote(path: Path) -> str:
    # Yosys command parser accepts quoted filenames. Escape backslashes and quotes.
    value = str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def yosys_read_command(path: Path) -> str:
    """Read a cached RTLIL design or parse SystemVerilog at the outer boundary."""
    command = "read_rtlil" if path.suffix in {".il", ".rtlil"} else "read_verilog -sv"
    return f"{command} {yosys_quote(path)}"


_EQY_DIRECT_ENTITY_RE = re.compile(r"^[A-Za-z0-9_]+$")
_NATURAL_PART_RE = re.compile(r"(\d+)")

DEFAULT_AUTO_MATCH_LIMIT = 256
MAX_AUTO_MATCH_LIMIT = 4096
DEFAULT_DIRECT_TIMEOUT = 300
DEFAULT_EQUIV_TIMEOUT = 600
DEFAULT_STAGE_TIMEOUT = 1200
DEFAULT_MAX_WORKDIR_GIB = 5.0
DEFAULT_MAX_LOG_MIB = 512.0
DEFAULT_MAX_MEMORY_GIB = 16.0


def _eqy_regex_literal(value: str) -> str:
    """Escape a literal for EQY's slash-delimited Python regex syntax."""
    escaped = []
    for char in value:
        codepoint = ord(char)
        if char == "/":
            escaped.append(r"\/")
        elif char.isspace() or codepoint < 32 or codepoint == 127:
            if codepoint <= 0xFF:
                escaped.append(f"\\x{codepoint:02x}")
            elif codepoint <= 0xFFFF:
                escaped.append(f"\\u{codepoint:04x}")
            else:
                escaped.append(f"\\U{codepoint:08x}")
        else:
            escaped.append(re.escape(char))
    return "".join(escaped)


def eqy_exact_pattern(name: str) -> str:
    """Return an EQY pattern that matches exactly one entity name.

    Plain alphanumeric/underscore Yosys names can be emitted directly. Names
    containing any EQY shell/regex metacharacter use an anchored regex, so a
    missing exact ID can never fall back to a broader pattern match. Whitespace
    is encoded so the config remains one token and cannot inject another line.
    """
    if not name:
        raise ValueError("EQY match net name must not be empty")
    if _EQY_DIRECT_ENTITY_RE.fullmatch(name):
        return name

    return "/^" + _eqy_regex_literal(name) + "$/"


def eqy_net_pattern(name: str, width: int) -> str:
    """Return an EQY entity pattern for a logical JSON net or port.

    This flow leaves EQY's ``splitnets`` option disabled, so a packed vector is
    one matched ID (for example ``bus w=7:0``), while a scalar escaped
    identifier such as ``a[0]`` is also one exact ID.  Both therefore use the
    exact JSON name.
    """
    if width <= 0:
        raise ValueError(f"EQY match net width must be positive: {name!r}={width}")
    return eqy_exact_pattern(name)


def _natural_key(name: str) -> tuple[tuple[int, Any], ...]:
    """Sort numbered RTL names numerically (n2 before n10), deterministically."""
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in _NATURAL_PART_RE.split(name)
        if part
    )


def _spread_order(items: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Return a deterministic breadth-first midpoint order over sorted items."""
    if not items:
        return
    ordered = sorted(
        items,
        key=lambda item: (
            item["depth"], -item["fanout"], _natural_key(item["name"]),
        ),
    )
    ranges = [(0, len(ordered))]
    while ranges:
        next_ranges = []
        for start, end in ranges:
            if start >= end:
                continue
            middle = (start + end) // 2
            yield ordered[middle]
            if start < middle:
                next_ranges.append((start, middle))
            if middle + 1 < end:
                next_ranges.append((middle + 1, end))
        ranges = next_ranges


def _directory_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return total
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _has_oversized_log(path: Path, limit: int) -> bool:
    if not path.exists():
        return False
    for root, _, files in os.walk(path):
        for name in files:
            if not (name.endswith(".log") or name == "logfile.txt"):
                continue
            try:
                if (Path(root) / name).stat().st_size > limit:
                    return True
            except OSError:
                pass
    return False


def _process_tree_rss_kb(root_pid: int) -> int:
    """Return Linux RSS for root_pid and descendants; zero on other systems."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0
    parents: dict[int, int] = {}
    rss: dict[int, int] = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / "status").read_text(encoding="utf-8", errors="replace")
            ppid = re.search(r"^PPid:\s+(\d+)", text, re.MULTILINE)
            vmrss = re.search(r"^VmRSS:\s+(\d+)\s+kB", text, re.MULTILINE)
            parents[int(entry.name)] = int(ppid.group(1)) if ppid else 0
            rss[int(entry.name)] = int(vmrss.group(1)) if vmrss else 0
        except (OSError, ValueError):
            continue
    family = {root_pid}
    changed = True
    while changed:
        before = len(family)
        family.update(pid for pid, ppid in parents.items() if ppid in family)
        changed = len(family) != before
    return sum(rss.get(pid, 0) for pid in family)


def run_timed(
    argv: list[str],
    cwd: Path,
    log_prefix: Path,
    *,
    timeout_seconds: float | None = None,
    monitor_dir: Path | None = None,
    max_dir_bytes: int | None = None,
    max_log_bytes: int | None = None,
    max_memory_bytes: int | None = None,
) -> dict[str, Any]:
    """Run one stage in its own process group with bounded resources."""
    start = time.perf_counter()
    log_prefix.parent.mkdir(parents=True, exist_ok=True)
    time_file = log_prefix.with_suffix(log_prefix.suffix + ".time.txt")
    gnu_time = Path("/usr/bin/time")
    if gnu_time.exists() and os.access(gnu_time, os.X_OK):
        cmd = [str(gnu_time), "-v", "-o", str(time_file), *argv]
    else:
        cmd = argv
    stop_reason = None
    peak_tree_rss_kb = 0
    last_probe = 0.0
    with log_prefix.open("w", encoding="utf-8", errors="replace") as output:
        proc = subprocess.Popen(
            cmd, cwd=cwd, text=True, stdout=output, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        while proc.poll() is None:
            elapsed = time.perf_counter() - start
            if timeout_seconds is not None and elapsed >= timeout_seconds:
                stop_reason = "TIMEOUT"
            if elapsed - last_probe >= 1.0:
                last_probe = elapsed
                if max_log_bytes is not None:
                    try:
                        if log_prefix.stat().st_size > max_log_bytes:
                            stop_reason = "LOG_LIMIT"
                    except OSError:
                        pass
                    if monitor_dir is not None and _has_oversized_log(
                        monitor_dir, max_log_bytes,
                    ):
                        stop_reason = "LOG_LIMIT"
                if monitor_dir is not None and max_dir_bytes is not None:
                    if _directory_size(monitor_dir) > max_dir_bytes:
                        stop_reason = "WORKDIR_LIMIT"
                if max_memory_bytes is not None:
                    tree_rss = _process_tree_rss_kb(proc.pid)
                    peak_tree_rss_kb = max(peak_tree_rss_kb, tree_rss)
                    if tree_rss * 1024 > max_memory_bytes:
                        stop_reason = "MEMORY_LIMIT"
            if stop_reason:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                break
            time.sleep(0.2)
        returncode = proc.wait()
    elapsed = time.perf_counter() - start
    max_rss_kb = None
    if time_file.exists():
        text = time_file.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", text)
        if m:
            max_rss_kb = int(m.group(1))
    peak_tree_rss_kb = max(peak_tree_rss_kb, max_rss_kb or 0)
    try:
        with log_prefix.open("rb") as stream:
            stream.seek(max(0, log_prefix.stat().st_size - 65536))
            tail_text = stream.read().decode("utf-8", errors="replace")
    except OSError:
        tail_text = ""
    return {
        "argv": argv,
        "returncode": returncode,
        "wall_seconds": round(elapsed, 6),
        "max_rss_kb": peak_tree_rss_kb or None,
        "output_log": str(log_prefix),
        "output_tail": "\n".join(tail_text.splitlines()[-25:]),
        "stop_reason": stop_reason,
        "timed_out": stop_reason == "TIMEOUT",
    }


def tool_version(executable: str, args: list[str], cwd: Path) -> dict[str, Any]:
    path = shutil.which(executable)
    if not path:
        return {"path": None, "version": None}
    try:
        p = subprocess.run([path, *args], cwd=cwd, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
        lines = [x.strip() for x in p.stdout.splitlines() if x.strip()]
        real = Path(os.path.realpath(path))
        return {
            "path": str(real),
            "binary_sha256": sha256_file(real) if real.is_file() else None,
            "version": " | ".join(lines[:3]) or f"rc={p.returncode}",
        }
    except Exception as exc:
        return {"path": os.path.realpath(path), "version": f"unavailable: {type(exc).__name__}: {exc}"}


def collect_toolchain(cwd: Path) -> dict[str, Any]:
    # EQY honors YOSYS/ABC environment overrides; fingerprint the binaries it will use.
    yosys_exe = os.getenv("YOSYS", "yosys")
    abc_exe = os.getenv("ABC", "yosys-abc")
    return {
        "eqy": tool_version("eqy", ["--version"], cwd),
        "yosys": tool_version(yosys_exe, ["-V"], cwd),
        "sby": tool_version("sby", ["--version"], cwd),
        "yosys_abc": tool_version(abc_exe, ["-c", "version"], cwd),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
    }


def require_tools(include_eqy: bool = True) -> None:
    required = [os.getenv("YOSYS", "yosys")]
    if include_eqy:
        required += ["eqy", "sby", os.getenv("ABC", "yosys-abc")]
    missing = [x for x in required if shutil.which(x) is None]
    if missing:
        raise RuntimeError(
            "缺少必要工具：" + ", ".join(missing) +
            "。请在安装了匹配版本 Yosys/EQY/SBY/ABC 的 OSS CAD Suite 环境中执行。"
        )


def generate_json(
    rtl: Path,
    out_json: Path,
    top: str,
    cwd: Path,
    log_path: Path,
    out_rtlil: Path | None = None,
    resource_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    script = (
        f"{yosys_read_command(rtl)}; "
        f"hierarchy -top {top}; proc; opt; "
        f"write_json {yosys_quote(out_json)}"
        + (f"; write_rtlil {yosys_quote(out_rtlil)}" if out_rtlil else "")
    )
    result = run_timed(
        [os.getenv("YOSYS", "yosys"), "-Q", "-p", script], cwd, log_path,
        **(resource_options or {}),
    )
    if (result["returncode"] != 0 or not out_json.exists() or
            (out_rtlil is not None and not out_rtlil.exists())):
        raise RuntimeError(f"Yosys JSON 导出失败：{rtl}\n{result['output_tail']}")
    return result


def _is_const(bit: Any) -> bool:
    return isinstance(bit, str) and bit in {"0", "1", "x", "z"}


class YosysJsonDesign:
    """Small single-top-module combinational dependency/signature analyser."""
    def __init__(self, data: dict[str, Any], top: str):
        modules = data.get("modules", {})
        if top not in modules:
            raise ValueError(f"JSON 中不存在 top module {top!r}")
        self.module = modules[top]
        self.module_types = set(modules)
        self.cells = self.module.get("cells", {})
        self.netnames = self.module.get("netnames", {})
        self.ports = self.module.get("ports", {})
        self.aliases: dict[Any, set[str]] = defaultdict(set)
        self.input_bits: dict[Any, set[str]] = defaultdict(set)
        self.drivers: dict[Any, list[tuple[str, str, int]]] = defaultdict(list)
        self.graph: dict[str, set[str]] = defaultdict(set)
        self._cell_sig_cache: dict[str, str] = {}
        self._bit_sig_cache: dict[Any, str] = {}
        self.cycle_seen = False

        for name, net in self.netnames.items():
            if name.startswith("$"):
                continue
            for bit in net.get("bits", []):
                if not _is_const(bit):
                    self.aliases[bit].add(name)
        for name, port in self.ports.items():
            bits = port.get("bits", [])
            for index, bit in enumerate(bits):
                if not _is_const(bit):
                    self.aliases[bit].add(name)
                    if port.get("direction") == "input":
                        # A packed port is one EQY ID but its individual bits
                        # must remain distinct in structural signatures.
                        label = name if len(bits) == 1 else f"{name}[{index}]"
                        self.input_bits[bit].add(label)

        for cell_name, cell in self.cells.items():
            cell_type = str(cell.get("type", ""))
            lowered_type = cell_type.lower()
            dirs = cell.get("port_directions", {})
            # Unknown non-internal cell types may be black boxes / library cells.
            # Their behavior is not modeled by this lightweight structural checker.
            if cell_type not in self.module_types and not cell_type.startswith("$"):
                self.cycle_seen = True
            if (cell_type in self.module_types or
                    lowered_type in {"$ff", "$sr"} or
                    any(token in lowered_type for token in ("dff", "latch", "mem")) or
                    any(port.lower() in {"clk", "clock", "arst", "srst"} for port in dirs)):
                self.cycle_seen = True
            if any(direction == "inout" for direction in dirs.values()):
                self.cycle_seen = True
            conns = cell.get("connections", {})
            for port_name, bits in conns.items():
                direction = dirs.get(port_name)
                if direction == "output":
                    for idx, bit in enumerate(bits):
                        if not _is_const(bit):
                            self.drivers[bit].append((cell_name, port_name, idx))
            in_aliases = set()
            out_aliases = set()
            for port_name, bits in conns.items():
                direction = dirs.get(port_name)
                target = in_aliases if direction == "input" else out_aliases if direction == "output" else None
                if target is not None:
                    for bit in bits:
                        target.update(self.aliases.get(bit, set()))
            for src in in_aliases:
                for dst in out_aliases:
                    self.graph[src].add(dst)

    def cell_signature(self, cell_name: str, stack: set[str]) -> str:
        return self._structural_signature("cell", cell_name, stack)

    def bit_signature(self, bit: Any, stack: set[str] | None = None) -> str:
        return self._structural_signature("bit", bit, stack)

    def _structural_signature(
        self, kind: str, node: Any, stack: set[str] | None = None,
    ) -> str:
        # 用显式任务栈执行后序 DFS：先处理输入，再计算单元哈希。
        # 电路深度只影响堆内存，不再消耗 Python 递归调用栈。
        tasks = [(kind, node)]
        values: list[str] = []
        # active 仅记录当前 DFS 路径；共享上游由缓存处理，不误判为环。
        # 复制调用者集合一次，避免旧算法在每层复制整条路径。
        active = set() if stack is None else set(stack)
        while tasks:
            action, item = tasks.pop()
            if action == "bit":
                bit = item
                if _is_const(bit):
                    values.append(f"CONST:{bit}")
                    continue
                if bit in self._bit_sig_cache:
                    values.append(self._bit_sig_cache[bit])
                    continue
                in_ports = sorted(self.input_bits.get(bit, set()))
                drivers = self.drivers.get(bit, [])
                if in_ports:
                    sig = "INPUT:" + ",".join(in_ports)
                elif len(drivers) != 1:
                    # 保留不完整分析标记，禁止结构分析直接判定 PASS。
                    self.cycle_seen = True
                    sig = "UNDRIVEN_OR_MULTIDRIVER:" + ",".join(
                        sorted(self.aliases.get(bit, set()))
                    )
                else:
                    cell_name, port_name, bit_idx = drivers[0]
                    tasks.append(("finish_bit", (bit, port_name, bit_idx)))
                    tasks.append(("cell", cell_name))
                    continue
                self._bit_sig_cache[bit] = sig
                values.append(sig)
            elif action == "cell":
                cell_name = item
                if cell_name in self._cell_sig_cache:
                    values.append(self._cell_sig_cache[cell_name])
                    continue
                if cell_name in active:
                    self.cycle_seen = True
                    values.append("CYCLE")
                    continue
                active.add(cell_name)
                cell = self.cells[cell_name]
                dirs = cell.get("port_directions", {})
                conns = cell.get("connections", {})
                ports = [(p, conns[p]) for p in sorted(conns)
                         if dirs.get(p) == "input"]
                tasks.append(("finish_cell", (cell_name, ports, len(values))))
                # LIFO 逆序入栈，保持旧实现的端口、位遍历顺序和哈希格式。
                for _, bits in reversed(ports):
                    for bit in reversed(bits):
                        tasks.append(("bit", bit))
            elif action == "finish_bit":
                bit, port_name, bit_idx = item
                sig = f"DRIVER:{values.pop()}:{port_name}:{bit_idx}"
                self._bit_sig_cache[bit] = sig
                values.append(sig)
            else:  # finish_cell：所有输入签名已按原顺序生成。
                cell_name, ports, start = item
                inputs = {}
                offset = start
                for pname, bits in ports:
                    inputs[pname] = values[offset:offset + len(bits)]
                    offset += len(bits)
                del values[start:]
                cell = self.cells[cell_name]
                payload = {
                    "type": cell.get("type"),
                    "parameters": cell.get("parameters", {}),
                    "inputs": inputs,
                }
                sig = sha256_bytes(canonical_json(payload))
                self._cell_sig_cache[cell_name] = sig
                active.remove(cell_name)
                values.append(sig)
        return values[0]

    def net_signatures(self) -> dict[str, str]:
        result = {}
        for name, net in self.netnames.items():
            if name.startswith("$"):
                continue
            bits = [self.bit_signature(b) for b in net.get("bits", [])]
            result[name] = sha256_bytes(canonical_json(bits))
        for name, port in self.ports.items():
            if name not in result:
                bits = [self.bit_signature(b) for b in port.get("bits", [])]
                result[name] = sha256_bytes(canonical_json(bits))
        return result

    def local_net_signatures(self) -> dict[str, str]:
        """Signature of the immediate driver only; excludes recursive upstream logic."""
        result = {}
        for name, net in self.netnames.items():
            if name.startswith("$"):
                continue
            pieces = []
            for bit in net.get("bits", []):
                if _is_const(bit):
                    pieces.append(f"CONST:{bit}")
                    continue
                if bit in self.input_bits:
                    pieces.append("INPUT:" + ",".join(sorted(self.input_bits[bit])))
                    continue
                drivers = self.drivers.get(bit, [])
                if len(drivers) != 1:
                    pieces.append("NO_UNIQUE_DRIVER")
                    continue
                cell_name, port_name, bit_idx = drivers[0]
                cell = self.cells[cell_name]
                dirs, conns = cell.get("port_directions", {}), cell.get("connections", {})
                input_names = {}
                for pname, bits in conns.items():
                    if dirs.get(pname) == "input":
                        input_names[pname] = [
                            ("CONST", b) if _is_const(b) else
                            ("INPUT", sorted(self.input_bits[b])) if b in self.input_bits else
                            ("NET", sorted(self.aliases.get(b, set())))
                            for b in bits
                        ]
                pieces.append({
                    "type": cell.get("type"),
                    "parameters": cell.get("parameters", {}),
                    "input_names": input_names,
                    "output_port": port_name,
                    "output_bit": bit_idx,
                })
            result[name] = sha256_bytes(canonical_json(pieces))
        return result


def select_auto_internal_matches(
    gold: YosysJsonDesign,
    gate: YosysJsonDesign,
    gold_recursive: dict[str, str],
    gate_recursive: dict[str, str],
    gold_local: dict[str, str],
    gate_local: dict[str, str],
    affected: set[str],
    union_graph: dict[str, set[str]],
    analysis_complete: bool,
    entity_limit: int,
) -> dict[str, Any]:
    """Choose a bounded set of conservative internal EQY cutpoints.

    The limit counts estimated EQY matched IDs (one per logical net while
    ``splitnets`` remains disabled). Automatic cutpoints are disabled when the
    lightweight dependency analysis is incomplete; explicit ``--match-net``
    entries remain available to callers in that case.
    """
    if not 0 <= entity_limit <= MAX_AUTO_MATCH_LIMIT:
        raise ValueError(
            f"auto internal match limit must be between 0 and {MAX_AUTO_MATCH_LIMIT}"
        )

    disabled_reason = None
    if entity_limit == 0:
        disabled_reason = "disabled_by_limit"
    elif not analysis_complete:
        disabled_reason = "dependency_analysis_incomplete"

    base_result = {
        "enabled": disabled_reason is None,
        "entity_limit": entity_limit,
        "raw_candidate_net_count": 0,
        "candidate_net_count": 0,
        "candidate_entity_count": 0,
        "selected_net_count": 0,
        "selected_entity_count": 0,
        "selected_boundary_net_count": 0,
        "selected_boundary_nets": [],
        "selected_nets": [],
        "selected_patterns": [],
        "truncated": False,
        "disabled_reason": disabled_reason,
        "policy": (
            "same-name/same-width, unique-driver, local-and-recursive-structure-"
            "identical, outside-impact-cone; boundary-first topology-spread sampling"
        ),
    }
    if disabled_reason is not None:
        return base_result

    gold_port_bits = {
        bit for port in gold.ports.values() for bit in port.get("bits", [])
        if not _is_const(bit)
    }
    gate_port_bits = {
        bit for port in gate.ports.values() for bit in port.get("bits", [])
        if not _is_const(bit)
    }
    port_names = set(gold.ports) | set(gate.ports)

    alias_groups: dict[tuple[tuple[Any, ...], tuple[Any, ...]], list[str]] = defaultdict(list)
    common_names = set(gold.netnames) & set(gate.netnames)
    for name in sorted(common_names, key=_natural_key):
        if name.startswith("$") or name in port_names or name in affected:
            continue
        gold_bits = gold.netnames[name].get("bits", [])
        gate_bits = gate.netnames[name].get("bits", [])
        if not gold_bits or len(gold_bits) != len(gate_bits):
            continue
        if any(_is_const(bit) for bit in [*gold_bits, *gate_bits]):
            continue
        # Do not create a second cutpoint for an alias of an already matched
        # top-level port.
        if (any(bit in gold_port_bits for bit in gold_bits) or
                any(bit in gate_port_bits for bit in gate_bits)):
            continue
        if (gold_recursive.get(name) != gate_recursive.get(name) or
                gold_local.get(name) != gate_local.get(name)):
            continue
        if (any(bit in gold.input_bits or len(gold.drivers.get(bit, [])) != 1
                for bit in gold_bits) or
                any(bit in gate.input_bits or len(gate.drivers.get(bit, [])) != 1
                    for bit in gate_bits)):
            continue
        alias_key = (
            tuple(gold_bits),
            tuple(gate_bits),
        )
        alias_groups[alias_key].append(name)

    raw_candidate_count = sum(len(names) for names in alias_groups.values())

    candidate_names = {
        name for names in alias_groups.values() for name in names
    }

    def nearest_stable_predecessors(design: YosysJsonDesign) -> set[str]:
        """Find nearest candidate aliases upstream of affected named nets.

        Walking through each bit's existing driver avoids materialising a
        second bit-level graph and still crosses unnamed Yosys temporary nets
        (for example the output of a ``$not`` cell).
        """
        start_bits = set()
        for name in affected:
            obj = design.netnames.get(name) or design.ports.get(name)
            if obj:
                start_bits.update(
                    bit for bit in obj.get("bits", []) if not _is_const(bit)
                )
        found: set[str] = set()
        seen = set(start_bits)
        pending = deque(start_bits)
        while pending:
            bit = pending.popleft()
            for cell_name, _, _ in design.drivers.get(bit, []):
                cell = design.cells[cell_name]
                directions = cell.get("port_directions", {})
                for port_name, input_bits in cell.get("connections", {}).items():
                    if directions.get(port_name) != "input":
                        continue
                    for input_bit in input_bits:
                        if _is_const(input_bit):
                            continue
                        aliases = design.aliases.get(input_bit, set()) & candidate_names
                        if aliases:
                            found.update(aliases)
                        elif input_bit not in seen:
                            seen.add(input_bit)
                            pending.append(input_bit)
        return found

    boundary_names = (
        nearest_stable_predecessors(gold) |
        nearest_stable_predecessors(gate)
    )

    # Shortest forward distance from an input is a stable, linear-time proxy
    # for topological depth and also works conservatively if aliases introduce
    # harmless graph cycles.
    roots = sorted({
        name for design in (gold, gate)
        for name, port in design.ports.items()
        if port.get("direction") == "input"
    }, key=_natural_key)
    depth: dict[str, int] = {name: 0 for name in roots}
    queue = deque(roots)
    while queue:
        src = queue.popleft()
        next_depth = depth[src] + 1
        for dst in sorted(union_graph.get(src, set()), key=_natural_key):
            if dst not in depth:
                depth[dst] = next_depth
                queue.append(dst)
    unreachable_depth = max(depth.values(), default=0) + 1

    candidates: list[dict[str, Any]] = []
    for names in alias_groups.values():
        # Prefer a concise stable name when several netnames alias the same
        # Gold/Gate bit pair.
        name = min(names, key=lambda item: (len(item), _natural_key(item)))
        successors = union_graph.get(name, set())
        candidates.append({
            "name": name,
            "pattern": eqy_net_pattern(
                name, len(gold.netnames[name].get("bits", [])),
            ),
            "depth": depth.get(name, unreachable_depth),
            "fanout": len(successors),
            "boundary": bool(set(names) & boundary_names) or bool(successors & affected),
        })

    boundary = [item for item in candidates if item["boundary"]]
    remainder = [item for item in candidates if not item["boundary"]]

    selected = []
    remaining = entity_limit
    for group in (boundary, remainder):
        for item in _spread_order(group):
            selected.append(item)
            remaining -= 1
            if remaining == 0:
                break
        if remaining == 0:
            break

    selected = sorted(selected, key=lambda item: _natural_key(item["name"]))
    selected_entities = len(selected)
    candidate_entities = len(candidates)
    base_result.update({
        "raw_candidate_net_count": raw_candidate_count,
        "candidate_net_count": len(candidates),
        "candidate_entity_count": candidate_entities,
        "selected_net_count": len(selected),
        "selected_entity_count": selected_entities,
        "selected_boundary_net_count": sum(item["boundary"] for item in selected),
        "selected_boundary_nets": [
            item["name"] for item in selected if item["boundary"]
        ],
        "selected_nets": [item["name"] for item in selected],
        "selected_patterns": [item["pattern"] for item in selected],
        "truncated": selected_entities < candidate_entities,
    })
    return base_result


def dependency_report(
    gold_json: Path,
    gate_json: Path,
    top: str,
    auto_match_limit: int = DEFAULT_AUTO_MATCH_LIMIT,
) -> dict[str, Any]:
    gold = YosysJsonDesign(json.loads(gold_json.read_text()), top)
    gate = YosysJsonDesign(json.loads(gate_json.read_text()), top)
    # Compute recursive signatures one design at a time and release each large
    # per-cell/per-bit cache before building the other side.
    gs = gold.net_signatures()
    gold._cell_sig_cache.clear()
    gold._bit_sig_cache.clear()
    ts = gate.net_signatures()
    gate._cell_sig_cache.clear()
    gate._bit_sig_cache.clear()
    gl, tl = gold.local_net_signatures(), gate.local_net_signatures()
    all_names = set(gs) | set(ts)
    recursive_changed = sorted(n for n in all_names if gs.get(n) != ts.get(n))
    direct_changed = sorted(n for n in (set(gl) | set(tl)) if gl.get(n) != tl.get(n))
    seeds = direct_changed or recursive_changed
    union_graph = gold.graph
    for src, dsts in gate.graph.items():
        union_graph[src].update(dsts)
    gate.graph.clear()
    affected = set(seeds)
    q = deque(seeds)
    while q:
        src = q.popleft()
        for dst in union_graph.get(src, set()):
            if dst not in affected:
                affected.add(dst)
                q.append(dst)
    incomplete = gold.cycle_seen or gate.cycle_seen
    if incomplete:
        # Do not claim a precise cone when the simple combinational analyser sees cycles.
        affected = all_names
    shared_port_nets = sorted(
        name for name in (set(gold.ports) & set(gate.ports))
        if gold.ports[name].get("direction") == gate.ports[name].get("direction")
        and len(gold.ports[name].get("bits", [])) == len(gate.ports[name].get("bits", []))
    )
    shared_input_nets = [
        name for name in shared_port_nets
        if gold.ports[name].get("direction") == "input"
    ]
    shared_output_nets = [
        name for name in shared_port_nets
        if gold.ports[name].get("direction") == "output"
    ]
    shared_input_patterns = [
        eqy_net_pattern(name, len(gold.ports[name].get("bits", [])))
        for name in shared_input_nets
    ]

    def cross_role_alias_groups(design: YosysJsonDesign) -> list[dict[str, Any]]:
        by_bit: dict[Any, list[dict[str, str]]] = defaultdict(list)
        for name, port in design.ports.items():
            direction = str(port.get("direction", "unknown"))
            for bit in port.get("bits", []):
                if not _is_const(bit):
                    by_bit[bit].append({"name": name, "direction": direction})
        groups = []
        for bit, entries in by_bit.items():
            directions = {entry["direction"] for entry in entries}
            if "input" in directions and directions & {"output", "inout"}:
                groups.append({"bit": bit, "ports": entries})
        return groups

    gold_aliases = cross_role_alias_groups(gold)
    gate_aliases = cross_role_alias_groups(gate)
    output_port_names = sorted({
        name for design in (gold, gate) for name, port in design.ports.items()
        if port.get("direction") in {"output", "inout"}
    })
    output_alias_net_set = set()
    for design in (gold, gate):
        output_bits = {
            bit for port in design.ports.values()
            if port.get("direction") in {"output", "inout"}
            for bit in port.get("bits", []) if not _is_const(bit)
        }
        output_alias_net_set.update(
            name for name, net in design.netnames.items()
            if any(bit in output_bits for bit in net.get("bits", []) if not _is_const(bit))
        )
    output_alias_nets = sorted(output_alias_net_set)
    unsafe_alias_names = sorted({
        entry["name"] for group in [*gold_aliases, *gate_aliases]
        for entry in group["ports"]
    })
    auto_internal_match = select_auto_internal_matches(
        gold, gate, gs, ts, gl, tl, affected, union_graph,
        analysis_complete=not incomplete,
        entity_limit=auto_match_limit,
    )
    return {
        "analysis_scope": "single-module named-net structural dependency analysis",
        "complete": not incomplete,
        "shared_port_nets": shared_port_nets,
        "shared_port_match_patterns": shared_input_patterns,
        "shared_port_entity_count": len(shared_port_nets),
        "shared_input_nets": shared_input_nets,
        "shared_input_match_patterns": shared_input_patterns,
        "shared_input_entity_count": len(shared_input_nets),
        "shared_output_nets": shared_output_nets,
        "shared_output_entity_count": len(shared_output_nets),
        "shared_output_bit_count": sum(
            len(gold.ports[name].get("bits", [])) for name in shared_output_nets
        ),
        "output_port_names": output_port_names,
        "output_alias_nets": output_alias_nets,
        "cross_role_alias_groups": {"gold": gold_aliases, "gate": gate_aliases},
        "unsafe_alias_names": unsafe_alias_names,
        "unsafe_cutpoint_names": sorted(set(
            output_port_names + output_alias_nets + unsafe_alias_names
        )),
        "partition_safe": not gold_aliases and not gate_aliases,
        "design_stats": {
            "gold_cells": len(gold.cells),
            "gate_cells": len(gate.cells),
            "gold_named_nets": len(gold.netnames),
            "gate_named_nets": len(gate.netnames),
        },
        "auto_internal_match": auto_internal_match,
        "direct_changed_nets": direct_changed,
        "recursive_changed_nets": recursive_changed,
        "affected_nets": sorted(affected),
        "warning": (
            "Detected sequential/cyclic or ambiguous driver structure; affected set widened to all named nets."
            if incomplete else
            "Only complete, structurally identical partitions outside this impact cone may be directly marked PASS; uncertain partitions are sent to EQY."
        ),
    }


def resolve_match_rules(
    dependency: dict[str, Any],
    explicit_match_nets: list[str] | None = None,
) -> dict[str, list[str]]:
    """Resolve primary-input and internal cutpoints; outputs are never PIs."""
    shared_inputs = dependency.get("shared_input_nets", [])
    if not shared_inputs:
        raise ValueError(
            "Gold/Gate 没有可兼容的同名顶层输入，拒绝回退到 EQY gold-match *"
        )
    auto_match = dependency.get("auto_internal_match", {})
    auto_names = auto_match.get("selected_nets", [])
    auto_patterns = auto_match.get("selected_patterns", [])
    explicit = list(dict.fromkeys(explicit_match_nets or []))
    forbidden = set(dependency.get("unsafe_cutpoint_names", []))
    invalid = [name for name in explicit if name in forbidden]
    if invalid:
        raise ValueError(
            "--match-net 不能指向顶层输出或跨端口角色 alias：" +
            ", ".join(repr(name) for name in invalid)
        )
    names = list(dict.fromkeys([*shared_inputs, *auto_names, *explicit]))
    patterns = list(dict.fromkeys([
        *dependency.get("shared_input_match_patterns", []),
        *auto_patterns,
        *[eqy_exact_pattern(name) for name in explicit],
    ]))
    if not patterns:
        raise ValueError("EQY match rule list must not be empty")
    return {"names": names, "patterns": patterns, "explicit": explicit}


def estimate_eqy_artifact_bytes(dependency: dict[str, Any]) -> int:
    """Conservative pre-setup upper bound used only as a routing guard."""
    stats = dependency.get("design_stats", {})
    cell_count = max(stats.get("gold_cells", 0), stats.get("gate_cells", 0))
    cutpoints = dependency.get("auto_internal_match", {}).get(
        "selected_entity_count", 0,
    )
    output_bits = dependency.get("shared_output_bit_count", 0)
    return int(cell_count * (cutpoints + output_bits + 1) * 1024)



def parse_partition_list(path: Path) -> list[dict[str, str]]:
    """Parse EQY partition.list conservatively.

    Current EQY formats start each record with module and partition name. Keep
    the complete line because it also carries primary input/output information.
    """
    partitions = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split()
        if len(fields) < 2:
            raise ValueError(f"无法解析 partition.list 行：{raw!r}")
        partitions.append({"module": fields[0], "name": fields[1], "raw": line})
    if not partitions:
        raise ValueError("partition.list 中没有解析到分区")
    return partitions


def classify_partitions(
    partitions: list[dict[str, str]],
    dependency: dict[str, Any],
    gold_json: Path,
    gate_json: Path,
    top: str,
    partition_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Classify only provably identical combinational partitions as direct PASS.

    A direct PASS requires:
      * the dependency analysis is complete (no sequential/cyclic/ambiguous graph);
      * a partition can be mapped to a named net in both designs;
      * that net is outside the union impact cone; and
      * recursive structural signatures match exactly.

    Anything uncertain is sent to formal verification. This is deliberately
    conservative: structural hashing can miss equivalence, but must not guess it.
    """
    gold = YosysJsonDesign(json.loads(gold_json.read_text()), top)
    gate = YosysJsonDesign(json.loads(gate_json.read_text()), top)
    gold_sigs = gold.net_signatures()
    gate_sigs = gate.net_signatures()
    affected = set(dependency.get("affected_nets", []))
    analysis_complete = bool(dependency.get("complete", False))
    rows: list[dict[str, Any]] = []
    formal_names: list[str] = []

    # If either parser discovers ambiguity not reflected in the report, fail closed.
    analysis_complete = analysis_complete and not gold.cycle_seen and not gate.cycle_seen

    for item in partitions:
        pname = item["name"]
        # 优先使用 EQY 原生输出元数据，保留 f[100] 等转义标识符。
        # 一个分区可能包含多个输出，必须全部检查，不能只匹配第一个。
        metadata_path = partition_dir / f"{pname}.json" if partition_dir else None
        if metadata_path is not None:
            try:
                metadata = json.loads(metadata_path.read_text())
                outputs = metadata["partition"]["outbits"]
                mapped_nets = sorted(outputs) if isinstance(outputs, dict) else []
            except (OSError, ValueError, KeyError, TypeError):
                mapped_nets = []  # 元数据缺失或异常时保守转交正式证明。
        else:
            # 兼容仅有 partition.list 的调用：去除最后一个位选择，
            # f[100][0] -> f[100]，不把标识符内的 [100] 去掉。
            tail = item.get("raw", "").partition(":")[2].split()
            mapped_nets = [re.sub(r"\[\d+\]$", "", token) for token in tail]
            if not mapped_nets:
                prefix = item["module"] + "."
                mapped_nets = [pname.removeprefix(prefix)]
        mapping_complete = bool(mapped_nets) and all(
            net in gold_sigs and net in gate_sigs for net in mapped_nets
        )
        matched = mapped_nets[0] if mapping_complete and len(mapped_nets) == 1 else None
        reason = None
        direct_pass = False

        if not analysis_complete:
            reason = "依赖分析不完整（存在时序/循环/多驱动或歧义结构）"
        elif not mapping_complete:
            reason = "无法将 EQY 分区可靠映射到 Gold/Gate 的同名网络"
        elif any(net in affected for net in mapped_nets):
            reason = "分区输出网络位于修改影响范围内"
        elif any(gold_sigs[net] != gate_sigs[net] for net in mapped_nets):
            reason = "分区输出网络的递归结构指纹不同"
        else:
            direct_pass = True
            reason = "全部分区输出网络位于影响范围外，且 Gold/Gate 递归结构指纹完全一致"

        row = {
            "partition": pname,
            "module": item["module"],
            "mapped_net": matched,
            "mapped_nets": mapped_nets if mapping_complete else [],
            "status": "PASS" if direct_pass else "PENDING",
            "verification_method": "structural_identity" if direct_pass else "EQY",
            "reason": reason,
            "raw_partition_record": item.get("raw"),
        }
        rows.append(row)
        if not direct_pass:
            formal_names.append(pname)

    return rows, formal_names


def write_eqy_config(
    path: Path,
    gold: Path,
    gate: Path,
    top: str,
    joins: list[str] | None = None,
    match_nets: list[str] | None = None,
    match_patterns: list[str] | None = None,
    depth: int = 10,
    engine: str = "abc pdr",
) -> None:
    """Generate the one setup config; selected targets are run from strategies.mk."""

    content = [
        "[options]",
        "splitnets off",
        "",
        "[gold]",
        yosys_read_command(gold),
        f"prep -top {top}",
        "",
        "[gate]",
        yosys_read_command(gate),
        f"prep -top {top}",
        "",
    ]

    resolved_joins = list(dict.fromkeys(joins or []))
    for pattern in resolved_joins:
        if not pattern or any(char.isspace() for char in pattern):
            raise ValueError(f"EQY join pattern must be one non-empty token: {pattern!r}")

    # Never let EQY silently fall back to `gold-match *` in the normal flow.
    # Matching only compatible ports, bounded automatic internal cutpoints,
    # and explicit cutpoints keeps fragment discovery bounded rather than
    # proportional to every named net.
    # A join operates on matched entities, so explicit join patterns are also
    # emitted as match rules before the collect section.
    if match_nets is not None or match_patterns is not None:
        resolved_matches = sorted(dict.fromkeys(match_nets or []))
        resolved_patterns = list(dict.fromkeys(match_patterns or []))
        for pattern in resolved_patterns:
            if not pattern or any(char.isspace() for char in pattern):
                raise ValueError(
                    f"EQY match pattern must be one non-empty token: {pattern!r}"
                )
        resolved_patterns = [
            *[eqy_exact_pattern(name) for name in resolved_matches],
            *resolved_patterns,
            *resolved_joins,
        ]
        resolved_patterns = list(dict.fromkeys(resolved_patterns))
        if not resolved_patterns:
            raise ValueError("EQY match rule list must not be empty")
        content.extend([
            "[match *]",
            "nodefault",
            *[f"gold-match {pattern}" for pattern in resolved_patterns],
            "",
        ])

    # Collection rules are design-specific and therefore only come from the
    # caller/CLI. There are deliberately no example-name defaults here.
    if resolved_joins:
        content.extend([
            "[collect *]",
            *[f"join {name}" for name in resolved_joins],
            "",
        ])

    content.extend([
        "[strategy prove]",
        "apply *",
        "use sby",
        f"depth {depth}",
        f"engine {engine}",
        "",
    ])

    path.write_text(
        "\n".join(content) + "\n",
        encoding="utf-8",
    )


def run_eqy_setup(
    config: Path,
    workdir: Path,
    cwd: Path,
    log: Path,
    resource_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = run_timed(
        ["eqy", "-m", "-d", str(workdir), str(config)], cwd, log,
        **(resource_options or {}),
    )
    if result["returncode"] != 0 and not result.get("stop_reason"):
        raise RuntimeError(f"EQY setup-only 阶段失败：\n{result['output_tail']}")
    if not (workdir / "partition.list").is_file() and not result.get("stop_reason"):
        raise RuntimeError("EQY setup 未生成 partition.list")
    return result


def validate_expected_matches(
    matched_ids_path: Path,
    module: str,
    expected_same_name_ids: list[str],
) -> dict[str, Any]:
    """Fail if EQY preprocessing dropped an expected exact same-name match."""
    lines = {
        line.strip()
        for line in matched_ids_path.read_text(
            encoding="utf-8", errors="replace",
        ).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    expected = list(dict.fromkeys(expected_same_name_ids))
    missing = [
        name for name in expected
        if f"{module} {name} {name}" not in lines
    ]
    if missing:
        preview = ", ".join(repr(name) for name in missing[:20])
        suffix = " ..." if len(missing) > 20 else ""
        raise RuntimeError(
            "EQY preprocessing did not materialize expected exact matches: "
            f"{preview}{suffix} (missing={len(missing)})"
        )
    return {
        "actual_row_count": len(lines),
        "expected_exact_count": len(expected),
        "missing_exact_count": 0,
    }


def audit_partition_inputs(
    partition_dir: Path,
    allowed_names: set[str],
    output_names: set[str],
) -> dict[str, Any]:
    """Reject free top outputs, undeclared cutpoints, and malformed metadata."""
    issues = []
    checked = 0
    for path in sorted(partition_dir.glob("*.json")):
        checked += 1
        try:
            inbits = json.loads(path.read_text())["partition"]["inbits"]
            if not isinstance(inbits, dict):
                raise TypeError("partition.inbits is not an object")
            names = set(inbits)
            output_inputs = sorted(names & output_names)
            unexpected = sorted(names - allowed_names - output_names)
            if output_inputs or unexpected:
                issues.append({
                    "partition": path.stem,
                    "output_inputs": output_inputs,
                    "unexpected_inputs": unexpected,
                    "malformed": False,
                })
        except (OSError, ValueError, KeyError, TypeError) as exc:
            issues.append({
                "partition": path.stem,
                "output_inputs": [],
                "unexpected_inputs": [],
                "malformed": True,
                "error": f"{type(exc).__name__}: {exc}",
            })
    if checked == 0:
        issues.append({
            "partition": None,
            "output_inputs": [],
            "unexpected_inputs": [],
            "malformed": True,
            "error": "no partition metadata found",
        })
    return {
        "safe": not issues,
        "checked_partition_count": checked,
        "issue_count": len(issues),
        "issues": issues,
    }


def _combined_log(*paths: Path) -> str:
    chunks = []
    for path in paths:
        try:
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return "\n".join(chunks)


def _classify_miter_result(
    stage: dict[str, Any], yosys_log: Path, stdout_log: Path, counterexample: Path,
) -> str:
    text = _combined_log(yosys_log, stdout_log)
    if stage.get("stop_reason") == "TIMEOUT" or "proof did time out" in text or "TIMEOUT!" in text:
        return "TIMEOUT"
    if (stage["returncode"] == 0 and "DIRECT_RESULT=equivalent" in text and
            "SAT proof finished - no model found: SUCCESS!" in text):
        return "PASS"
    if "SAT proof finished - model found: FAIL!" in text and counterexample.is_file():
        return "FAIL"
    return "UNKNOWN"


def _classify_equiv_result(
    stage: dict[str, Any], yosys_log: Path, stdout_log: Path,
) -> str:
    text = _combined_log(yosys_log, stdout_log)
    if stage.get("stop_reason") == "TIMEOUT":
        return "TIMEOUT"
    if (stage["returncode"] == 0 and
            "DIRECT_EQUIV_RESULT=equivalent" in text and
            "Equivalence successfully proven!" in text):
        return "PASS"
    return "UNKNOWN"


def run_full_design_validation(
    gold: Path,
    gate: Path,
    top: str,
    run_dir: Path,
    *,
    combinational: bool,
    miter_timeout: int,
    equiv_timeout: int,
    max_log_bytes: int | None,
    max_dir_bytes: int | None,
    max_memory_bytes: int | None,
) -> dict[str, Any]:
    """Return sound PASS/FAIL for a complete combinational design, or UNKNOWN."""
    if not combinational:
        return {
            "status": "UNKNOWN",
            "reason": "full-design fast path is disabled for sequential/ambiguous designs",
            "stages": [],
        }
    run_dir.mkdir(parents=True, exist_ok=True)
    common = [
        "design -reset-vlog",
        yosys_read_command(gold),
        f"prep -flatten -top {top}",
        "memory_map; opt_clean; check -assert",
        "design -stash gold_src",
        "design -reset-vlog",
        yosys_read_command(gate),
        f"prep -flatten -top {top}",
        "memory_map; opt_clean; check -assert",
        "design -stash gate_src",
        f"design -copy-from gold_src -as gold {top}",
        f"design -copy-from gate_src -as gate {top}",
    ]
    counterexample = run_dir / "counterexample.json"
    miter_script = run_dir / "miter.ys"
    miter_yosys_log = run_dir / "miter.yosys.log"
    miter_stdout = run_dir / "miter.stdout.log"
    sat_timeout = max(1, miter_timeout - 10)
    miter_script.write_text("\n".join([
        *common,
        "miter -equiv -flatten -make_assert gold gate miter",
        "hierarchy -check -top miter",
        f"sat -verify -timeout {sat_timeout} -prove-asserts -set-def-inputs "
        f"-show-inputs -show-outputs -dump_json {yosys_quote(counterexample)} miter",
        "log -stdout DIRECT_RESULT=equivalent",
        "",
    ]), encoding="utf-8")
    limits = {
        "monitor_dir": run_dir,
        "max_dir_bytes": max_dir_bytes,
        "max_log_bytes": max_log_bytes,
        "max_memory_bytes": max_memory_bytes,
    }
    miter = run_timed([
        os.getenv("YOSYS", "yosys"), "-Q", "-T", "-q", "-l",
        str(miter_yosys_log), "-s", str(miter_script),
    ], run_dir, miter_stdout, timeout_seconds=miter_timeout, **limits)
    miter["kind"] = "full_miter_sat"
    miter["status"] = _classify_miter_result(
        miter, miter_yosys_log, miter_stdout, counterexample,
    )
    miter["counterexample_path"] = str(counterexample) if counterexample.is_file() else None
    if miter["status"] in {"PASS", "FAIL"}:
        return {"status": miter["status"], "reason": "full_miter_sat", "stages": [miter]}
    if miter.get("stop_reason") not in {None, "TIMEOUT"}:
        return {"status": "UNKNOWN", "reason": miter["stop_reason"], "stages": [miter]}

    equiv_script = run_dir / "equiv_simple.ys"
    equiv_yosys_log = run_dir / "equiv_simple.yosys.log"
    equiv_stdout = run_dir / "equiv_simple.stdout.log"
    equiv_script.write_text("\n".join([
        *common,
        "equiv_make gold gate equiv",
        "hierarchy -check -top equiv",
        "equiv_simple",
        "equiv_status -assert",
        "log -stdout DIRECT_EQUIV_RESULT=equivalent",
        "",
    ]), encoding="utf-8")
    equiv = run_timed([
        os.getenv("YOSYS", "yosys"), "-Q", "-T", "-q", "-l",
        str(equiv_yosys_log), "-s", str(equiv_script),
    ], run_dir, equiv_stdout, timeout_seconds=equiv_timeout, **limits)
    equiv["kind"] = "equiv_simple"
    equiv["status"] = _classify_equiv_result(
        equiv, equiv_yosys_log, equiv_stdout,
    )
    status = "PASS" if equiv["status"] == "PASS" else "UNKNOWN"
    return {"status": status, "reason": "equiv_simple", "stages": [miter, equiv]}


def run_selected_strategies(
    workdir: Path,
    formal_names: list[str],
    cwd: Path,
    log: Path,
    *,
    jobs: int,
    resource_options: dict[str, Any],
) -> dict[str, Any] | None:
    """Run selected targets from the first setup; never rebuild partitions."""
    if not formal_names:
        return None
    targets = [f"strategies/{name}/prove/status" for name in sorted(formal_names)]
    return run_timed(
        ["make", "-C", str(workdir), "-f", "strategies.mk", f"-j{jobs}", *targets],
        cwd, log, **resource_options,
    )


def read_partition_statuses(workdir: Path, formal_names: set[str]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    strategies_root = workdir / "strategies"
    for pname in sorted(formal_names):
        pdir = strategies_root / pname
        strategy_statuses: dict[str, str] = {}
        if pdir.is_dir():
            for sdir in sorted(p for p in pdir.iterdir() if p.is_dir()):
                status_file = sdir / "status"
                if status_file.is_file():
                    raw = status_file.read_text(encoding="utf-8", errors="replace").strip()
                    strategy_statuses[sdir.name] = raw
        tokens = [v.split()[0].upper() for v in strategy_statuses.values() if v.split()]
        if "PASS" in tokens:
            status = "PASS"
        elif "FAIL" in tokens:
            status = "FAIL"
        else:
            status = "UNKNOWN"
        results[pname] = {"status": status, "strategies": strategy_statuses}
    return results


def _cleanup_reproducible_artifacts(*roots: Path) -> dict[str, int]:
    before = sum(_directory_size(root) for root in roots)
    removed = 0
    patterns = ("*.json", "*.il", "modules/*.il", "partitions/*.il", "partitions/*.json")
    for root in roots:
        for pattern in patterns:
            for path in root.glob(pattern):
                try:
                    removed += path.stat().st_size
                    path.unlink()
                except OSError:
                    pass
    return {
        "bytes_before": before,
        "bytes_removed": removed,
        "bytes_after": sum(_directory_size(root) for root in roots),
    }


def _write_report(workdir: Path, report: dict[str, Any]) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "incremental_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )
    results = report["results"]
    md = [
        "# Local RTL Equivalence Report", "",
        f"- Overall: **{results['overall_status']}**",
        f"- Route: `{report['routing']['selected_route']}`",
        f"- Reason: {report['routing']['reason']}",
        f"- Full-design validation: {report['full_design_validation']['status']}",
        f"- EQY setup count: {report['eqy']['setup_count']}",
        f"- Partitions: {results['partition_count']}",
        f"- PASS / candidate FAIL / UNKNOWN: {results['pass_partitions']} / "
        f"{results['candidate_fail_partitions']} / {results['unknown_partitions']}",
        f"- Total measured wall time: {report['metrics']['total_wall_seconds']} s", "",
    ]
    if results["partitions"]:
        md += [
            "| Partition | Result | Method | Mapped net | Reason |",
            "|---|---:|---|---|---|",
        ]
        for row in results["partitions"]:
            md.append(
                f"| `{row['partition']}` | {row['status']} | "
                f"{row['verification_method']} | `{row.get('mapped_net') or '-'}` | "
                f"{row['reason']} |"
            )
    md += [
        "", "## Result semantics", "",
        "- A full-design miter may confirm PASS or FAIL.",
        "- `equiv_simple` may confirm PASS only; unproven cells are UNKNOWN.",
        "- An EQY partition FAIL is only a candidate until full-design confirmation.",
        "- Resource limits and unsafe partition models produce UNKNOWN, never FAIL.", "",
    ]
    (workdir / "incremental_report.md").write_text("\n".join(md), encoding="utf-8")


def run(args: argparse.Namespace) -> int:
    require_tools(include_eqy=False)
    project = Path(__file__).resolve().parent
    gold_src = Path(args.gold).resolve()
    gate_src = Path(args.gate).resolve()
    if not gold_src.is_file() or not gate_src.is_file():
        raise RuntimeError("gold/gate RTL 文件不存在")

    workdir = Path(args.workdir)
    if not workdir.is_absolute():
        workdir = (project / workdir).resolve()
    if workdir.exists():
        if args.force:
            shutil.rmtree(workdir)
        else:
            raise RuntimeError(f"工作目录已存在：{workdir}；请更换目录或添加 --force")
    workdir.mkdir(parents=True)
    analysis_dir = workdir / "analysis"
    logs_dir = workdir / "logs"
    direct_dir = workdir / "direct"
    eqy_dir = workdir / "eqy"
    analysis_dir.mkdir()
    logs_dir.mkdir()

    gib = 1024 ** 3
    mib = 1024 ** 2
    max_dir_bytes = int(args.max_workdir_gib * gib) if args.max_workdir_gib else None
    max_log_bytes = int(args.max_log_mib * mib) if args.max_log_mib else None
    max_memory_bytes = int(args.max_memory_gib * gib) if args.max_memory_gib else None
    resource_limits = {
        "stage_timeout_seconds": args.stage_timeout,
        "direct_timeout_seconds": args.direct_timeout,
        "equiv_timeout_seconds": args.equiv_timeout,
        "formal_timeout_seconds": args.formal_timeout,
        "max_workdir_bytes": max_dir_bytes,
        "max_log_bytes": max_log_bytes,
        "max_memory_bytes": max_memory_bytes,
    }
    common_resources = {
        "monitor_dir": workdir,
        "max_dir_bytes": max_dir_bytes,
        "max_log_bytes": max_log_bytes,
        "max_memory_bytes": max_memory_bytes,
    }

    gold_json = analysis_dir / "gold.json"
    gate_json = analysis_dir / "gate.json"
    gold_rtlil = analysis_dir / "gold.il"
    gate_rtlil = analysis_dir / "gate.il"
    json_resources = {**common_resources, "timeout_seconds": args.stage_timeout}
    analysis_runs = [
        generate_json(
            gold_src, gold_json, args.top, project, logs_dir / "gold_json.log",
            out_rtlil=gold_rtlil, resource_options=json_resources,
        ),
        generate_json(
            gate_src, gate_json, args.top, project, logs_dir / "gate_json.log",
            out_rtlil=gate_rtlil, resource_options=json_resources,
        ),
    ]
    dep = dependency_report(gold_json, gate_json, args.top, args.auto_match_limit)
    estimated_bytes = estimate_eqy_artifact_bytes(dep)
    eqy_budget_bytes = int(args.max_eqy_gib * gib) if args.max_eqy_gib else None
    measured = list(analysis_runs)
    direct_result: dict[str, Any] = {
        "status": "NOT_RUN", "reason": "not requested yet", "stages": [],
    }
    eqy_info: dict[str, Any] = {
        "setup_count": 0,
        "setup": None,
        "selected_strategy_run": None,
        "match_validation": None,
        "partition_input_audit": None,
    }
    classified: list[dict[str, Any]] = []
    formal_names: list[str] = []
    partitioning: dict[str, Any] = {
        "estimated_artifact_bytes": estimated_bytes,
        "artifact_budget_bytes": eqy_budget_bytes,
        "auto_internal_match": dep["auto_internal_match"],
        "explicit_match_nets": args.match_net,
        "join_patterns": args.join,
    }

    def ensure_direct() -> dict[str, Any]:
        nonlocal direct_result
        if direct_result["status"] != "NOT_RUN":
            return direct_result
        direct_result = run_full_design_validation(
            gold_rtlil, gate_rtlil, args.top, direct_dir,
            combinational=bool(dep["complete"]),
            miter_timeout=args.direct_timeout,
            equiv_timeout=args.equiv_timeout,
            max_log_bytes=max_log_bytes,
            max_dir_bytes=max_dir_bytes,
            max_memory_bytes=max_memory_bytes,
        )
        measured.extend(direct_result["stages"])
        return direct_result

    def finish(overall: str, route: str, reason: str) -> int:
        pass_count = sum(row["status"] == "PASS" for row in classified)
        candidate_count = sum(row["status"] == "CANDIDATE_FAIL" for row in classified)
        unknown_count = sum(row["status"] in {"UNKNOWN", "PENDING"} for row in classified)
        peak_rss = max(
            (stage["max_rss_kb"] for stage in measured if stage.get("max_rss_kb") is not None),
            default=None,
        )
        cleanup = {"bytes_before": 0, "bytes_removed": 0, "bytes_after": 0}
        if overall in {"PASS", "FAIL"} and not args.keep_artifacts:
            cleanup = _cleanup_reproducible_artifacts(analysis_dir, eqy_dir)
        report = {
            "workflow": "adaptive full-design validation with safe single-setup incremental EQY fallback",
            "gold_source": str(gold_src),
            "gate_source": str(gate_src),
            "gold_sha256": sha256_file(gold_src),
            "gate_sha256": sha256_file(gate_src),
            "top": args.top,
            "workdir": str(workdir),
            "routing": {"requested_flow": args.flow, "selected_route": route, "reason": reason},
            "resource_limits": resource_limits,
            "dependency_analysis": dep,
            "partitioning": partitioning,
            "full_design_validation": direct_result,
            "counterexample_validation": {
                "candidate_fail_count": candidate_count,
                "confirmed": direct_result["status"] == "FAIL",
                "candidate_fail_confirmed": (
                    candidate_count > 0 and direct_result["status"] == "FAIL"
                ),
                "full_design_status": direct_result["status"],
            },
            "eqy": eqy_info,
            "results": {
                "overall_status": overall,
                "partition_count": len(classified),
                "direct_pass_partitions": sum(
                    row["verification_method"] == "structural_identity" for row in classified
                ),
                "formal_verified_partitions": len(formal_names),
                "pass_partitions": pass_count,
                "candidate_fail_partitions": candidate_count,
                "unknown_partitions": unknown_count,
                "partitions": classified,
            },
            "metrics": {
                "yosys_json_wall_seconds": round(sum(x["wall_seconds"] for x in analysis_runs), 6),
                "total_wall_seconds": round(sum(x["wall_seconds"] for x in measured), 6),
                "peak_rss_kb": peak_rss,
                "artifact_cleanup": cleanup,
            },
            "toolchain": collect_toolchain(project),
            "cache_reuse_enabled": False,
        }
        _write_report(workdir, report)
        print(json.dumps({
            "overall_status": overall,
            "route": route,
            "reason": reason,
            "report": str(workdir / "incremental_report.json"),
        }, ensure_ascii=False))
        return 0 if overall == "PASS" else 2 if overall == "FAIL" else 3

    if args.flow in {"auto", "direct"}:
        direct = ensure_direct()
        if direct["status"] in {"PASS", "FAIL"}:
            return finish(direct["status"], "full_design", direct["reason"])
        if args.flow == "direct":
            return finish("UNKNOWN", "full_design", direct["reason"])

    if not dep["partition_safe"]:
        direct = ensure_direct()
        status = direct["status"] if direct["status"] in {"PASS", "FAIL"} else "UNKNOWN"
        return finish(status, "full_design", "input/output bit alias makes EQY partitioning unsafe")
    if (eqy_budget_bytes is not None and estimated_bytes > eqy_budget_bytes and
            not args.allow_large_eqy):
        direct = ensure_direct()
        status = direct["status"] if direct["status"] in {"PASS", "FAIL"} else "UNKNOWN"
        return finish(status, "full_design", "estimated EQY artifacts exceed budget")

    require_tools(include_eqy=True)
    bad_joins = sorted(set(args.join) & set(dep["unsafe_cutpoint_names"]))
    if bad_joins:
        raise ValueError("--join 不能直接指向顶层输出：" + ", ".join(bad_joins))
    resolved_match = resolve_match_rules(dep, args.match_net)
    match_nets = resolved_match["names"]
    match_patterns = list(dict.fromkeys([*resolved_match["patterns"], *args.join]))
    partitioning.update({
        "match_policy": "primary_inputs_plus_safe_internal_cutpoints",
        "match_nets": match_nets,
        "match_patterns": match_patterns,
        "compatible_input_count": dep["shared_input_entity_count"],
    })
    config = workdir / "run.eqy"
    write_eqy_config(
        config, gold_rtlil, gate_rtlil, args.top,
        joins=args.join, match_patterns=match_patterns,
        depth=args.depth, engine=args.engine,
    )
    setup_resources = {**common_resources, "timeout_seconds": args.stage_timeout}
    setup = run_eqy_setup(config, eqy_dir, project, logs_dir / "eqy_setup.log", setup_resources)
    measured.append(setup)
    eqy_info["setup_count"] = 1
    eqy_info["setup"] = setup
    if setup.get("stop_reason") or not (eqy_dir / "partition.list").is_file():
        return finish("UNKNOWN", "incremental_eqy", setup.get("stop_reason") or "setup incomplete")

    match_validation = validate_expected_matches(eqy_dir / "matched.ids", args.top, match_nets)
    eqy_info["match_validation"] = match_validation
    partitions = parse_partition_list(eqy_dir / "partition.list")
    audit = audit_partition_inputs(
        eqy_dir / "partitions",
        set(match_nets) | set(args.join),
        set(dep["output_port_names"]),
    )
    eqy_info["partition_input_audit"] = audit
    if not audit["safe"]:
        direct = ensure_direct()
        status = direct["status"] if direct["status"] in {"PASS", "FAIL"} else "UNKNOWN"
        return finish(status, "full_design", "unsafe EQY partition inputs detected after setup")

    classified, formal_names = classify_partitions(
        partitions, dep, gold_json, gate_json, args.top,
        partition_dir=eqy_dir / "partitions",
    )
    strategy_resources = {**common_resources, "timeout_seconds": args.formal_timeout}
    strategy_run = run_selected_strategies(
        eqy_dir, formal_names, project, logs_dir / "eqy_strategies.log",
        jobs=args.jobs, resource_options=strategy_resources,
    )
    eqy_info["selected_strategy_run"] = strategy_run
    if strategy_run:
        measured.append(strategy_run)
    formal_results = read_partition_statuses(eqy_dir, set(formal_names))
    for row in classified:
        if row["verification_method"] == "EQY":
            result = formal_results.get(row["partition"], {})
            raw_status = result.get("status", "UNKNOWN")
            row["status"] = "CANDIDATE_FAIL" if raw_status == "FAIL" else raw_status
            row["strategies"] = result.get("strategies", {})
        else:
            row["strategies"] = {}

    candidate_fail = any(row["status"] == "CANDIDATE_FAIL" for row in classified)
    all_pass = bool(classified) and all(row["status"] == "PASS" for row in classified)
    if candidate_fail:
        direct = ensure_direct()
        if direct["status"] == "FAIL":
            return finish("FAIL", "incremental_eqy_then_full_design", "partition FAIL confirmed by full miter")
        if direct["status"] == "PASS":
            return finish("PASS", "incremental_eqy_then_full_design", "partition FAIL rejected by full-design proof")
        return finish("UNKNOWN", "incremental_eqy_then_full_design", "partition FAIL was not confirmed")
    if all_pass:
        return finish("PASS", "incremental_eqy", "all structural and selected formal partitions passed")
    return finish("UNKNOWN", "incremental_eqy", "one or more partitions remain unproved")


def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Adaptive full-design and safe single-setup RTL equivalence checking"
    )
    parser.add_argument("--gold", required=True, help="Gold reference RTL")
    parser.add_argument("--gate", required=True, help="Modified Gate RTL")
    parser.add_argument("--top", default="top")
    parser.add_argument("--workdir", required=True, help="New output directory")
    parser.add_argument("--force", action="store_true", help="Remove output directories first")
    parser.add_argument(
        "--flow", choices=("auto", "direct", "incremental"), default="auto",
        help="Verification route (default: auto)",
    )
    parser.add_argument(
        "--join", action="append", default=[],
        help="EQY collect join pattern (repeatable; no joins are added by default)",
    )
    parser.add_argument(
        "--no-joins", action="store_true",
        help="Do not add any EQY collect/join rules",
    )
    parser.add_argument(
        "--match-net", action="append", default=[],
        help=(
            "Additional exact EQY cutpoint/match net (repeatable); compatible "
            "top-level inputs and bounded safe automatic internal matches are included"
        ),
    )
    parser.add_argument(
        "--auto-match-limit", type=int, default=DEFAULT_AUTO_MATCH_LIMIT,
        metavar="N",
        help=(
            "Maximum automatically selected internal EQY matched IDs "
            f"(default: {DEFAULT_AUTO_MATCH_LIMIT}; 0 disables; "
            f"hard maximum: {MAX_AUTO_MATCH_LIMIT})"
        ),
    )
    parser.add_argument(
        "--no-auto-match", action="store_true",
        help="Disable automatic internal cutpoint matching",
    )
    parser.add_argument("--depth", type=int, default=10)
    parser.add_argument("--engine", default="abc pdr", help='SBY engine, default: "abc pdr"')
    parser.add_argument("--direct-timeout", type=int, default=DEFAULT_DIRECT_TIMEOUT)
    parser.add_argument("--equiv-timeout", type=int, default=DEFAULT_EQUIV_TIMEOUT)
    parser.add_argument("--stage-timeout", type=int, default=DEFAULT_STAGE_TIMEOUT)
    parser.add_argument("--formal-timeout", type=int, default=DEFAULT_STAGE_TIMEOUT)
    parser.add_argument("--jobs", type=int, default=1, help="Parallel selected EQY strategies")
    parser.add_argument(
        "--max-eqy-gib", type=float, default=DEFAULT_MAX_WORKDIR_GIB,
        help="Estimated EQY artifact budget; 0 disables the estimate guard",
    )
    parser.add_argument(
        "--max-workdir-gib", type=float, default=DEFAULT_MAX_WORKDIR_GIB,
        help="Live workdir size limit; 0 disables",
    )
    parser.add_argument(
        "--max-log-mib", type=float, default=DEFAULT_MAX_LOG_MIB,
        help="Per-stage stdout log limit; 0 disables",
    )
    parser.add_argument(
        "--max-memory-gib", type=float, default=DEFAULT_MAX_MEMORY_GIB,
        help="Live process-tree RSS limit; 0 disables",
    )
    parser.add_argument(
        "--allow-large-eqy", action="store_true",
        help="Allow EQY even when the pre-setup artifact estimate exceeds its budget",
    )
    parser.add_argument(
        "--keep-artifacts", action="store_true",
        help="Keep reproducible analysis and partition RTLIL/JSON after a conclusive run",
    )
    args = parser.parse_args(argv)
    if args.no_joins:
        args.join = []
    else:
        args.join = list(dict.fromkeys(args.join))
    args.match_net = list(dict.fromkeys(args.match_net))
    if args.no_auto_match:
        args.auto_match_limit = 0
    if not 0 <= args.auto_match_limit <= MAX_AUTO_MATCH_LIMIT:
        parser.error(
            f"--auto-match-limit must be between 0 and {MAX_AUTO_MATCH_LIMIT}"
        )
    for name in ("direct_timeout", "equiv_timeout", "stage_timeout", "formal_timeout", "jobs"):
        if getattr(args, name) <= 0:
            parser.error("--" + name.replace("_", "-") + " must be positive")
    for name in ("max_eqy_gib", "max_workdir_gib", "max_log_mib", "max_memory_gib"):
        if getattr(args, name) < 0:
            parser.error("--" + name.replace("_", "-") + " must be non-negative")
    return args


def main() -> int:
    args = parse_cli_args()
    try:
        return run(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
