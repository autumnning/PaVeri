#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# One run only: compare Gold with the modified Gate and verify only the
# affected or uncertain EQY partitions.
python3 incremental_eqy.py \
  --gold gold.v --gate gate_v1.v --top top \
  --workdir build/local_run --force

# Optional negative control: this should report FAIL for the changed cone.
# python3 incremental_eqy.py \
#   --gold gold.v --gate gate_bug.v --top top \
#   --workdir build/local_bug --force
