/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 */

/*
 * Testbench copy of SOF src/include/sof/schedule/ll_schedule.h (SOF 6ae9675f8): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */

/**
 * @file sof/schedule/ll_schedule.h
 * @brief Low-Latency (LL) timer and DMA-driven deterministic task scheduler interface.
 * @ingroup scheduling_api
 *
 * Delayed or scheduled work. Work runs in the same context as its timer
 * or DMA interrupt source. It executes deterministically and must not sleep or wait.
 */

#ifndef __SOF_SCHEDULE_LL_SCHEDULE_H__
#define __SOF_SCHEDULE_LL_SCHEDULE_H__

#include <sof/schedule/task.h>
#include <zephyr/logging/log.h>
#include <stdint.h>

struct ll_schedule_domain;
struct sof_uuid_entry;

/* LL scheduler period: one testbench tick */
#if defined(CONFIG_AMD)
#define LL_TIMER_PERIOD_US	500ULL
#else
#define LL_TIMER_PERIOD_US	1000ULL
#endif

/* the host scheduler has no timer domain, the testbench passes NULL */
int scheduler_init_ll(struct ll_schedule_domain *domain);

int schedule_task_init_ll(struct task *task,
			  const struct sof_uuid_entry *uid, uint16_t type,
			  int16_t priority, enum task_state (*run)(void *data),
			  void *data, uint16_t core, uint32_t flags);

#endif /* __SOF_SCHEDULE_LL_SCHEDULE_H__ */
