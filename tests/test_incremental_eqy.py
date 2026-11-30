import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

import incremental_eqy as ieq


def make_yosys_json(edit_type="$xor"):
    ports = {
        "a": {"direction": "input", "bits": list(range(1, 9))},
        "b": {"direction": "input", "bits": list(range(9, 17))},
        "c": {"direction": "input", "bits": list(range(17, 25))},
        "y_keep": {"direction": "output", "bits": list(range(33, 41))},
        "y_edit": {"direction": "output", "bits": list(range(49, 57))},
    }
    cells = {
        "add_keep": {
            "type": "$add", "parameters": {},
            "port_directions": {"A": "input", "B": "input", "Y": "output"},
            "connections": {"A": list(range(1, 9)), "B": list(range(9, 17)), "Y": list(range(25, 33))},
        },
        "add_ykeep": {
            "type": "$add", "parameters": {},
            "port_directions": {"A": "input", "B": "input", "Y": "output"},
            "connections": {"A": list(range(25, 33)), "B": list(range(17, 25)), "Y": list(range(33, 41))},
        },
        "edit_cell": {
            "type": edit_type, "parameters": {},
            "port_directions": {"A": "input", "B": "input", "Y": "output"},
            "connections": {"A": list(range(9, 17)), "B": list(range(17, 25)), "Y": list(range(41, 49))},
        },
        "add_yedit": {
            "type": "$add", "parameters": {},
            "port_directions": {"A": "input", "B": "input", "Y": "output"},
            "connections": {"A": list(range(41, 49)), "B": ["1"] * 8, "Y": list(range(49, 57))},
        },
    }
    netnames = {
        "keep_sum": {"bits": list(range(25, 33))},
        "edit_x": {"bits": list(range(41, 49))},
        "y_keep": {"bits": list(range(33, 41))},
        "y_edit": {"bits": list(range(49, 57))},
    }
    return {"modules": {"top": {"ports": ports, "cells": cells, "netnames": netnames}}}


