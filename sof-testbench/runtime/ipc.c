// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2018-2026 Intel Corporation. All rights reserved.
//
// Author: Seppo Ingalsuo <seppo.ingalsuo@linux.intel.com>
//         Liam Girdwood <liam.r.girdwood@linux.intel.com>
//         Keyon Jie <yang.jie@linux.intel.com>
//         Ranjani Sridharan <ranjani.sridharan@linux.intel.com>

/*
 * Host IPC of the testbench.
 *
 * The testbench is both the host driver and the DSP. It writes an IPC4
 * message and its payload to ipc->comp_data and calls ipc_cmd(), which
 * performs it with the topology operations of the host runtime (graph.c)
 * and writes the reply back to ipc->comp_data. This file also provides the
 * IPC services SOF modules call: messages to the host, compound message
 * accounting and resource notifications.
 *
 * All IPC runs in the testbench thread, which can reach every core.
 */

/* before the SOF headers: their __unused macro breaks the glibc mutex type */
#ifndef CONFIG_XT_SIMULATOR
#include <pthread.h>
#endif
#include <sof/lib/alloc.h>
#include <zephyr/spinlock.h>
#include <sof/audio/component_ext.h>
#include <sof/ipc/common.h>
#include <sof/ipc/ipc_reply.h>
#include <sof/ipc/msg.h>
#include <sof/ipc/topology.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <ipc/topology.h>
#include <ipc4/error_status.h>
#include <ipc4/handler.h>
#include <ipc4/module.h>
#include <ipc4/notification.h>
#include <ipc4/pipeline.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <platform/platform.h>
#include <platform/lib/mailbox.h>

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "graph.h"

