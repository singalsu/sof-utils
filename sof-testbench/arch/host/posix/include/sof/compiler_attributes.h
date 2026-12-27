/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2019 Intel Corporation. All rights reserved.
 *
 * Author: Karol Trzcinski <karolx.trzcinski@linux.intel.com>
 */

#ifdef __ZEPHYR__

/* Get __sparse_cache and __sparse_force definitions if __CHECKER__ is defined */
#include <zephyr/debug/sparse.h>

#else

#include <zephyr/toolchain.h>

#define __sparse_cache
#define __sparse_force

#endif

#ifndef __section
#define __section(x) __attribute__((section(x)))
#endif

#ifndef COMPILER_FALLTHROUGH
#define COMPILER_FALLTHROUGH __fallthrough
#endif
