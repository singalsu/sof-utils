/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016-2026 Intel Corporation. All rights reserved.
 */

#ifndef __POSIX_ZEPHYR_SPINLOCK_H__
#define __POSIX_ZEPHYR_SPINLOCK_H__

#include <stdint.h>

struct k_spinlock {
};

typedef uint32_t k_spinlock_key_t;

static inline k_spinlock_key_t k_spin_lock(struct k_spinlock *l)
{
	(void)l;
	return 0;
}

static inline void k_spin_unlock(struct k_spinlock *l,
				 k_spinlock_key_t key)
{
	(void)l;
	(void)key;
}

#endif /* __POSIX_ZEPHYR_SPINLOCK_H__ */
