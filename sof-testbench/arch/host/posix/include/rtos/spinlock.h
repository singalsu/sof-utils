/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 */

#ifndef __POSIX_RTOS_SPINLOCK_H__
#define __POSIX_RTOS_SPINLOCK_H__

#include <zephyr/spinlock.h>

#define trace_lock(__e) do {} while (0)
#define tracev_lock(__e) do {} while (0)

#define spin_lock_dbg(line) do {} while (0)
#define spin_unlock_dbg(line) do {} while (0)

#endif /* __POSIX_RTOS_SPINLOCK_H__ */
