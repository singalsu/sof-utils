/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2022-2026 Intel Corporation. All rights reserved.
 */

#ifndef __POSIX_ZEPHYR_KERNEL_H__
#define __POSIX_ZEPHYR_KERNEL_H__

#include <stdbool.h>
#include <stdint.h>
#include <zephyr/spinlock.h>

#ifdef __ZEPHYR__
#error "This file should only be included in host builds."
#endif

typedef uint32_t k_ticks_t;

typedef struct {
	k_ticks_t ticks;
} k_timeout_t;

#define Z_TIMEOUT_TICKS(t) ((k_timeout_t) { .ticks = (t) })
#define K_FOREVER ((k_timeout_t) { .ticks = 0xffffffff })

struct k_thread;

static inline bool k_thread_is_user_thread(const struct k_thread *thread)
{
	(void)thread;
	return false;
}

struct k_heap {
	int unused;
};

#define K_MUTEX_DEFINE(name) struct k_mutex name

struct k_mutex {
	struct k_spinlock lock;
	k_spinlock_key_t key;
};

static inline int k_mutex_init(struct k_mutex *mutex)
{
	(void)mutex;
	return 0;
}

static inline int k_mutex_lock(struct k_mutex *mutex, k_timeout_t timeout)
{
	(void)timeout;
	mutex->key = k_spin_lock(&mutex->lock);
	return 0;
}

static inline int k_mutex_unlock(struct k_mutex *mutex)
{
	k_spin_unlock(&mutex->lock, mutex->key);
	return 0;
}

#endif /* __POSIX_ZEPHYR_KERNEL_H__ */
