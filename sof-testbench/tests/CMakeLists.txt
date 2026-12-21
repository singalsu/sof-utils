# SPDX-License-Identifier: BSD-3-Clause

add_executable(test_tplg_parser test_tplg_parser.c)
add_dependencies(test_tplg_parser genconfig check_version_h uuid_reg_h)
sof_append_relative_path_definitions(test_tplg_parser)
target_include_directories(test_tplg_parser PRIVATE
	${CMAKE_CURRENT_SOURCE_DIR}/..
	${CMAKE_CURRENT_SOURCE_DIR}/../include
	${CMAKE_CURRENT_SOURCE_DIR}/../api/include
	${CMAKE_CURRENT_SOURCE_DIR}/../arch/host/include
	${CMAKE_CURRENT_SOURCE_DIR}/../platform/library/include
	${CMAKE_CURRENT_SOURCE_DIR}/../arch/host/posix/include
	${CMAKE_CURRENT_BINARY_DIR}/../include
	${SOF_SRC_DIR}/src/audio
)
target_compile_options(test_tplg_parser PRIVATE
	-g -Wall -Werror -Wmissing-prototypes
	-DCONFIG_LIBRARY "-imacros${CMAKE_CURRENT_BINARY_DIR}/../sof_lib/generated/include/autoconfig.h"
)
target_link_libraries(test_tplg_parser PRIVATE
	sof_tplg_parser
	sof_public_headers
	m
)

add_test(NAME testbench_tplg_parser
	 COMMAND $<TARGET_FILE:test_tplg_parser>)

find_package(Python3 COMPONENTS Interpreter)
if(Python3_FOUND)
	add_test(NAME testbench_cli_and_errors
		 COMMAND ${CMAKE_COMMAND} -E env
			 TB_BIN=$<TARGET_FILE:sof-testbench4>
			 TB_CTL_BIN=$<TARGET_FILE:sof-tb-ctl>
			 SOF_SRC_DIR=${SOF_SRC_DIR}
			 ${Python3_EXECUTABLE} -B -m unittest discover
			 -s ${CMAKE_CURRENT_SOURCE_DIR} -p "test_cli_*.py" -v)

	execute_process(
		COMMAND ${Python3_EXECUTABLE} -c "import numpy, scipy"
		RESULT_VARIABLE _tb_numpy_scipy_ok
		OUTPUT_QUIET ERROR_QUIET
	)
	if(_tb_numpy_scipy_ok EQUAL 0)
		add_test(NAME testbench_dsp_audio
			 COMMAND ${CMAKE_COMMAND} -E env
				 TB_BIN=$<TARGET_FILE:sof-testbench4>
				 TB_CTL_BIN=$<TARGET_FILE:sof-tb-ctl>
				 SOF_SRC_DIR=${SOF_SRC_DIR}
				 ${Python3_EXECUTABLE} -B -m unittest discover
				 -s ${CMAKE_CURRENT_SOURCE_DIR} -p "test_dsp_*.py" -v)
	endif()
endif()

find_program(OCTAVE_EXECUTABLE octave)
if(OCTAVE_EXECUTABLE)
	execute_process(
		COMMAND ${OCTAVE_EXECUTABLE} -q --eval "pkg load signal"
		RESULT_VARIABLE _tb_octave_signal_ok
		OUTPUT_QUIET ERROR_QUIET
	)
	if(_tb_octave_signal_ok EQUAL 0)
		add_test(NAME testbench_octave_audio
			 COMMAND ${CMAKE_COMMAND} -E env
				 TB_BIN=$<TARGET_FILE:sof-testbench4>
				 SOF_SRC_DIR=${SOF_SRC_DIR}
				 ${CMAKE_CURRENT_SOURCE_DIR}/../audio_tests/host_testbench.sh)
	endif()
endif()
