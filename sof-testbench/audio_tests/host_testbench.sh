#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2018-2026 Intel Corporation. All rights reserved.

# Octave + chirp DSP audio regression suite matching upstream SOF host-testbench.sh.

set -euo pipefail

unset GTK_PATH

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v octave >/dev/null 2>&1; then
	echo "SKIP: octave not installed"
	exit 0
fi

if ! octave -q --eval "pkg load signal" >/dev/null 2>&1; then
	echo "SKIP: octave-signal package not installed"
	exit 0
fi

# Resolve TPLG_DIR early so standalone runs without compiled topologies skip cleanly
# unless REQUIRE_TOPOLOGIES=1 is set.
if [[ -z "${TPLG_DIR:-}" ]]; then
	if [[ -n "${SOF_TOPOLOGIES_DIR:-}" && -d "${SOF_TOPOLOGIES_DIR}/build/topology2/development" ]]; then
		export TPLG_DIR="${SOF_TOPOLOGIES_DIR}/build/topology2"
	else
		for cand in \
			"${SCRIPT_DIR}/../../../sof-topologies/build/topology2" \
			"${SCRIPT_DIR}/../../../sof-topology/build/topology2" \
			"${SCRIPT_DIR}/../build/topology/topology2"; do
			if [[ -d "${cand}/development" ]]; then
				export TPLG_DIR
				TPLG_DIR="$(cd "${cand}" && pwd)"
				break
			fi
		done
	fi
fi

if [[ -z "${TPLG_DIR:-}" || ! -d "${TPLG_DIR}/development" ]]; then
	if [[ "${REQUIRE_TOPOLOGIES:-0}" == "1" ]]; then
		echo "ERROR: REQUIRE_TOPOLOGIES=1 set but topology2 development dir not found" >&2
		exit 1
	fi
	echo "SKIP: compiled topology2 directory not found"
	exit 0
fi

WORK_DIR="$(mktemp -d /tmp/sof_tb_octave_XXXXXX)"
trap 'rm -rf "${WORK_DIR}"' EXIT
ln -s "${SCRIPT_DIR}/comp_run.sh" "${WORK_DIR}/comp_run.sh"
cd "${WORK_DIR}"

export VALGRIND="${VALGRIND:-true}"

process_test_cmd() {
	octave -q --eval "addpath('${SCRIPT_DIR}'); pkg load signal; [n_fail]=process_test('$1', $2, $3, $4, $5); exit(n_fail)"
}

test_component() {
	if [[ "$#" -ne 5 ]]; then
		echo "ERROR: test_component expects 5 arguments, got $#" >&2
		exit 1
	fi
	echo "------------------------------------------------------------"
	echo "test $1 component with $2 $3 $4 $5"
	if process_test_cmd "$@"; then
		echo "$1 ($2-bit) test passed!"
	else
		echo "$1 ($2-bit) test failed!" >&2
		exit 1
	fi
}

FullTest=${FullTest:-0}

test_component gain 16 16 48000 "${FullTest}"
test_component gain 24 24 48000 "${FullTest}"
test_component gain 32 32 48000 "${FullTest}"

test_component eqiir 16 16 48000 "${FullTest}"
test_component eqiir 24 24 48000 "${FullTest}"
test_component eqiir 32 32 48000 "${FullTest}"

test_component eqfir 32 32 48000 "${FullTest}"
test_component dcblock 32 32 48000 "${FullTest}"
test_component drc 32 32 48000 "${FullTest}"
test_component drc_multiband 32 32 48000 "${FullTest}"
test_component src 24 24 48000 "${FullTest}"
test_component tdfb 32 32 48000 "${FullTest}"
test_component aria 24 24 48000 "${FullTest}"
test_component asrc 32 32 48000 "${FullTest}"
test_component template_comp 32 32 48000 "${FullTest}"
test_component dolby-dax 32 32 48000 "${FullTest}"
test_component level_multiplier 32 32 48000 "${FullTest}"
test_component micsel 32 32 48000 "${FullTest}"
test_component sound_dose 32 32 48000 "${FullTest}"

echo "All Octave audio tests passed!"
