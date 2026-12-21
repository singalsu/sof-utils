#!/usr/bin/env bash
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2018-2026 Intel Corporation. All rights reserved.

# Runner wrapper invoked by Octave audio tests (test_utils/test_run.m) for sof-testbench4.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TB_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

usage() {
	cat <<EOFHELP
Usage: $0 <options> <comp direction bits_in bits_out fs_in fs_out input output>
Example 1: $0 gain playback 16 16 48000 48000 input.raw output.raw
Example 2: $0 -e trace.txt -t comp_config.sh
EOFHELP
}

parse_args() {
	DIRECTION=playback
	BITS_IN=16
	BITS_OUT=
	CHANNELS_IN=2
	CHANNELS_OUT=
	FS_IN=48000
	FS_OUT=
	VALGRIND="${VALGRIND:-true}"
	DEBUG=
	SOURCED_CONFIG=false
	FN_TRACE=
	EXTRA_OPTS=
	XTRUN=
	TESTBENCH=sof-testbench4

	while getopts ":he:t:" opt; do
		case "${opt}" in
			e) FN_TRACE="${OPTARG}" ;;
			h) usage; exit 0 ;;
			t)
				# shellcheck disable=SC1090
				source "${OPTARG}"
				SOURCED_CONFIG=true
				;;
			*) usage; exit 1 ;;
		esac
	done
	shift $((OPTIND - 1))

	if ! "$SOURCED_CONFIG"; then
		[ $# -eq 8 ] || { usage; exit 1; }
		COMP="$1"
		DIRECTION="$2"
		BITS_IN="$3"
		BITS_OUT="$4"
		FS_IN="$5"
		FS_OUT="$6"
		FN_IN="$7"
		FN_OUT="$8"
	fi

	BITS_OUT="${BITS_OUT:-$BITS_IN}"
	FS_OUT="${FS_OUT:-$FS_IN}"
	CHANNELS_OUT="${CHANNELS_OUT:-$CHANNELS_IN}"
}

resolve_tb_bin() {
	if [[ -n "${TB_BIN:-}" && -x "${TB_BIN}" ]]; then
		echo "${TB_BIN}"
		return
	fi
	for cand in \
		"${TB_ROOT}/build/sof-testbench4" \
		"${TB_ROOT}/../build/sof-testbench/sof-testbench4" \
		"${TB_ROOT}/build_testbench/install/bin/sof-testbench4"; do
		if [[ -x "${cand}" ]]; then
			echo "${cand}"
			return
		fi
	done
	echo "Error: sof-testbench4 executable not found (set TB_BIN)." >&2
	exit 1
}

resolve_tplg_dir() {
	if [[ -n "${TPLG_DIR:-}" && -d "${TPLG_DIR}/development" ]]; then
		echo "${TPLG_DIR}"
		return
	fi
	if [[ -n "${SOF_TOPOLOGIES_DIR:-}" && -d "${SOF_TOPOLOGIES_DIR}/build/topology2/development" ]]; then
		echo "${SOF_TOPOLOGIES_DIR}/build/topology2"
		return
	fi
	if command -v west >/dev/null 2>&1; then
		local wtplg
		wtplg="$(cd "${TB_ROOT}" && west list -f "{abspath}" sof-topologies 2>/dev/null || true)"
		if [[ -n "${wtplg}" && -d "${wtplg}/build/topology2/development" ]]; then
			echo "${wtplg}/build/topology2"
			return
		fi
	fi
	for cand in \
		"${TB_ROOT}/../../sof-topologies/build/topology2" \
		"${TB_ROOT}/../../sof-topology/build/topology2" \
		"${TB_ROOT}/build/topology/topology2"; do
		if [[ -d "${cand}/development" ]]; then
			echo "$(cd "${cand}" && pwd)"
			return
		fi
	done
	echo "Error: topology2 development directory not found (set TPLG_DIR or SOF_TOPOLOGIES_DIR)." >&2
	exit 1
}

parse_args "$@"

PATH_TESTBENCH="$(resolve_tb_bin)"
DEV_TPLG_DIR="$(resolve_tplg_dir)/development"

VALGRIND_CMD=""
if [[ "${VALGRIND}" == "true" || "${VALGRIND}" == "1" ]]; then
	if command -v valgrind >/dev/null 2>&1; then
		VALGRIND_CMD="valgrind --leak-check=yes --error-exitcode=1"
	elif [[ "${REQUIRE_VALGRIND:-0}" == "1" ]]; then
		echo "Error: valgrind requested (REQUIRE_VALGRIND=1) but not installed." >&2
		exit 1
	fi
fi

PIPELINES=""
[[ "${DIRECTION}" == "playback" ]] && PIPELINES="-p 1,2"
[[ "${DIRECTION}" == "capture" ]] && PIPELINES="-p 3,4"

TPLGFN="sof-hda-benchmark-${COMP}${BITS_IN}.tplg"
TPLG="${DEV_TPLG_DIR}/${TPLGFN}"
if [[ ! -f "${TPLG}" ]]; then
	echo "Error: topology ${TPLG} does not exist." >&2
	exit 1
fi

BINFMT=""
if [[ "${FN_IN: -4}" == ".raw" ]]; then
	BINFMT="-b S${BITS_IN}_LE"
fi

rm -f "${FN_OUT}"
[[ -n "${FN_TRACE}" ]] && rm -f "${FN_TRACE}"

ARGS="${DEBUG} -r ${FS_IN} -R ${FS_OUT} -c ${CHANNELS_IN} -n ${CHANNELS_OUT} ${BINFMT} ${PIPELINES} -t ${TPLG} ${EXTRA_OPTS} -i ${FN_IN} -o ${FN_OUT}"
echo "Command: ${VALGRIND_CMD} ${PATH_TESTBENCH}"
echo "Argument: ${ARGS}"

if [[ -n "${FN_TRACE}" ]]; then
	# shellcheck disable=SC2086
	${VALGRIND_CMD} "${PATH_TESTBENCH}" ${ARGS} 2> "${FN_TRACE}" || {
		rc=$?
		echo "----------------------------------------------------------"
		cat "${FN_TRACE}"
		echo "----------------------------------------------------------"
		exit "${rc}"
	}
else
	# shellcheck disable=SC2086
	${VALGRIND_CMD} "${PATH_TESTBENCH}" ${ARGS}
fi
