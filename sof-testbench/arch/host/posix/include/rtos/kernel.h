/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2022 Intel Corporation. All rights reserved.
 *
 * Author: Jyri Sarha <jyri.sarha@intel.com>
 */

#ifndef __POSIX_RTOS_KERNEL_H__
#define __POSIX_RTOS_KERNEL_H__

#include <zephyr/kernel.h>

static inline bool thread_is_userspace(struct k_thread *thread)
{
	return k_thread_is_user_thread(thread);
}

#endif /* __POSIX_RTOS_KERNEL_H__ */