class LocalAnalysisTests(unittest.TestCase):
    # 回归：从输出开始遍历超过默认递归上限的链，确保无需提高限制。
    def test_deep_chain_uses_explicit_stack(self):
        count = 5000
        cells = {
            f"c{i}": {
                "type": "$not", "parameters": {},
                "port_directions": {"A": "input", "Y": "output"},
                "connections": {"A": [i], "Y": [i + 1]},
            } for i in range(1, count + 1)
        }
        data = {"modules": {"top": {
            "ports": {"a": {"direction": "input", "bits": [1]}},
            "cells": cells, "netnames": {"y": {"bits": [count + 1]}},
        }}}
        design = ieq.YosysJsonDesign(data, "top")
        actual = design.bit_signature(count + 1)
        expected = "INPUT:a"
        for _ in range(count):
            digest = ieq.sha256_bytes(ieq.canonical_json({
                "type": "$not", "parameters": {}, "inputs": {"A": [expected]},
            }))
            expected = f"DRIVER:{digest}:Y:0"
        self.assertEqual(actual, expected)
        self.assertFalse(design.cycle_seen)
        self.assertEqual(len(design._cell_sig_cache), count)

    # 回归：真实反馈必须标记分析不完整，不能因改成迭代而漏检。
    def test_feedback_marks_analysis_incomplete(self):
        data = make_yosys_json()
        cell = data["modules"]["top"]["cells"]["add_keep"]
        cell["connections"]["A"] = list(range(25, 33))
        design = ieq.YosysJsonDesign(data, "top")
        design.net_signatures()
        self.assertTrue(design.cycle_seen)

    def test_generic_ff_cell_disables_combinational_fast_path(self):
        data = make_yosys_json()
        data["modules"]["top"]["cells"]["add_keep"]["type"] = "$ff"
        self.assertTrue(ieq.YosysJsonDesign(data, "top").cycle_seen)

    def test_config_limits_matches_and_uses_only_explicit_joins(self):
        with tempfile.TemporaryDirectory() as td:
            config = Path(td) / "partition.eqy"
            ieq.write_eqy_config(
                config, Path("gold.v"), Path("gate.v"), "top",
                match_nets=["bus[0]", "a", "odd/name"],
                joins=["custom_a", "custom_a", "custom_b"],
            )
            text = config.read_text()
            self.assertIn("[options]\nsplitnets off\n", text)
            self.assertIn("[match *]\nnodefault\n", text)
            self.assertIn("gold-match a\n", text)
            self.assertIn(r"gold-match /^bus\[0\]$/" + "\n", text)
            self.assertIn(r"gold-match /^odd\/name$/", text)
            self.assertNotIn("gold-match *", text)
            self.assertEqual(text.count("gold-match custom_a\n"), 1)
            self.assertEqual(text.count("gold-match custom_b\n"), 1)
            self.assertEqual(text.count("join custom_a\n"), 1)
            self.assertEqual(text.count("join custom_b\n"), 1)
            for legacy in ("keep_sum", "edit_x", "y_keep", "y_edit"):
                self.assertNotIn(legacy, text)

            ieq.write_eqy_config(
                config, Path("gold.v"), Path("gate.v"), "top",
                match_nets=["a"], joins=[],
            )
            self.assertNotIn("[collect *]", config.read_text())

    def test_cli_does_not_inject_example_partition_rules(self):
        required = ["--gold", "gold.v", "--gate", "gate.v", "--workdir", "build/run"]
        args = ieq.parse_cli_args(required)
        self.assertEqual(args.join, [])
        self.assertEqual(args.match_net, [])
        self.assertEqual(args.auto_match_limit, ieq.DEFAULT_AUTO_MATCH_LIMIT)
        self.assertEqual(args.flow, "auto")
        self.assertEqual(args.direct_timeout, ieq.DEFAULT_DIRECT_TIMEOUT)
        self.assertEqual(args.equiv_timeout, ieq.DEFAULT_EQUIV_TIMEOUT)
        self.assertEqual(args.max_eqy_gib, ieq.DEFAULT_MAX_WORKDIR_GIB)
        self.assertFalse(args.allow_large_eqy)
        self.assertFalse(args.keep_artifacts)

        args = ieq.parse_cli_args([
            *required,
            "--join", "custom_a", "--join", "custom_a", "--join", "custom_b",
            "--match-net", "cut", "--match-net", "cut",
        ])
        self.assertEqual(args.join, ["custom_a", "custom_b"])
        self.assertEqual(args.match_net, ["cut"])

        args = ieq.parse_cli_args([*required, "--join", "custom_a", "--no-joins"])
        self.assertEqual(args.join, [])

        args = ieq.parse_cli_args([
            *required, "--auto-match-limit", "17", "--no-auto-match",
        ])
        self.assertEqual(args.auto_match_limit, 0)

        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                ieq.parse_cli_args([
                    *required, "--auto-match-limit",
                    str(ieq.MAX_AUTO_MATCH_LIMIT + 1),
                ])

    def test_dependency_report_exposes_only_compatible_shared_ports(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold_data = make_yosys_json()
            gate_data = make_yosys_json()
            gate_data["modules"]["top"]["ports"]["c"]["direction"] = "output"
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(gold_data))
            gate.write_text(json.dumps(gate_data))
            report = ieq.dependency_report(gold, gate, "top")
            self.assertEqual(
                report["shared_port_nets"],
                ["a", "b", "y_edit", "y_keep"],
            )
            self.assertNotIn("keep_sum", report["shared_port_nets"])
            self.assertNotIn("edit_x", report["shared_port_nets"])

    def test_port_roles_are_split_and_outputs_are_not_match_inputs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            data = make_yosys_json()
            data["modules"]["top"]["netnames"]["internal_output_alias"] = {
                "bits": list(range(49, 57)),
            }
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))
            report = ieq.dependency_report(gold, gate, "top")
            self.assertEqual(report["shared_input_nets"], ["a", "b", "c"])
            self.assertEqual(report["shared_output_nets"], ["y_edit", "y_keep"])
            resolved = ieq.resolve_match_rules(report)
            self.assertTrue(set(report["shared_input_nets"]).issubset(resolved["names"]))
            self.assertTrue(set(report["shared_output_nets"]).isdisjoint(resolved["names"]))
            with self.assertRaises(ValueError):
                ieq.resolve_match_rules(report, ["y_edit"])
            self.assertIn("internal_output_alias", report["output_alias_nets"])
            with self.assertRaises(ValueError):
                ieq.resolve_match_rules(report, ["internal_output_alias"])

    def test_cross_role_port_alias_disables_partitioning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = make_yosys_json()
            data["modules"]["top"]["ports"]["y_keep"]["bits"] = list(range(1, 9))
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))
            report = ieq.dependency_report(gold, gate, "top")
            self.assertFalse(report["partition_safe"])
            self.assertTrue(report["cross_role_alias_groups"]["gold"])
            self.assertIn("a", report["unsafe_alias_names"])
            self.assertIn("y_keep", report["unsafe_alias_names"])

    def test_partition_input_audit_rejects_outputs_unknowns_and_malformed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "good.json").write_text(json.dumps({
                "partition": {"inbits": {"a": [0], "cut": [0]}},
            }))
            result = ieq.audit_partition_inputs(root, {"a", "cut"}, {"y"})
            self.assertTrue(result["safe"])

            (root / "output.json").write_text(json.dumps({
                "partition": {"inbits": {"y": [0]}},
            }))
            (root / "unknown.json").write_text(json.dumps({
                "partition": {"inbits": {"ghost": [0]}},
            }))
            (root / "malformed.json").write_text(json.dumps({"partition": {}}))
            result = ieq.audit_partition_inputs(root, {"a", "cut"}, {"y"})
            self.assertFalse(result["safe"])
            issues = {item["partition"]: item for item in result["issues"]}
            self.assertEqual(issues["output"]["output_inputs"], ["y"])
            self.assertEqual(issues["unknown"]["unexpected_inputs"], ["ghost"])
            self.assertTrue(issues["malformed"]["malformed"])

    def test_eqy_artifact_estimate_charges_output_bits_and_cutpoints(self):
        dependency = {
            "design_stats": {"gold_cells": 10, "gate_cells": 12},
            "auto_internal_match": {"selected_entity_count": 3},
            "shared_output_bit_count": 17,
        }
        self.assertEqual(
            ieq.estimate_eqy_artifact_bytes(dependency),
            12 * (3 + 17 + 1) * 1024,
        )

    def test_full_design_log_classifiers_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            yosys_log, stdout = root / "yosys.log", root / "stdout.log"
            cex = root / "counterexample.json"
            stage = {"returncode": 0, "stop_reason": None}
            yosys_log.write_text("SAT proof finished - no model found: SUCCESS!\n")
            stdout.write_text("DIRECT_RESULT=equivalent\n")
            self.assertEqual(
                ieq._classify_miter_result(stage, yosys_log, stdout, cex), "PASS",
            )

            stage["returncode"] = 1
            yosys_log.write_text("SAT proof finished - model found: FAIL!\n")
            stdout.write_text("")
            self.assertEqual(
                ieq._classify_miter_result(stage, yosys_log, stdout, cex), "UNKNOWN",
            )
            cex.write_text("{}")
            self.assertEqual(
                ieq._classify_miter_result(stage, yosys_log, stdout, cex), "FAIL",
            )

            stage["returncode"] = 0
            yosys_log.write_text("Equivalence successfully proven!\n")
            stdout.write_text("DIRECT_EQUIV_RESULT=equivalent\n")
            self.assertEqual(
                ieq._classify_equiv_result(stage, yosys_log, stdout), "PASS",
            )
            stage["returncode"] = 1
            self.assertEqual(
                ieq._classify_equiv_result(stage, yosys_log, stdout), "UNKNOWN",
            )

    def test_auto_internal_match_selects_only_stable_outside_cone(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(make_yosys_json("$xor")))
            gate.write_text(json.dumps(make_yosys_json("$and")))

            report = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=16,
            )
            auto = report["auto_internal_match"]
            self.assertTrue(auto["enabled"])
            self.assertEqual(auto["candidate_net_count"], 1)
            self.assertEqual(auto["selected_nets"], ["keep_sum"])
            self.assertEqual(auto["selected_entity_count"], 1)
            self.assertEqual(auto["selected_patterns"], ["keep_sum"])
            self.assertNotIn("edit_x", auto["selected_nets"])
            self.assertTrue(set(auto["selected_nets"]).isdisjoint(
                report["affected_nets"]
            ))

    def test_auto_internal_match_respects_entity_limit_and_deduplicates_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = make_yosys_json("$xor")
            data["modules"]["top"]["netnames"]["keep_sum_alias"] = {
                "bits": list(range(25, 33)),
            }
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))

            report = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=1,
            )
            auto = report["auto_internal_match"]
            self.assertEqual(auto["raw_candidate_net_count"], 3)
            self.assertEqual(auto["candidate_net_count"], 2)
            self.assertEqual(auto["selected_net_count"], 1)
            self.assertEqual(auto["selected_entity_count"], 1)
            self.assertNotIn("keep_sum_alias", auto["selected_nets"])
            self.assertTrue(auto["truncated"])

            disabled = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=0,
            )["auto_internal_match"]
            self.assertFalse(disabled["enabled"])
            self.assertEqual(disabled["selected_nets"], [])
            self.assertEqual(disabled["disabled_reason"], "disabled_by_limit")

    def test_auto_internal_match_is_disabled_for_incomplete_analysis(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = make_yosys_json()
            data["modules"]["top"]["cells"]["add_keep"]["type"] = "external_cell"
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))

            report = ieq.dependency_report(gold, gate, "top")
            auto = report["auto_internal_match"]
            self.assertFalse(report["complete"])
            self.assertFalse(auto["enabled"])
            self.assertEqual(auto["selected_nets"], [])
            self.assertEqual(
                auto["disabled_reason"], "dependency_analysis_incomplete",
            )

    def test_auto_internal_match_spreads_cutpoints_across_a_long_chain(self):
        count = 40
        cells = {
            f"c{i}": {
                "type": "$not", "parameters": {},
                "port_directions": {"A": "input", "Y": "output"},
                "connections": {"A": [i], "Y": [i + 1]},
            } for i in range(1, count + 1)
        }
        netnames = {
            f"n{i}": {"bits": [i + 1]} for i in range(1, count)
        }
        data = {"modules": {"top": {
            "ports": {
                "a": {"direction": "input", "bits": [1]},
                "y": {"direction": "output", "bits": [count + 1]},
            },
            "cells": cells,
            "netnames": netnames,
        }}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))
            first = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=5,
            )["auto_internal_match"]

            reversed_data = json.loads(json.dumps(data))
            reversed_data["modules"]["top"]["netnames"] = dict(
                reversed(list(netnames.items()))
            )
            gate.write_text(json.dumps(reversed_data))
            second = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=5,
            )["auto_internal_match"]

            self.assertEqual(first["selected_net_count"], 5)
            self.assertEqual(first["selected_entity_count"], 5)
            self.assertEqual(first["selected_nets"], second["selected_nets"])
            indices = sorted(int(name[1:]) for name in first["selected_nets"])
            self.assertGreater(indices[-1] - indices[0], 10)
            self.assertTrue(all(b - a > 1 for a, b in zip(indices, indices[1:])))

    def test_auto_internal_match_finds_boundary_through_unnamed_temporary(self):
        def boundary_design(changed_type):
            return {"modules": {"top": {
                "ports": {
                    "a": {"direction": "input", "bits": [1]},
                    "b": {"direction": "input", "bits": [2]},
                    "c": {"direction": "input", "bits": [6]},
                    "y": {"direction": "output", "bits": [5]},
                },
                "cells": {
                    "stable_cell": {
                        "type": "$and", "parameters": {},
                        "port_directions": {"A": "input", "B": "input", "Y": "output"},
                        "connections": {"A": [1], "B": [2], "Y": [3]},
                    },
                    "unnamed_not": {
                        "type": "$not", "parameters": {},
                        "port_directions": {"A": "input", "Y": "output"},
                        "connections": {"A": [3], "Y": [4]},
                    },
                    "changed_cell": {
                        "type": changed_type, "parameters": {},
                        "port_directions": {"A": "input", "B": "input", "Y": "output"},
                        "connections": {"A": [4], "B": [2], "Y": [5]},
                    },
                    "unrelated_cell": {
                        "type": "$xor", "parameters": {},
                        "port_directions": {"A": "input", "B": "input", "Y": "output"},
                        "connections": {"A": [6], "B": [2], "Y": [7]},
                    },
                },
                "netnames": {
                    "stable": {"bits": [3]},
                    "changed": {"bits": [5]},
                    "unrelated": {"bits": [7]},
                },
            }}}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(boundary_design("$and")))
            gate.write_text(json.dumps(boundary_design("$or")))
            auto = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=1,
            )["auto_internal_match"]
            self.assertEqual(auto["selected_nets"], ["stable"])
            self.assertEqual(auto["selected_boundary_net_count"], 1)
            self.assertEqual(auto["selected_boundary_nets"], ["stable"])

    def test_packed_input_bit_permutation_is_structurally_different(self):
        def packed_design(selected_bit):
            return {"modules": {"top": {
                "ports": {
                    "a": {"direction": "input", "bits": [1, 2]},
                    "y": {"direction": "output", "bits": [4]},
                },
                "cells": {
                    "invert": {
                        "type": "$not", "parameters": {},
                        "port_directions": {"A": "input", "Y": "output"},
                        "connections": {"A": [selected_bit], "Y": [3]},
                    },
                    "output_buffer": {
                        "type": "$buf", "parameters": {},
                        "port_directions": {"A": "input", "Y": "output"},
                        "connections": {"A": [3], "Y": [4]},
                    },
                },
                "netnames": {"n": {"bits": [3]}},
            }}}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(packed_design(1)))
            gate.write_text(json.dumps(packed_design(2)))
            report = ieq.dependency_report(gold, gate, "top")
            self.assertIn("n", report["direct_changed_nets"])
            self.assertIn("n", report["recursive_changed_nets"])
            self.assertNotIn(
                "n", report["auto_internal_match"]["selected_nets"],
            )

            rows, formal = ieq.classify_partitions(
                [{"module": "top", "name": "top.n", "raw": "top top.n : n[0]"}],
                report, gold, gate, "top",
            )
            self.assertEqual(rows[0]["verification_method"], "EQY")
            self.assertEqual(formal, ["top.n"])

    def test_eqy_net_pattern_uses_exact_id_with_splitnets_disabled(self):
        self.assertEqual(ieq.eqy_net_pattern("a[0]", 1), r"/^a\[0\]$/")
        self.assertEqual(ieq.eqy_net_pattern("packed", 8), "packed")

    def test_runtime_match_resolution_combines_top_auto_explicit_and_join(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(make_yosys_json("$xor")))
            gate.write_text(json.dumps(make_yosys_json("$and")))
            dep = ieq.dependency_report(
                gold, gate, "top", auto_match_limit=4,
            )
            resolved = ieq.resolve_match_rules(dep, ["manual[0]"])
            self.assertIn("keep_sum", resolved["names"])
            self.assertIn("keep_sum", resolved["patterns"])
            self.assertIn(r"/^manual\[0\]$/", resolved["patterns"])

            effective = list(dict.fromkeys([
                *resolved["patterns"], "join_target",
            ]))
            discovery = root / "run.eqy"
            kwargs = {"match_patterns": effective, "joins": ["join_target"]}
            ieq.write_eqy_config(
                discovery, Path("gold.v"), Path("gate.v"), "top", **kwargs,
            )
            discovery_rules = discovery.read_text().split("[strategy", 1)[0]
            self.assertEqual(
                discovery_rules.count("gold-match join_target\n"), 1,
            )

            incomplete_data = make_yosys_json()
            incomplete_data["modules"]["top"]["cells"]["add_keep"]["type"] = "external"
            gold.write_text(json.dumps(incomplete_data))
            gate.write_text(json.dumps(incomplete_data))
            incomplete = ieq.dependency_report(gold, gate, "top")
            degraded = ieq.resolve_match_rules(incomplete, ["manual[0]"])
            self.assertEqual(
                incomplete["auto_internal_match"]["selected_nets"], [],
            )
            self.assertIn(r"/^manual\[0\]$/", degraded["patterns"])

    def test_expected_match_validation_detects_preprocessing_drop(self):
        with tempfile.TemporaryDirectory() as td:
            matched = Path(td) / "matched.ids"
            matched.write_text(
                "# [*] gold-match a\n"
                "top a a\n"
                "top keep_sum keep_sum\n"
            )
            result = ieq.validate_expected_matches(
                matched, "top", ["a", "keep_sum"],
            )
            self.assertEqual(result["actual_row_count"], 2)
            with self.assertRaises(RuntimeError):
                ieq.validate_expected_matches(
                    matched, "top", ["a", "missing_internal"],
                )

    def test_metadata_mapping_checks_all_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data = make_yosys_json()
            data["modules"]["top"]["netnames"]["f[100]"] = {"bits": [33]}
            gold, gate = root / "gold.json", root / "gate.json"
            gold.write_text(json.dumps(data))
            gate.write_text(json.dumps(data))
            meta = root / "top.f.100.json"
            part = {"module": "top", "name": "top.f.100",
                    "raw": "top top.f.100 : f[100][0]"}
            dep = {"complete": True, "affected_nets": []}
            meta.write_text(json.dumps({"partition": {"outbits": {"f[100]": [0]}}}))
            rows, formal = ieq.classify_partitions([part], dep, gold, gate, "top", root)
            self.assertEqual(rows[0]["mapped_net"], "f[100]")
            self.assertEqual(formal, [])
            meta.write_text(json.dumps({"partition": {"outbits": {
                "f[100]": [0], "y_edit": [0],
            }}}))
            dep["affected_nets"] = ["y_edit"]
            rows, formal = ieq.classify_partitions([part], dep, gold, gate, "top", root)
            self.assertEqual(formal, ["top.f.100"])
            self.assertEqual(rows[0]["mapped_nets"], ["f[100]", "y_edit"])
            meta.unlink()
            rows, formal = ieq.classify_partitions([part], dep, gold, gate, "top", root)
            self.assertEqual(formal, ["top.f.100"])
            self.assertIsNone(rows[0]["mapped_net"])

    def test_local_change_marks_only_its_downstream_cone(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            gold_json = td / "gold.json"
            gate_json = td / "gate.json"
            gold_json.write_text(json.dumps(make_yosys_json("$xor")))
            gate_json.write_text(json.dumps(make_yosys_json("$and")))
            report = ieq.dependency_report(gold_json, gate_json, "top")
            self.assertEqual(report["direct_changed_nets"], ["edit_x"])
            self.assertEqual(set(report["affected_nets"]), {"edit_x", "y_edit"})
            self.assertNotIn("keep_sum", report["affected_nets"])
            self.assertNotIn("y_keep", report["affected_nets"])

    def test_only_unaffected_identical_partitions_get_direct_pass(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            gold_json = td / "gold.json"
            gate_json = td / "gate.json"
            gold_json.write_text(json.dumps(make_yosys_json("$xor")))
            gate_json.write_text(json.dumps(make_yosys_json("$and")))
            dep = ieq.dependency_report(gold_json, gate_json, "top")
            parts = [
                {"module": "top", "name": f"top.{name}", "raw": f"top top.{name} :"}
                for name in ("y_keep", "keep_sum", "edit_x", "y_edit")
            ]
            rows, formal = ieq.classify_partitions(parts, dep, gold_json, gate_json, "top")
            by_name = {row["partition"]: row for row in rows}
            self.assertEqual(by_name["top.y_keep"]["verification_method"], "structural_identity")
            self.assertEqual(by_name["top.keep_sum"]["verification_method"], "structural_identity")
            self.assertEqual(by_name["top.edit_x"]["verification_method"], "EQY")
            self.assertEqual(by_name["top.y_edit"]["verification_method"], "EQY")
            self.assertEqual(set(formal), {"top.edit_x", "top.y_edit"})

    def test_incomplete_analysis_never_direct_passes(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            gold_json = td / "gold.json"
            gate_json = td / "gate.json"
            gold_json.write_text(json.dumps(make_yosys_json("$xor")))
            gate_json.write_text(json.dumps(make_yosys_json("$xor")))
            dep = ieq.dependency_report(gold_json, gate_json, "top")
            dep["complete"] = False
            parts = [{"module": "top", "name": "top.y_keep", "raw": "top top.y_keep :"}]
            rows, formal = ieq.classify_partitions(parts, dep, gold_json, gate_json, "top")
            self.assertEqual(rows[0]["status"], "PENDING")
            self.assertEqual(formal, ["top.y_keep"])

    def test_xor_identity_exhaustively_for_all_8bit_pairs(self):
        for b in range(256):
            for c in range(256):
                lhs = b ^ c
                rhs = (b | c) & (~(b & c) & 0xFF)
                self.assertEqual(lhs, rhs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