LOG_MODULE_REGISTER(ipc, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(ipc);


/*
 * The message queue: the LL tasks of the cores run in parallel threads and can
 * queue notifications. The host spinlocks are no-ops, so the queue has its own
 * lock. The Xtensa simulator build is single threaded.
 */
#ifndef CONFIG_XT_SIMULATOR
static pthread_mutex_t tb_msg_lock = PTHREAD_MUTEX_INITIALIZER;
#define tb_msg_list_lock()	pthread_mutex_lock(&tb_msg_lock)
#define tb_msg_list_unlock()	pthread_mutex_unlock(&tb_msg_lock)
#else
#define tb_msg_list_lock()	do { } while (0)
#define tb_msg_list_unlock()	do { } while (0)
#endif

/* the trigger tasks of SET_PIPELINE_STATE messages */
static struct {
	atomic_t delayed_reply;		/* trigger tasks still to reply */
	uint32_t delayed_error;		/* error a trigger task reported */
} tb_msg;

int ipc_init(struct sof *sof)
{
	struct ipc *ipc;

	ipc = rzalloc(SOF_MEM_FLAG_USER | SOF_MEM_FLAG_COHERENT, sizeof(*ipc));
	if (!ipc)
		return -ENOMEM;

	/*
	 * The message: its two header words, then a payload of up to a full
	 * message, as a LARGE_CONFIG_GET reply fragment can be.
	 */
	ipc->comp_data = rzalloc(SOF_MEM_FLAG_USER | SOF_MEM_FLAG_COHERENT,
				 sizeof(struct ipc4_message_request) + SOF_IPC_MSG_MAX_SIZE);
	if (!ipc->comp_data) {
		rfree(ipc);
		return -ENOMEM;
	}

	sys_dlist_init(&ipc->msg_list);
	sys_dlist_init(&ipc->comp_list);
	sof->ipc = ipc;

	return 0;
}

void host_ipc_free(struct sof *sof)
{
	struct ipc *ipc = sof->ipc;

	/* drop the messages that were never sent */
	while (!sys_dlist_is_empty(&ipc->msg_list))
		ipc_send_queued_msg();

	rfree(ipc->comp_data);
	rfree(ipc);
	sof->ipc = NULL;
}

/*
 * Messages to the host. Nothing reads them in the testbench: a sent message
 * is dropped, after its callback has run.
 */

void z_impl_ipc_msg_send(struct ipc_msg *msg, void *data, bool high_priority)
{
	struct ipc *ipc = ipc_get();

	tb_msg_list_lock();

	/* copy mailbox data to message if not already copied */
	if (data && msg->tx_size > 0 && msg->tx_size <= SOF_IPC_MSG_MAX_SIZE &&
	    msg->tx_data != data)
		memcpy(msg->tx_data, data, msg->tx_size);

	/* critical notifications are sent right away */
	if (!high_priority && !sys_dnode_is_linked(&msg->list))
		sys_dlist_append(&ipc->msg_list, &msg->list);

	tb_msg_list_unlock();
}

void z_impl_ipc_msg_list_remove(struct ipc_msg *msg)
{
	tb_msg_list_lock();
	if (sys_dnode_is_linked(&msg->list))
		sys_dlist_remove(&msg->list);
	tb_msg_list_unlock();
}

void ipc_send_queued_msg(void)
{
	struct ipc *ipc = ipc_get();
	struct ipc_msg *msg = NULL;

	tb_msg_list_lock();
	if (!sys_dlist_is_empty(&ipc->msg_list)) {
		msg = CONTAINER_OF(sys_dlist_peek_head(&ipc->msg_list), struct ipc_msg, list);
		sys_dlist_remove(&msg->list);
	}
	tb_msg_list_unlock();

	/* outside the lock: the callback can queue a message */
	if (msg && msg->callback)
		msg->callback(msg);
}

bool z_impl_send_resource_notif(uint32_t resource_id, uint32_t event_type,
				uint32_t resource_type, void *data, uint32_t data_size)
{
	LOG_DBG("resource %#x type %u event %u", resource_id, resource_type,
	       event_type);

	return true;
}

/*
 * Compound messages: in SOF, SET_PIPELINE_STATE replies when the trigger tasks
 * it scheduled have run. The schedulers of the testbench run on the thread
 * that sends the messages, after it: the reply cannot wait for them. The
 * trigger tasks reply when they run, at the next LL tick, and an error they
 * report is kept for tb_ipc_delayed_error().
 */

void z_impl_ipc_compound_pre_start(int msg_id)
{
	atomic_add(&tb_msg.delayed_reply, 1);
}

void z_impl_ipc_compound_post_start(uint32_t msg_id, int ret, bool delayed)
{
	if (ret)
		LOG_ERR("failed to process msg %u status %d", msg_id, ret);

	/* no trigger task will reply for this pipeline */
	if (ret || !delayed)
		atomic_sub(&tb_msg.delayed_reply, 1);
}

int z_impl_ipc_wait_for_compound_msg(void)
{
	return IPC4_SUCCESS;
}

void z_impl_ipc_msg_reply(struct sof_ipc_reply *reply)
{
	/* a trigger no message waits for, as the restart after an xrun */
	if (!atomic_get(&tb_msg.delayed_reply))
		return;

	atomic_sub(&tb_msg.delayed_reply, 1);

	if (reply->error < 0) {
		LOG_ERR("pipeline trigger task failed: %d", reply->error);
		tb_msg.delayed_error = IPC4_PIPELINE_STATE_NOT_SET;
	}
}

uint32_t tb_ipc_delayed_error(void)
{
	uint32_t error = tb_msg.delayed_error;

	tb_msg.delayed_error = 0;
	return error;
}

/*
 * Module drivers. There is no firmware manifest on the host: the testbench
 * appends the UUID of the module to its INIT_INSTANCE payload instead.
 */

static const struct comp_driver *tb_ipc_get_drv(const void *uuid)
{
	struct comp_driver_list *drivers = comp_drivers_get();
	struct comp_driver_info *info;
	sys_dnode_t *clist;

	SYS_DLIST_FOR_EACH_NODE(&drivers->list, clist) {
		info = container_of(clist, struct comp_driver_info, list);
		if (!memcmp(info->drv->uid, uuid, SOF_UUID_SIZE))
			return info->drv;
	}

	LOG_ERR("no driver for UUID %pU", uuid);
	return NULL;
}

/*
 * IPC4 messages
 */

/* the payload of a message follows its two header words in ipc->comp_data */
static void *tb_ipc4_payload(void)
{
	return (char *)ipc_get()->comp_data + sizeof(struct ipc4_message_request);
}

static int tb_ipc4_init_module(struct ipc4_message_request *in)
{
	const struct ipc4_module_init_instance *init = (struct ipc4_module_init_instance *)in;
	uint32_t size = init->extension.r.param_block_size * sizeof(uint32_t);
	const unsigned char *data = tb_ipc4_payload();
	const struct comp_driver *drv;

	if (size < sizeof(struct sof_uuid) || size > MAILBOX_HOSTBOX_SIZE)
		return IPC4_MOD_NOT_INITIALIZED;

	/* the module configuration is followed by the module UUID */
	size -= sizeof(struct sof_uuid);
	drv = tb_ipc_get_drv(data + size);
	if (!drv)
		return IPC4_MOD_NOT_INITIALIZED;

	return tb_graph_module_new(init, drv, data, size);
}

static int tb_ipc4_glb_message(struct ipc4_message_request *in)
{
	switch (in->primary.r.type) {
	case SOF_IPC4_GLB_CREATE_PIPELINE:
		return tb_graph_pipeline_new((struct ipc4_pipeline_create *)in);
	case SOF_IPC4_GLB_DELETE_PIPELINE:
		return tb_graph_pipeline_free(((struct ipc4_pipeline_delete *)in)->primary.r.instance_id);
	case SOF_IPC4_GLB_SET_PIPELINE_STATE:
		return tb_graph_set_pipeline_state((struct ipc4_pipeline_set_state *)in,
						   tb_ipc4_payload());
	default:
		LOG_ERR("unsupported global message type %u", (uint32_t)in->primary.r.type);
		return IPC4_UNAVAILABLE;
	}
}

static int tb_ipc4_module_message(struct ipc4_message_request *in, uint32_t *reply_ext)
{
	struct ipc4_module_bind_unbind *bu = (struct ipc4_module_bind_unbind *)in;
	struct ipc4_module_delete_instance *del = (struct ipc4_module_delete_instance *)in;
	struct ipc4_module_large_config *cfg = (struct ipc4_module_large_config *)in;

	switch (in->primary.r.type) {
	case SOF_IPC4_MOD_INIT_INSTANCE:
		return tb_ipc4_init_module(in);
	case SOF_IPC4_MOD_CONFIG_GET:
		return tb_graph_module_config((struct ipc4_module_config *)in, false, reply_ext);
	case SOF_IPC4_MOD_CONFIG_SET:
		return tb_graph_module_config((struct ipc4_module_config *)in, true, reply_ext);
	case SOF_IPC4_MOD_LARGE_CONFIG_GET:
		/* the reply data follows the reply header words */
		return tb_graph_large_config_get(cfg, tb_ipc4_payload(), reply_ext);
	case SOF_IPC4_MOD_LARGE_CONFIG_SET:
		return tb_graph_large_config_set(cfg, tb_ipc4_payload());
	case SOF_IPC4_MOD_BIND:
		return tb_graph_bind(bu);
	case SOF_IPC4_MOD_UNBIND:
		return tb_graph_unbind(bu);
	case SOF_IPC4_MOD_DELETE_INSTANCE:
		if (tb_graph_module_free(IPC4_COMP_ID(del->primary.r.module_id,
						      del->primary.r.instance_id)) < 0)
			return IPC4_INVALID_RESOURCE_ID;
		return IPC4_SUCCESS;
	case SOF_IPC4_MOD_ENTER_MODULE_RESTORE:
	case SOF_IPC4_MOD_EXIT_MODULE_RESTORE:
		return IPC4_UNAVAILABLE;
	default:
		return IPC4_UNKNOWN_MESSAGE_TYPE;
	}
}

void ipc_cmd(struct ipc_cmd_hdr *hdr)
{
	struct ipc *ipc = ipc_get();
	/* a copy: the reply data of some messages overwrites the request */
	struct ipc4_message_request in = *(struct ipc4_message_request *)ipc->comp_data;
	struct ipc4_message_reply reply = {{0}};
	uint32_t reply_ext = in.extension.dat;
	int err;

	LOG_INF("rx\t: %#x|%#x", in.primary.dat, in.extension.dat);


	switch (in.primary.r.msg_tgt) {
	case SOF_IPC4_MESSAGE_TARGET_FW_GEN_MSG:
		err = tb_ipc4_glb_message(&in);
		break;
	case SOF_IPC4_MESSAGE_TARGET_MODULE_MSG:
		err = tb_ipc4_module_message(&in, &reply_ext);
		break;
	default:
		err = IPC4_UNKNOWN_MESSAGE_TYPE;
		break;
	}
	if (err)
		LOG_ERR("ipc4: %#x|%#x failed with err %d", in.primary.dat,
		       in.extension.dat, err);

	if (in.primary.r.rsp != SOF_IPC4_MESSAGE_DIR_MSG_REQUEST)
		return;

	if (ipc_wait_for_compound_msg() != 0)
		err = IPC4_FAILURE;

	reply.primary.r.rsp = SOF_IPC4_MESSAGE_DIR_MSG_REPLY;
	reply.primary.r.msg_tgt = in.primary.r.msg_tgt;
	reply.primary.r.type = in.primary.r.type;
	reply.primary.r.status = err;
	reply.extension.dat = reply_ext;

	LOG_DBG("tx-reply\t: %#x|%#x", reply.primary.dat, reply.extension.dat);
	memcpy(ipc->comp_data, &reply, sizeof(reply));
}
