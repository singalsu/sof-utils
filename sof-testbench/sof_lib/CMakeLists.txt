# SPDX-License-Identifier: BSD-3-Clause
#
# Local out-of-tree CMake build for libsof.a inside sof-utils.
# Compiles sof-utils's local host platform runtime (arch/host, platform/library)
# together with SOF firmware modules, pipeline, and IPC from ${SOF_SRC_DIR}/src/
# into the local sof-utils build directory without modifying ${SOF_SRC_DIR}.

cmake_minimum_required(VERSION 3.19)

find_package(Python3 COMPONENTS Interpreter)
set(PYTHON3 "${Python3_EXECUTABLE}")

set(ARCH host)
set(CONFIG_LIBRARY ON)

project(SOF C ASM)

# Point SOF CMake scripts and sub-CMakeLists at the external SOF source repository
# while keeping all generated files and object files in ${PROJECT_BINARY_DIR}.
set(PROJECT_SOURCE_DIR "${SOF_SRC_DIR}")
set(CMAKE_SOURCE_DIR "${SOF_SRC_DIR}")
set(SOF_ROOT_SOURCE_DIRECTORY "${SOF_SRC_DIR}")
set(SOF_ROOT_BINARY_DIRECTORY "${PROJECT_BINARY_DIR}")
set(RIMAGE_TOP "${SOF_SRC_DIR}/tools/rimage")

include("${SOF_SRC_DIR}/scripts/cmake/misc.cmake")

set(CMAKE_ASM_FLAGS -DASSEMBLY)

add_library(sof_public_headers INTERFACE)
target_include_directories(sof_public_headers INTERFACE ${SOF_SRC_DIR}/src/include)

add_library(sof_options INTERFACE)
target_link_libraries(sof_options INTERFACE sof_public_headers)
# testbench copies of SOF framework headers, before the SOF ones, see api/README.md
target_include_directories(sof_options BEFORE INTERFACE ${SOF_UTILS_TESTBENCH_DIR}/api/include)
target_compile_definitions(sof_options INTERFACE BLD_COUNTERS=0)
# SOF calls the host_telem_*() hooks of this platform (platform/lib/telemetry_sched.h)
if(NOT TESTBENCH_XTENSA_SIM)
	target_compile_definitions(sof_options INTERFACE SOF_HOST_TELEMETRY=1)
endif()

add_library(sof_static_libraries INTERFACE)

execute_process(
	COMMAND ${CMAKE_C_COMPILER} --version
	OUTPUT_VARIABLE cc_version_output
	OUTPUT_STRIP_TRAILING_WHITESPACE
	ERROR_QUIET
)

string(REGEX MATCH "^[^\r\n]+" CC_VERSION_TEXT "${cc_version_output}")
if(NOT CC_VERSION_TEXT)
	set(CC_VERSION_TEXT 0)
endif()

set(GENERATED_DIRECTORY ${PROJECT_BINARY_DIR}/generated)
file(MAKE_DIRECTORY ${GENERATED_DIRECTORY}/include)

set(DOT_CONFIG_PATH ${GENERATED_DIRECTORY}/.config)
set(CONFIG_H_PATH ${GENERATED_DIRECTORY}/include/autoconfig.h CACHE
	PATH "Path to kconfig's .h output file" FORCE)
set(VERSION_H_PATH ${GENERATED_DIRECTORY}/include/sof_versions.h)

set(TESTBENCH_KCONFIG "${CMAKE_CURRENT_LIST_DIR}/Kconfig")

# Use sof-utils's local library_defconfig by default
if(NOT INIT_CONFIG_found)
	if(TESTBENCH_XTENSA_SIM)
		# The Xtensa simulator build is single threaded: simulate one core,
		# which also keeps the per-core heaps inside the ISS memory limit.
		file(READ "${SOF_UTILS_TESTBENCH_DIR}/arch/host/configs/library_defconfig" xt_defconfig)
		string(REGEX REPLACE "CONFIG_(MP_MAX_NUM_CPUS|CORE_COUNT)=[0-9]+" "CONFIG_\\1=1"
		       xt_defconfig "${xt_defconfig}")
		file(WRITE "${PROJECT_BINARY_DIR}/library_xt_defconfig" "${xt_defconfig}")
		set(INIT_CONFIG_found "${PROJECT_BINARY_DIR}/library_xt_defconfig" CACHE FILEPATH
		    "active .config" FORCE)
	else()
		set(INIT_CONFIG_found "${SOF_UTILS_TESTBENCH_DIR}/arch/host/configs/library_defconfig"
		    CACHE FILEPATH "active .config" FORCE)
	endif()
