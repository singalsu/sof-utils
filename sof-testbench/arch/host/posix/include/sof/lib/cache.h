/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2019 Intel Corporation. All rights reserved.
 *
 * Author: Tomasz Lauda <tomasz.lauda@linux.intel.com>
 */

/**
 * \file posix/include/sof/lib/cache.h
 * \brief Cache header file
 * \authors Tomasz Lauda <tomasz.lauda@linux.intel.com>
 */

#ifndef __SOF_LIB_CACHE_H__
#define __SOF_LIB_CACHE_H__

#include <errno.h>
#include <stddef.h>

#define DCACHE_LINE_SIZE 64

#ifndef PLATFORM_DCACHE_ALIGN
#define PLATFORM_DCACHE_ALIGN DCACHE_LINE_SIZE
#endif

static inline int sys_cache_data_flush_range(void *addr, size_t size)
{
	(void)addr;
	(void)size;
	return -ENOTSUP;
}

static inline int sys_cache_data_invd_range(void *addr, size_t size)
{
	(void)addr;
	(void)size;
	return -ENOTSUP;
}

static inline int sys_cache_data_flush_and_invd_range(void *addr, size_t size)
{
	(void)addr;
	(void)size;
	return -ENOTSUP;
}

static inline int sys_cache_instr_invd_range(void *addr, size_t size)
{
	(void)addr;
	(void)size;
	return -ENOTSUP;
}

#endif /* __SOF_LIB_CACHE_H__ */
