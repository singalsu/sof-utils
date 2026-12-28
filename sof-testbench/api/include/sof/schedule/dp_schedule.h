/* SPDX-License-Identifier: BSD-3-Clause */

/*
 * Testbench copy of SOF src/include/sof/schedule/dp_schedule.h (SOF 6ae9675f8): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */
/*
 * Copyright(c) 2023 Intel Corporation. All rights reserved.
 *
 * Author: Marcin Szkudlinski
 */

/**
 * @file sof/schedule/dp_schedule.h
 * @brief Data Processing (DP) preemptible worker thread scheduler.
 * @ingroup scheduling_api
 *
 * The Data Processing (DP) scheduler manages compute-intensive audio processing
 * tasks by assigning a dedicated preemptible Zephyr thread to each SOF task.
 *
 * ### Key Architectural Properties
 * - **Preemptible Execution**: Each DP task executes in its own Zephyr thread at a priority
 *   lower than the hard real-time Low-Latency (LL) scheduler thread.
 * - **LL-Synchronized Evaluation**: At the end of each Low-Latency tick, `scheduler_dp_ll_tick()`
 *   evaluates all queued DP tasks. If a task's sources contain enough audio data and its sinks
 *   have sufficient buffer space, its deadline is calculated and applied to the Zephyr thread
 *   via `k_thread_absolute_deadline_set()`.
 * - **Task States & Return Values**:
 *   - @ref SOF_TASK_STATE_RESCHEDULE : Task completed a data chunk and requests rescheduling next period.
 *   - @ref SOF_TASK_STATE_COMPLETED : Task completed processing and self-terminates until triggered again.
 *   - @ref SOF_TASK_STATE_CANCEL : Task was cancelled and will be removed from the active queue.
 */

#ifndef __SOF_SCHEDULE_DP_SCHEDULE_H__
#define __SOF_SCHEDULE_DP_SCHEDULE_H__

#include <zephyr/sys/util.h>
#include <sof/schedule/task.h>
#include <ipc4/base_fw.h>
#include <stddef.h>
#include <stdint.h>

struct processing_module;
struct sof_uuid_entry;
struct vregion;

int scheduler_dp_init(void);

struct comp_driver;
struct comp_dev;

/* The objects of a DP module that its creator holds. */
struct scheduler_dp_module {
	struct processing_module *mod;	/**< the module */
	struct comp_dev *dev;		/**< its component */
	const struct comp_driver *drv;	/**< its driver */
	struct vregion *vreg;		/**< its region, NULL if it has none */
	uint32_t comp_id;		/**< component ID from the request */
	uint16_t core;			/**< core from the request */
};

int scheduler_dp_task_init(struct task **task,
			   const struct sof_uuid_entry *uid,
			   const struct task_ops *ops,
			   const struct scheduler_dp_module *dpm,
			   size_t stack_size,
			   uint32_t options);

/* run the DP tasks whose data is ready, once per LL tick */
void scheduler_dp_ll_tick(void);

void scheduler_get_task_info_dp(struct scheduler_props *scheduler_props,
				uint32_t *data_off_size);

enum {
	DP_TASK_EVENT_PROCESS	= BIT(0),	/* Need to process data */
	DP_TASK_EVENT_CANCEL	= BIT(1),	/* Thread cancellation */
	DP_TASK_EVENT_IPC	= BIT(2),	/* IPC message */
	DP_TASK_EVENT_IPC_DONE	= BIT(3),	/* IPC processing has completed. */
};

#endif /* __SOF_SCHEDULE_DP_SCHEDULE_H__ */