endif()

include("${SOF_SRC_DIR}/scripts/cmake/version.cmake")

message(STATUS
	"(Re-)generating ${DOT_CONFIG_PATH}\n"
	"   and ${CONFIG_H_PATH}\n"
	"   from ${INIT_CONFIG_found}"
)
execute_process(
	COMMAND ${CMAKE_COMMAND} -E env
		KCONFIG_CONFIG=${INIT_CONFIG_found}
		srctree=${SOF_SRC_DIR}
		CC_VERSION_TEXT=${CC_VERSION_TEXT}
		ARCH=${ARCH}
		${PYTHON3} ${SOF_SRC_DIR}/scripts/kconfig/genconfig.py
		--config-out=${DOT_CONFIG_PATH}
		--header-path ${CONFIG_H_PATH}
		${TESTBENCH_KCONFIG}
	WORKING_DIRECTORY ${GENERATED_DIRECTORY}
	RESULT_VARIABLE _genret
)
if(_genret)
	message(FATAL_ERROR "genconfig.py from ${INIT_CONFIG_found} to ${DOT_CONFIG_PATH} failed")
endif()
set(INIT_CONFIG_found ${DOT_CONFIG_PATH} CACHE FILEPATH "active .config" FORCE)

read_kconfig_config(${DOT_CONFIG_PATH})

add_custom_command(
	OUTPUT ${CONFIG_H_PATH}
	COMMAND ${CMAKE_COMMAND} -E env
		srctree=${SOF_SRC_DIR}
		CC_VERSION_TEXT=${CC_VERSION_TEXT}
		ARCH=${ARCH}
		${PYTHON3} ${SOF_SRC_DIR}/scripts/kconfig/genconfig.py
		--header-path ${CONFIG_H_PATH}
		${TESTBENCH_KCONFIG}
	DEPENDS ${DOT_CONFIG_PATH} ${TESTBENCH_KCONFIG}
	WORKING_DIRECTORY ${GENERATED_DIRECTORY}
	COMMENT "Generating ${CONFIG_H_PATH}"
	VERBATIM
	USES_TERMINAL
)
add_custom_target(genconfig DEPENDS ${CONFIG_H_PATH})

set_property(DIRECTORY APPEND
	PROPERTY CMAKE_CONFIGURE_DEPENDS ${DOT_CONFIG_PATH} ${TESTBENCH_KCONFIG})

add_dependencies(sof_public_headers genconfig check_version_h)
target_include_directories(sof_public_headers INTERFACE ${GENERATED_DIRECTORY}/include)

include("${SOF_SRC_DIR}/scripts/cmake/uuid-registry.cmake")

add_library(sof STATIC "")
target_link_libraries(sof PRIVATE sof_options)
target_link_libraries(sof PRIVATE sof_static_libraries)

# Local host architecture, platform and runtime in sof-utils/sof-testbench/
add_subdirectory("${SOF_UTILS_TESTBENCH_DIR}/arch/host" "${PROJECT_BINARY_DIR}/src/arch/host")
add_subdirectory("${SOF_UTILS_TESTBENCH_DIR}/platform/library" "${PROJECT_BINARY_DIR}/src/platform/library")
add_subdirectory("${SOF_UTILS_TESTBENCH_DIR}/runtime" "${PROJECT_BINARY_DIR}/src/runtime")

# Firmware modules, pipeline, buffers, IPC, and math from ${SOF_SRC_DIR}/src/
include("${CMAKE_CURRENT_LIST_DIR}/audio.cmake")
add_subdirectory("${SOF_SRC_DIR}/src/math" "${PROJECT_BINARY_DIR}/src/math")
add_subdirectory("${SOF_SRC_DIR}/src/module" "${PROJECT_BINARY_DIR}/src/module")
if(CONFIG_SAMPLES)
	add_subdirectory("${SOF_SRC_DIR}/src/samples" "${PROJECT_BINARY_DIR}/src/samples")
endif()

sof_append_relative_path_definitions(sof)
