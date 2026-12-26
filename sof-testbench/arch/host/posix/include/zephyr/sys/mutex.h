/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2022-2026 Intel Corporation. All rights reserved.
 */

#ifndef __POSIX_ZEPHYR_SYS_MUTEX_H__
#define __POSIX_ZEPHYR_SYS_MUTEX_H__

#include <zephyr/kernel.h>

struct sys_mutex {
};

#define SYS_MUTEX_DEFINE(name) \
	struct sys_mutex name

static inline void sys_mutex_init(struct sys_mutex *mutex)
{
	(void)mutex;
}

static inline int sys_mutex_lock(struct sys_mutex *mutex, k_timeout_t timeout)
{
	(void)mutex;
	(void)timeout;
	return 0;
}

static inline int sys_mutex_unlock(struct sys_mutex *mutex)
{
	(void)mutex;
	return 0;
}

#endif /* __POSIX_ZEPHYR_SYS_MUTEX_H__ */
