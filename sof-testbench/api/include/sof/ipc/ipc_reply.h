/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2026 Intel Corporation. All rights reserved.
 */

/*
 * Testbench copy of SOF src/include/sof/ipc/ipc_reply.h (SOF 6ae9675f8): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */

#ifndef __SOF_IPC_IPC_REPLY_H__
#define __SOF_IPC_IPC_REPLY_H__

#include <ipc/header.h>

struct sof_ipc_reply;

/**
 * \brief reply to an IPC message.
 * @param[in] reply pointer to the reply structure.
 */
void z_impl_ipc_msg_reply(struct sof_ipc_reply *reply);
#define ipc_msg_reply z_impl_ipc_msg_reply

#endif /* __SOF_IPC_IPC_REPLY_H__ */
