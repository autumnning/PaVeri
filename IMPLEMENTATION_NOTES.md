# Implementation notes

- Refactored from the uploaded cache-based prototype.
- Removed proof-cache read/write, partition fingerprinting, and PASS status injection.
- New flow uses one Gold/Gate comparison and one impact analysis.
- EQY is run once in discovery/setup-only mode to enumerate partitions, then
  a second time (setup + continue) with its proof strategy restricted to
  affected or uncertain partitions.
- Partitions outside the impact cone are directly marked PASS only when their
  mapped named-net recursive signatures are exactly equal and the analysis is
  complete.
- Any sequential/cyclic/ambiguous or unknown external-cell design disables
  direct structural PASS for all partitions.
- Python unit tests: 4 passed.
- Actual Yosys/EQY/SBY/ABC execution was not possible in this environment
  because those executables are not installed. Therefore no real formal PASS,
  solver count, or runtime improvement is claimed.
