/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 */

/* The global state of the testbench host runtime */

#ifndef __POSIX_SOF_SOF_H__
#define __POSIX_SOF_SOF_H__

struct comp_driver_list;
struct ipc;

struct sof {
	/* IPC state, see runtime/ipc.c */
	struct ipc *ipc;
	/* registered component drivers */
	struct comp_driver_list *comp_drivers;
};

struct sof *sof_get(void);

#endif /* __POSIX_SOF_SOF_H__ */
