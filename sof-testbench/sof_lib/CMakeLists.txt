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

# Since SOF moved the kernel mode code to src/kernel/, its headers are in
# src/kernel/include. Older SOF trees have no src/kernel/.
set(SOF_KERNEL_DIR "${SOF_SRC_DIR}/src/kernel")
if(EXISTS "${SOF_KERNEL_DIR}/CMakeLists.txt")
	set(SOF_HAS_KERNEL_DIR ON)
	target_include_directories(sof_options INTERFACE ${SOF_KERNEL_DIR}/include)
else()
	set(SOF_HAS_KERNEL_DIR OFF)
endif()
target_compile_definitions(sof_options INTERFACE BLD_COUNTERS=0)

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

# Use sof-utils's local library_defconfig by default
if(NOT INIT_CONFIG_found)
	set(INIT_CONFIG "../arch/host/configs/library_defconfig" CACHE STRING "Initial .config file" FORCE)
endif()

include("${SOF_SRC_DIR}/scripts/cmake/version.cmake")
# Local copy of the SOF kconfig.cmake with the sof-utils root Kconfig that
# adds the host multi-core and DP options
set(SOF_KCONFIG_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/Kconfig")
include("${CMAKE_CURRENT_SOURCE_DIR}/sof_kconfig.cmake")
read_kconfig_config(${DOT_CONFIG_PATH})

set_property(DIRECTORY APPEND
	PROPERTY CMAKE_CONFIGURE_DEPENDS ${DOT_CONFIG_PATH})

add_dependencies(sof_public_headers genconfig check_version_h)
target_include_directories(sof_public_headers INTERFACE ${GENERATED_DIRECTORY}/include)

include("${SOF_SRC_DIR}/scripts/cmake/uuid-registry.cmake")

add_library(sof STATIC "")
target_link_libraries(sof PRIVATE sof_options)
target_link_libraries(sof PRIVATE sof_static_libraries)

# Local host architecture & platform runtime in sof-utils/testbench/
add_subdirectory("${SOF_UTILS_TESTBENCH_DIR}/arch/host" "${PROJECT_BINARY_DIR}/src/arch/host")
add_subdirectory("${SOF_UTILS_TESTBENCH_DIR}/platform/library" "${PROJECT_BINARY_DIR}/src/platform/library")

# Firmware modules, pipeline, buffers, IPC, and math from ${SOF_SRC_DIR}/src/
add_subdirectory("${SOF_SRC_DIR}/src/ipc" "${PROJECT_BINARY_DIR}/src/ipc")
add_subdirectory("${SOF_SRC_DIR}/src/audio" "${PROJECT_BINARY_DIR}/src/audio")
add_subdirectory("${SOF_SRC_DIR}/src/lib" "${PROJECT_BINARY_DIR}/src/lib")
add_subdirectory("${SOF_SRC_DIR}/src/math" "${PROJECT_BINARY_DIR}/src/math")
add_subdirectory("${SOF_SRC_DIR}/src/module" "${PROJECT_BINARY_DIR}/src/module")
if(CONFIG_SAMPLES)
	add_subdirectory("${SOF_SRC_DIR}/src/samples" "${PROJECT_BINARY_DIR}/src/samples")
endif()
if(SOF_HAS_KERNEL_DIR)
	# The kernel mode parts built for the host, as src/kernel/CMakeLists.txt
	# does without Zephyr. Its arch/ and platform/ are replaced by the local
	# sof-utils host runtime above.
	add_subdirectory("${SOF_KERNEL_DIR}/drivers" "${PROJECT_BINARY_DIR}/src/kernel/drivers")
	add_subdirectory("${SOF_KERNEL_DIR}/ipc" "${PROJECT_BINARY_DIR}/src/kernel/ipc")
	add_subdirectory("${SOF_KERNEL_DIR}/lib" "${PROJECT_BINARY_DIR}/src/kernel/lib")
else()
	add_subdirectory("${SOF_SRC_DIR}/src/drivers" "${PROJECT_BINARY_DIR}/src/drivers")
endif()
# The SOF DMA trace was removed from newer SOF trees
if(CONFIG_TRACE AND EXISTS "${SOF_SRC_DIR}/src/trace/CMakeLists.txt")
	add_subdirectory("${SOF_SRC_DIR}/src/trace" "${PROJECT_BINARY_DIR}/src/trace")
endif()

# ring_buffer.c of the DP scheduler defines ring_buffer_module_unbind() without
# a prototype. SOF builds it only for Zephyr, without -Wmissing-prototypes.
set_source_files_properties("${SOF_SRC_DIR}/src/audio/buffers/ring_buffer.c"
	PROPERTIES COMPILE_OPTIONS "-Wno-error=missing-prototypes")

sof_append_relative_path_definitions(sof)
