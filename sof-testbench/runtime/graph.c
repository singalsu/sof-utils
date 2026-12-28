// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * Topology operations of the testbench host runtime: the pipelines, the
 * modules, the buffers that bind them and the pipeline states, as requested
 * by the IPC4 messages of runtime/ipc.c. Also the lookup, format and buffer
 * helpers that SOF modules call.
 *
 * Everything runs in the testbench IPC thread, which can reach every core,
 * so nothing is passed to another core.
 */

#include <sof/lib/alloc.h>
#include <sof/audio/audio_buffer.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component_ext.h>
#include <sof/audio/pipeline.h>
#include <sof/audio/ring_buffer.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/ipc/common.h>
#include <sof/ipc/msg.h>
#include <sof/ipc/topology.h>
#include <sof/lib/cpu.h>
#include <zephyr/sys/dlist.h>
#include <sof/schedule/ll_schedule.h>
#include <ipc/stream.h>
#include <ipc4/base-config.h>
#include <ipc4/error_status.h>
#include <ipc4/handler.h>
#include <ipc4/module.h>
#include <ipc4/notification.h>
#include <ipc4/pipeline.h>
#include <zephyr/logging/log.h>

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "graph.h"

LOG_MODULE_DECLARE(ipc, CONFIG_SOF_LOG_LEVEL);

/*
 * Lookups
 */

struct ipc_comp_dev *ipc_get_comp_dev(struct ipc *ipc, uint16_t type, uint32_t id)
{
	struct ipc_comp_dev *icd;
	sys_dnode_t *clist;

	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		icd = container_of(clist, struct ipc_comp_dev, list);
		if (icd->id == id && (type == icd->type || type == COMP_TYPE_ANY))
			return icd;
	}

	return NULL;
}

int32_t ipc_comp_pipe_id(const struct ipc_comp_dev *icd)
{
	switch (icd->type) {
	case COMP_TYPE_COMPONENT:
		return dev_comp_pipe_id(icd->cd);
	case COMP_TYPE_BUFFER:
		return buffer_pipeline_id(icd->cb);
	case COMP_TYPE_PIPELINE:
		return icd->pipeline->pipeline_id;
	default:
		return -EINVAL;
	}
}

struct ipc_comp_dev *ipc_get_comp_by_ppl_id(struct ipc *ipc, uint16_t type, uint32_t ppl_id,
					    uint32_t ignore_remote)
{
	struct ipc_comp_dev *icd;
	sys_dnode_t *clist;

	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		icd = container_of(clist, struct ipc_comp_dev, list);
		if (icd->type != type)
			continue;

		/* the ID of a pipeline is its pipeline ID */
		if (type == COMP_TYPE_PIPELINE ? icd->id == ppl_id :
		    ipc_comp_pipe_id(icd) == ppl_id)
			return icd;
	}

	return NULL;
}

/* the first or last component of a pipeline in direction @dir */
struct ipc_comp_dev *ipc_get_ppl_comp(struct ipc *ipc, uint32_t pipeline_id, int dir)
{
	struct ipc_comp_dev *next_ppl_icd = NULL;
	sys_dnode_t *clist, *blist;
	struct comp_buffer *buffer;
	struct comp_dev *buff_comp;
	struct ipc_comp_dev *icd;

	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		icd = container_of(clist, struct ipc_comp_dev, list);
		if (icd->type != COMP_TYPE_COMPONENT || dev_comp_pipe_id(icd->cd) != pipeline_id)
			continue;

		sys_dlist_t *buffer_list = comp_buffer_list(icd->cd, dir);
		bool last_in_pipeline = true;

		if (sys_dlist_is_empty(buffer_list))
			return icd;

		SYS_DLIST_FOR_EACH_NODE(buffer_list, blist) {
			buffer = buffer_from_list(blist, dir);
			buff_comp = buffer_get_comp(buffer, dir);
			if (buff_comp && dev_comp_pipe_id(buff_comp) == pipeline_id)
				last_in_pipeline = false;
		}

		if (last_in_pipeline)
			next_ppl_icd = icd;
	}

	return next_ppl_icd;
}

struct comp_dev *ipc4_get_comp_dev(uint32_t comp_id)
{
	struct ipc_comp_dev *icd = ipc_get_comp_by_id(ipc_get(), comp_id);

	return icd ? icd->cd : NULL;
}

/*
 * Messages and notifications to the host
 */

struct ipc_msg *ipc_msg_w_ext_init(struct k_heap *heap, uint32_t header, uint32_t extension,
				   uint32_t size)
{
	struct ipc_msg *msg;

	msg = rzalloc(SOF_MEM_FLAG_USER, sizeof(*msg));
	if (!msg)
		return NULL;

	if (size) {
		msg->tx_data = rzalloc(SOF_MEM_FLAG_USER, size);
		if (!msg->tx_data) {
			rfree(msg);
			return NULL;
		}
	}

	msg->header = header;
	msg->extension = extension;
	msg->tx_size = size;
	sys_dnode_init(&msg->list);

	return msg;
}

void ipc_build_stream_posn(struct sof_ipc_stream_posn *posn, uint32_t type, uint32_t id)
{
	memset(posn, 0, sizeof(*posn));
}

/* nothing reads notifications in the testbench */
void send_mixer_underrun_notif_msg(uint32_t resource_id, uint32_t eos_flag, uint32_t data_mixed,
				   uint32_t expected_data_mixed)
{
}

void send_process_data_error_notif_msg(uint32_t resource_id, uint32_t error_code)
{
}

/*
 * Audio formats
 */

void ipc4_audio_format_to_stream_params(const struct ipc4_audio_format *audio_fmt,
					struct sof_ipc_stream_params *params)
{
	enum sof_ipc_frame frame_fmt, valid_fmt;
	int i;

	memset(params, 0, sizeof(*params));
	params->channels = audio_fmt->channels_count;
	params->rate = audio_fmt->sampling_frequency;
	params->sample_container_bytes = audio_fmt->depth / 8;
	params->sample_valid_bytes = audio_fmt->valid_bit_depth / 8;
	params->buffer_fmt = audio_fmt->interleaving_style;

	audio_stream_fmt_conversion(audio_fmt->depth, audio_fmt->valid_bit_depth,
				    &frame_fmt, &valid_fmt, audio_fmt->s_type);
	params->frame_fmt = frame_fmt;

	for (i = 0; i < SOF_IPC_MAX_CHANNELS; i++)
		params->chmap[i] = (audio_fmt->ch_map >> i * 4) & 0xf;
}

void ipc4_base_module_cfg_to_stream_params(const struct ipc4_base_module_cfg *base_cfg,
					   struct sof_ipc_stream_params *params)
{
	/* this clears params, set the buffer size after it */
	ipc4_audio_format_to_stream_params(&base_cfg->audio_fmt, params);
	params->buffer.size = base_cfg->obs * 2;
}

void ipc4_update_buffer_format(struct comp_buffer *buf_c, const struct ipc4_audio_format *fmt)
{
	enum sof_ipc_frame valid_fmt, frame_fmt;
	int i;

	audio_stream_set_channels(&buf_c->stream, fmt->channels_count);
	audio_stream_set_rate(&buf_c->stream, fmt->sampling_frequency);
	audio_stream_fmt_conversion(fmt->depth, fmt->valid_bit_depth, &frame_fmt, &valid_fmt,
				    fmt->s_type);
	audio_stream_set_frm_fmt(&buf_c->stream, frame_fmt);
	audio_stream_set_valid_fmt(&buf_c->stream, valid_fmt);
	audio_stream_set_buffer_fmt(&buf_c->stream, fmt->interleaving_style);

	for (i = 0; i < SOF_IPC_MAX_CHANNELS; i++)
		audio_buffer_set_chmap(&buf_c->audio_buffer, i, (fmt->ch_map >> i * 4) & 0xf);

	audio_buffer_set_hw_params_configured(&buf_c->audio_buffer);
}

void ipc4_update_source_format(struct sof_source *source, const struct ipc4_audio_format *fmt)
{
	enum sof_ipc_frame valid_fmt, frame_fmt;

	source_set_channels(source, fmt->channels_count);
	source_set_rate(source, fmt->sampling_frequency);
	audio_stream_fmt_conversion(fmt->depth, fmt->valid_bit_depth, &frame_fmt, &valid_fmt,
				    fmt->s_type);
	source_set_frm_fmt(source, frame_fmt);
	source_set_valid_fmt(source, valid_fmt);
	source_set_buffer_fmt(source, fmt->interleaving_style);
}

void ipc4_update_sink_format(struct sof_sink *sink, const struct ipc4_audio_format *fmt)
{
	enum sof_ipc_frame valid_fmt, frame_fmt;

	sink_set_channels(sink, fmt->channels_count);
	sink_set_rate(sink, fmt->sampling_frequency);
	audio_stream_fmt_conversion(fmt->depth, fmt->valid_bit_depth, &frame_fmt, &valid_fmt,
				    fmt->s_type);
	sink_set_frm_fmt(sink, frame_fmt);
	sink_set_valid_fmt(sink, valid_fmt);
	sink_set_buffer_fmt(sink, fmt->interleaving_style);
}

/*
 * Buffers
 */

struct comp_buffer *buffer_new(struct mod_alloc_ctx *alloc, const struct sof_ipc_buffer *desc,
			       bool is_shared)
{
	struct comp_buffer *buffer;

	buffer = buffer_alloc(alloc, desc->size, desc->flags, PLATFORM_DCACHE_ALIGN, is_shared);
	if (!buffer)
		return NULL;

	buffer->stream.runtime_stream_params.id = desc->comp.id;
	buffer->stream.runtime_stream_params.pipeline_id = desc->comp.pipeline_id;
	buffer->core = desc->comp.core;

	return buffer;
}

static void comp_update_params(uint32_t flag, struct sof_ipc_stream_params *params,
			       struct comp_buffer *buffer)
{
	if (flag & BUFF_PARAMS_FRAME_FMT)
		params->frame_fmt = audio_stream_get_frm_fmt(&buffer->stream);
	if (flag & BUFF_PARAMS_BUFFER_FMT)
		params->buffer_fmt = audio_stream_get_buffer_fmt(&buffer->stream);
	if (flag & BUFF_PARAMS_CHANNELS)
		params->channels = audio_stream_get_channels(&buffer->stream);
	if (flag & BUFF_PARAMS_RATE)
		params->rate = audio_stream_get_rate(&buffer->stream);
}

/* apply @params to the buffers of @dev, except the parameters in @flag */
int comp_verify_params(struct comp_dev *dev, uint32_t flag, struct sof_ipc_stream_params *params)
{
	sys_dlist_t *source_list = comp_buffer_list(dev, PPL_DIR_UPSTREAM);
	sys_dlist_t *sink_list = comp_buffer_list(dev, PPL_DIR_DOWNSTREAM);
	struct comp_buffer *buf;

	if (!params)
		return -EINVAL;

	if (sys_dlist_is_empty(source_list) != sys_dlist_is_empty(sink_list)) {
		/* a component at an end of the stream */
		buf = sys_dlist_is_empty(sink_list) ? comp_dev_get_first_data_producer(dev) :
						 comp_dev_get_first_data_consumer(dev);
		comp_update_params(flag, params, buf);
		buffer_set_params(buf, params, BUFFER_UPDATE_FORCE);
		component_set_nearest_period_frames(dev, audio_stream_get_rate(&buf->stream));
	} else if (!sys_dlist_is_empty(source_list)) {
		if (dev->direction == PPL_DIR_DOWNSTREAM) {
			comp_dev_for_each_consumer(dev, buf) {
				comp_update_params(flag, params, buf);
				buffer_set_params(buf, params, BUFFER_UPDATE_FORCE);
			}
		} else {
			comp_dev_for_each_producer(dev, buf) {
				comp_update_params(flag, params, buf);
				buffer_set_params(buf, params, BUFFER_UPDATE_FORCE);
			}
		}
		buf = comp_dev_get_first_data_consumer(dev);
		component_set_nearest_period_frames(dev, audio_stream_get_rate(&buf->stream));
	}

	return 0;
}

static int tb_buffer_connect(struct comp_dev *comp, struct comp_buffer *buffer, uint32_t dir)
{
	/* a buffer between cores, or a component of a pipeline on another core */
	if (buffer->core != comp->ipc_config.core) {
		buffer->audio_buffer.is_shared = true;
		if (!comp->is_shared)
			comp_make_shared(comp);
	}
	if (comp_ppl_core(comp) != comp->ipc_config.core && !comp->is_shared)
		comp_make_shared(comp);

	return pipeline_connect(comp, buffer, dir);
}

/*
 * Pipelines
 */

static int tb_core_check(uint32_t core)
{
	/* the simulated cores, within the cores the testbench is built for */
	if (core >= CONFIG_CORE_COUNT || core >= (uint32_t)arch_cpu_num_cores())
		return -EINVAL;

	/* the cores are threads, started on first use */
	cpu_enable_core(core);

	return 0;
}

int tb_graph_pipeline_new(const struct ipc4_pipeline_create *desc)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *ipc_pipe;
	struct pipeline *pipe;

	if (tb_core_check(desc->extension.r.core_id) < 0)
		return IPC4_INVALID_CORE_ID;

	if (ipc_get_pipeline_by_id(ipc, desc->primary.r.instance_id))
		return IPC4_INVALID_RESOURCE_ID;

	pipe = pipeline_new(NULL, desc->primary.r.instance_id, desc->primary.r.ppl_priority, 0,
			    NULL);
	if (!pipe)
		return IPC4_OUT_OF_MEMORY;

	pipe->time_domain = SOF_TIME_DOMAIN_TIMER;
	pipe->period = LL_TIMER_PERIOD_US;
	pipe->sched_id = 0xFFFFFFFF;
	pipe->core = desc->extension.r.core_id;
	pipe->attributes = desc->extension.r.attributes;

	ipc_pipe = rzalloc(SOF_MEM_FLAG_USER, sizeof(*ipc_pipe));
	if (!ipc_pipe) {
		pipeline_free(pipe);
		return IPC4_OUT_OF_MEMORY;
	}

	ipc_pipe->pipeline = pipe;
	ipc_pipe->type = COMP_TYPE_PIPELINE;
	ipc_pipe->id = desc->primary.r.instance_id;
	ipc_pipe->core = desc->extension.r.core_id;
	sys_dlist_append(&ipc->comp_list, &ipc_pipe->list);

	return IPC4_SUCCESS;
}

/* free the modules of a pipeline and the buffers that bind them */
static int tb_pipeline_modules_free(uint32_t pipeline_id)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *icd;
	sys_dnode_t *clist;

	/* a rejected deletion leaves the pipeline as it is */
	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		icd = container_of(clist, struct ipc_comp_dev, list);
		if (icd->type == COMP_TYPE_COMPONENT && dev_comp_pipe_id(icd->cd) == pipeline_id &&
		    icd->cd->state != COMP_STATE_READY)
			return IPC4_INVALID_RESOURCE_STATE;
	}

	while ((icd = ipc_get_comp_by_ppl_id(ipc, COMP_TYPE_COMPONENT, pipeline_id, 0))) {
		struct comp_buffer *buffer, *safe;

		comp_dev_for_each_consumer_safe(icd->cd, buffer, safe) {
			pipeline_disconnect(icd->cd, buffer, PPL_CONN_DIR_COMP_TO_BUFFER);
			if (!comp_buffer_get_sink_component(buffer))
				buffer_free(buffer);
		}

		comp_dev_for_each_producer_safe(icd->cd, buffer, safe) {
			pipeline_disconnect(icd->cd, buffer, PPL_CONN_DIR_BUFFER_TO_COMP);
			if (!comp_buffer_get_source_component(buffer))
				buffer_free(buffer);
		}

		if (tb_graph_module_free(icd->id))
			return IPC4_INVALID_RESOURCE_STATE;
	}

	return IPC4_SUCCESS;
}

int tb_graph_pipeline_free(uint32_t pipeline_id)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *ipc_pipe;
	struct pipeline *pipe;
	int ret;

	ipc_pipe = ipc_get_pipeline_by_id(ipc, pipeline_id);
	if (!ipc_pipe)
		return IPC4_INVALID_RESOURCE_ID;

	ret = tb_pipeline_modules_free(ipc_pipe->pipeline->pipeline_id);
	if (ret != IPC4_SUCCESS)
		return ret;

	pipe = ipc_pipe->pipeline;
	sys_dlist_remove(&ipc_pipe->list);
	rfree(ipc_pipe);

	return pipeline_free(pipe) < 0 ? IPC4_INVALID_RESOURCE_STATE : IPC4_SUCCESS;
}

/* set the direction of the components of a pipeline from their sources */
static int tb_pipeline_update_direction(uint32_t pipeline_id)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *icd;
	sys_dnode_t *clist;
	struct comp_dev *src;

	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		icd = container_of(clist, struct ipc_comp_dev, list);
		if (icd->type != COMP_TYPE_COMPONENT || dev_comp_pipe_id(icd->cd) != pipeline_id ||
		    icd->cd->direction_set || sys_dlist_is_empty(&icd->cd->bsource_list))
			continue;

		src = comp_buffer_get_source_component(comp_dev_get_first_data_producer(icd->cd));
		if (!src->direction_set)
			return -EINVAL;

		icd->cd->direction = src->direction;
		icd->cd->direction_set = true;
	}

	return 0;
}

/* find the source, sink and scheduling components of a pipeline */
static int tb_pipeline_complete(uint32_t pipeline_id, uint32_t cmd)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *ipc_pipe, *src, *sink, *sched;
	struct pipeline *p;

	ipc_pipe = ipc_get_pipeline_by_id(ipc, pipeline_id);
	if (!ipc_pipe)
		return -EINVAL;
	p = ipc_pipe->pipeline;

	if (cmd != SOF_IPC4_PIPELINE_STATE_RESET && tb_pipeline_update_direction(pipeline_id) < 0)
		return -EINVAL;

	src = ipc_get_ppl_src_comp(ipc, p->pipeline_id);
	sink = ipc_get_ppl_sink_comp(ipc, p->pipeline_id);
	if (!src || !sink)
		return -EINVAL;

	sched = ipc_get_comp_by_id(ipc, p->sched_id);
	if (!sched)
		sched = sink;
	if (sched->core != ipc_pipe->core)
		return -EINVAL;

	p->sched_comp = sched->cd;

	return pipeline_complete(p, src->cd, sink->cd);
}

/* the component at the host end of a pipeline */
static struct ipc_comp_dev *tb_pipeline_host_dev(struct pipeline *p)
{
	struct comp_dev *source = p->source_comp;
	struct comp_dev *sink = p->sink_comp;

	if (!source || !sink)
		return NULL;

	if (!source->direction_set && sink->direction_set) {
		source->direction = sink->direction;
		source->direction_set = true;
	}
	if (!sink->direction_set && source->direction_set) {
		sink->direction = source->direction;
		sink->direction_set = true;
	}

	return ipc_get_comp_by_id(ipc_get(), source->direction == SOF_IPC_STREAM_PLAYBACK ?
				  source->ipc_config.id : sink->ipc_config.id);
}

static int tb_pipeline_prepare(struct ipc_comp_dev *ppl_icd, uint32_t cmd)
{
	struct pipeline *p = ppl_icd->pipeline;
	struct ipc_comp_dev *host;
	int ret = 0;

	switch (cmd) {
	case SOF_IPC4_PIPELINE_STATE_RUNNING:
		if (p->source_comp && p->source_comp->expect_eos)
			return IPC4_INVALID_REQUEST;

		switch (p->status) {
		case COMP_STATE_ACTIVE:
		case COMP_STATE_PAUSED:
			break;
		case COMP_STATE_READY:
			host = tb_pipeline_host_dev(p);
			if (!host)
				return IPC4_INVALID_RESOURCE_ID;

			ret = pipeline_prepare(host->cd->pipeline, host->cd);
			if (ret < 0)
				pipeline_reset(host->cd->pipeline, host->cd);
			break;
		default:
			return IPC4_INVALID_REQUEST;
		}
		break;
	case SOF_IPC4_PIPELINE_STATE_RESET:
		switch (p->status) {
		case COMP_STATE_INIT:
			ret = tb_pipeline_complete(ppl_icd->id, cmd);
			break;
		case COMP_STATE_READY:
		case COMP_STATE_ACTIVE:
		case COMP_STATE_PAUSED:
			break;
		default:
			return IPC4_INVALID_REQUEST;
		}
		break;
	case SOF_IPC4_PIPELINE_STATE_PAUSED:
		if (p->status == COMP_STATE_INIT)
			ret = tb_pipeline_complete(ppl_icd->id, cmd);
		break;
	case SOF_IPC4_PIPELINE_STATE_EOS:
		if (p->status != COMP_STATE_ACTIVE)
			return IPC4_INVALID_REQUEST;
		pipeline_set_eos(p, true);
		/* any other state change clears the end of stream */
		return 0;
	default:
		return IPC4_INVALID_REQUEST;
	}

	if (ret < 0)
		return IPC4_INVALID_REQUEST;

	pipeline_set_eos(p, false);

	return ret;
}

static int tb_pipeline_trigger(struct ipc_comp_dev *ppl_icd, uint32_t cmd, bool *delayed)
{
	struct pipeline *p = ppl_icd->pipeline;
	struct ipc_comp_dev *host;
	int trigger;
	int ret;

	if (p->status == COMP_STATE_INIT)
		return 0;

	host = tb_pipeline_host_dev(p);
	if (!host)
		return IPC4_INVALID_RESOURCE_ID;

	switch (cmd) {
	case SOF_IPC4_PIPELINE_STATE_RUNNING:
		switch (p->status) {
		case COMP_STATE_ACTIVE:
			return 0;
		case COMP_STATE_READY:
		case COMP_STATE_PREPARE:
			trigger = COMP_TRIGGER_PRE_START;
			break;
		case COMP_STATE_PAUSED:
			trigger = COMP_TRIGGER_PRE_RELEASE;
			break;
		default:
			return IPC4_INVALID_REQUEST;
		}
		break;
	case SOF_IPC4_PIPELINE_STATE_RESET:
		if (p->status != COMP_STATE_ACTIVE && p->status != COMP_STATE_PAUSED)
			return 0;
		trigger = COMP_TRIGGER_STOP;
		break;
	case SOF_IPC4_PIPELINE_STATE_PAUSED:
		if (p->status == COMP_STATE_INIT || p->status == COMP_STATE_READY ||
		    p->status == COMP_STATE_PAUSED)
			return 0;
		trigger = COMP_TRIGGER_PAUSE;
		break;
	case SOF_IPC4_PIPELINE_STATE_EOS:
		return 0;
	default:
		return IPC4_INVALID_REQUEST;
	}

	ret = pipeline_trigger(host->cd->pipeline, host->cd, trigger);
	if (ret < 0)
		return IPC4_PIPELINE_STATE_NOT_SET;

	if (ret == PPL_STATUS_SCHEDULED) {
		*delayed = true;
		return 0;
	}

	if (trigger == COMP_TRIGGER_STOP && pipeline_reset(host->cd->pipeline, host->cd) < 0)
		return IPC4_INVALID_REQUEST;

	return ret;
}

int tb_graph_set_pipeline_state(const struct ipc4_pipeline_set_state *state,
				const struct ipc4_pipeline_set_state_data *ppl_data)
{
	uint32_t cmd = state->primary.r.ppl_state;
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *ppl_icd;
	const uint32_t *ppl_id;
	uint32_t ppl_count;
	uint32_t id;
	uint32_t i;
	int ret;

	if (state->extension.r.multi_ppl) {
		/* the IDs follow the request header in the message */
		if (ppl_data->pipelines_count >
		    (SOF_IPC_MSG_MAX_SIZE - sizeof(*ppl_data)) / sizeof(ppl_data->ppl_id[0]))
			return IPC4_ERROR_INVALID_PARAM;
		ppl_count = ppl_data->pipelines_count;
		ppl_id = ppl_data->ppl_id;
	} else {
		id = state->primary.r.ppl_id;
		ppl_count = 1;
		ppl_id = &id;
	}

	/* prepare all the pipelines, then trigger them */
	for (i = 0; i < ppl_count; i++) {
		ppl_icd = ipc_get_pipeline_by_id(ipc, ppl_id[i]);
		if (!ppl_icd)
			return IPC4_INVALID_RESOURCE_ID;

		ret = tb_pipeline_prepare(ppl_icd, cmd);
		if (ret)
			return ret;
	}

	for (i = 0; i < ppl_count; i++) {
		bool delayed = false;

		ppl_icd = ipc_get_pipeline_by_id(ipc, ppl_id[i]);
		if (!ppl_icd)
			return IPC4_INVALID_RESOURCE_ID;

		ipc_compound_pre_start(state->primary.r.type);
		ret = tb_pipeline_trigger(ppl_icd, cmd, &delayed);
		ipc_compound_post_start(state->primary.r.type, ret, delayed);
		if (ret)
			return ret;
	}

	return IPC4_SUCCESS;
}

/*
 * Modules
 */

int tb_graph_module_new(const struct ipc4_module_init_instance *init,
			const struct comp_driver *drv, const unsigned char *data, uint32_t size)
{
	uint32_t comp_id = IPC4_COMP_ID(init->primary.r.module_id, init->primary.r.instance_id);
	const struct ipc_config_process spec = { .data = data, .size = size, };
	struct ipc *ipc = ipc_get();
	struct comp_ipc_config config = { 0 };
	struct ipc_comp_dev *ppl, *icd;
	struct comp_dev *dev;

	if (ipc_get_comp_by_id(ipc, comp_id))
		return IPC4_INVALID_RESOURCE_ID;

	if (tb_core_check(init->extension.r.core_id) < 0)
		return IPC4_INVALID_CORE_ID;

	config.id = comp_id;
	config.pipeline_id = init->extension.r.ppl_instance_id;
	config.core = init->extension.r.core_id;
	config.ppl_core = config.core;
	config.ipc_config_size = size;
	config.ipc_extended_init = init->extension.r.extended_init;
	config.proc_domain = init->extension.r.proc_domain ? COMP_PROCESSING_DOMAIN_DP :
							       COMP_PROCESSING_DOMAIN_LL;

	if (config.pipeline_id != IPC4_INVALID_PIPELINE_ID) {
		ppl = ipc_get_pipeline_by_id(ipc, config.pipeline_id);
		if (!ppl)
			return IPC4_MOD_NOT_INITIALIZED;
		config.ppl_core = ppl->core;
	}

	if (!drv->ops.create)
		return IPC4_MOD_NOT_INITIALIZED;

	dev = drv->type == SOF_COMP_MODULE_ADAPTER ? drv->ops.create(drv, &config, &spec) :
						     drv->ops.create(drv, &config, data);
	if (!dev)
		return IPC4_MOD_NOT_INITIALIZED;

	sys_dlist_init(&dev->bsource_list);
	sys_dlist_init(&dev->bsink_list);

	icd = rzalloc(SOF_MEM_FLAG_USER, sizeof(*icd));
	if (!icd) {
		comp_free(dev);
		return IPC4_OUT_OF_MEMORY;
	}

	icd->cd = dev;
	icd->type = COMP_TYPE_COMPONENT;
	icd->core = config.core;
	icd->id = comp_id;
	sys_dlist_append(&ipc->comp_list, &icd->list);

	comp_update_ibs_obs_cpc(dev);

	return IPC4_SUCCESS;
}

int tb_graph_module_free(uint32_t comp_id)
{
	struct ipc *ipc = ipc_get();
	struct comp_buffer *buffer, *safe;
	struct ipc_comp_dev *icd;
	sys_dnode_t *clist;
	struct comp_dev *cd;

	icd = ipc_get_comp_by_id(ipc, comp_id);
	if (!icd)
		return -ENODEV;

	cd = icd->cd;
	if (cd->state != COMP_STATE_READY)
		return -EINVAL;

	/* detach the buffers, their other ends free them */
	comp_dev_for_each_producer_safe(cd, buffer, safe) {
		comp_buffer_set_sink_component(buffer, NULL);
		comp_buffer_reset_sink_list(buffer);
	}
	comp_dev_for_each_consumer_safe(cd, buffer, safe) {
		comp_buffer_set_source_component(buffer, NULL);
		comp_buffer_reset_source_list(buffer);
	}

	SYS_DLIST_FOR_EACH_NODE(&ipc->comp_list, clist) {
		struct ipc_comp_dev *ppl_icd = container_of(clist, struct ipc_comp_dev, list);
		struct pipeline *p = ppl_icd->pipeline;

		if (ppl_icd->type != COMP_TYPE_PIPELINE || !p)
			continue;
		if (p->source_comp == cd)
			p->source_comp = NULL;
		if (p->sink_comp == cd)
			p->sink_comp = NULL;
		if (p->sched_comp == cd)
			p->sched_comp = NULL;
	}

	sys_dlist_remove(&icd->list);
	rfree(icd);
	comp_free(cd);

	return 0;
}

static uint32_t tb_pin_obs(struct comp_dev *dev, uint32_t queue)
{
	struct ipc4_base_module_cfg cfg;

	if (dev->drv->type == SOF_COMP_MODULE_ADAPTER) {
		struct module_config *mcfg = &comp_mod(dev)->priv.cfg;

		if (queue && queue < mcfg->nb_output_pins && mcfg->output_pins[queue].obs)
			return mcfg->output_pins[queue].obs;
	}

	return comp_get_attribute(dev, COMP_ATTR_BASE_CONFIG, &cfg) < 0 ? 0 : cfg.obs;
}

static uint32_t tb_pin_ibs(struct comp_dev *dev, uint32_t queue)
{
	struct ipc4_base_module_cfg cfg;

	if (dev->drv->type == SOF_COMP_MODULE_ADAPTER) {
		struct module_config *mcfg = &comp_mod(dev)->priv.cfg;

		if (queue && queue < mcfg->nb_input_pins && mcfg->input_pins[queue].ibs)
			return mcfg->input_pins[queue].ibs;
	}

	return comp_get_attribute(dev, COMP_ATTR_BASE_CONFIG, &cfg) < 0 ? 0 : cfg.ibs;
}

int tb_graph_bind(const struct ipc4_module_bind_unbind *bu)
{
	uint32_t src_id = IPC4_COMP_ID(bu->primary.r.module_id, bu->primary.r.instance_id);
	uint32_t sink_id = IPC4_COMP_ID(bu->extension.r.dst_module_id,
					bu->extension.r.dst_instance_id);
	struct comp_dev *source = ipc4_get_comp_dev(src_id);
	struct comp_dev *sink = ipc4_get_comp_dev(sink_id);
	struct comp_dev *dp = NULL;
	struct sof_ipc_buffer desc = { 0 };
	struct comp_buffer *buffer;
	struct bind_info bind_data;
	uint32_t ibs, obs, cores;
	int ret;

	if (!source || !sink)
		return IPC4_INVALID_RESOURCE_ID;

	if (source->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP)
		dp = source;
	if (sink->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP) {
		if (dp)
			return IPC4_INVALID_REQUEST;	/* DP to DP is not supported */
		dp = sink;
	}

	obs = tb_pin_obs(source, bu->extension.r.src_queue);
	ibs = tb_pin_ibs(sink, bu->extension.r.dst_queue);
	if (!obs || !ibs)
		return IPC4_FAILURE;

	desc.size = source->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_LL ?
		MAX(ibs, obs) * 2 : ibs * 2;
	desc.comp.id = IPC4_COMP_ID(bu->extension.r.src_queue, bu->extension.r.dst_queue);
	desc.comp.pipeline_id = source->ipc_config.pipeline_id;
	desc.comp.core = source->ipc_config.core != sink->ipc_config.core ?
		PLATFORM_PRIMARY_CORE_ID : source->ipc_config.core;

	/* shared when it is used on more than one core */
	cores = BIT(source->ipc_config.core) | BIT(sink->ipc_config.core) |
		BIT(comp_ppl_core(source)) | BIT(comp_ppl_core(sink));

	/*
	 * SOF allocates the buffers of a DP module from its memory. A buffer can
	 * outlive either module it binds, so on the host it has no module
	 * allocation context.
	 */
	buffer = buffer_new(NULL, &desc, (cores & (cores - 1)) != 0);
	if (!buffer)
		return IPC4_OUT_OF_MEMORY;

	sink_set_min_free_space(audio_buffer_get_sink(&buffer->audio_buffer), obs);
	source_set_min_available(audio_buffer_get_source(&buffer->audio_buffer), ibs);

	if (dp) {
		struct module_data *src_md = &comp_mod(source)->priv;
		struct module_data *dst_md = &comp_mod(sink)->priv;
		struct ring_buffer *ring_buffer;

		/* the DP module reads and writes its data in a ring buffer */
		ring_buffer = ring_buffer_create(dp, MAX(ibs, dst_md->mpd.in_buff_size),
						 MAX(obs, src_md->mpd.out_buff_size),
						 audio_buffer_is_shared(&buffer->audio_buffer),
						 buf_get_id(buffer));
		if (!ring_buffer) {
			buffer_free(buffer);
			return IPC4_OUT_OF_MEMORY;
		}

		audio_buffer_attach_secondary_buffer(&buffer->audio_buffer, dp == source,
						     &ring_buffer->audio_buffer);
	}

	ret = tb_buffer_connect(source, buffer, PPL_CONN_DIR_COMP_TO_BUFFER);
	if (ret < 0)
		goto free;

	ret = tb_buffer_connect(sink, buffer, PPL_CONN_DIR_BUFFER_TO_COMP);
	if (ret < 0)
		goto disconnect_source;

	bind_data.ipc4_data = bu;
	bind_data.bind_type = COMP_BIND_TYPE_SINK;
	bind_data.sink = audio_buffer_get_sink(&buffer->audio_buffer);
	ret = comp_bind(source, &bind_data);
	if (ret < 0)
		goto disconnect;

	bind_data.bind_type = COMP_BIND_TYPE_SOURCE;
	bind_data.source = audio_buffer_get_source(&buffer->audio_buffer);
	ret = comp_bind(sink, &bind_data);
	if (ret < 0) {
		/* as tb_graph_unbind(): disconnect, then unbind the source */
		pipeline_disconnect(sink, buffer, PPL_CONN_DIR_BUFFER_TO_COMP);
		pipeline_disconnect(source, buffer, PPL_CONN_DIR_COMP_TO_BUFFER);
		bind_data.bind_type = COMP_BIND_TYPE_SINK;
		bind_data.sink = audio_buffer_get_sink(&buffer->audio_buffer);
		comp_unbind(source, &bind_data);
		goto free;
	}

	if (!sink->direction_set && source->direction_set) {
		sink->direction = source->direction;
		sink->direction_set = true;
	}
	if (!source->direction_set && sink->direction_set) {
		source->direction = sink->direction;
		source->direction_set = true;
	}

	return IPC4_SUCCESS;

disconnect:
	pipeline_disconnect(sink, buffer, PPL_CONN_DIR_BUFFER_TO_COMP);
disconnect_source:
	pipeline_disconnect(source, buffer, PPL_CONN_DIR_COMP_TO_BUFFER);
free:
	buffer_free(buffer);
	return IPC4_INVALID_RESOURCE_STATE;
}

int tb_graph_unbind(const struct ipc4_module_bind_unbind *bu)
{
	uint32_t src_id = IPC4_COMP_ID(bu->primary.r.module_id, bu->primary.r.instance_id);
	uint32_t sink_id = IPC4_COMP_ID(bu->extension.r.dst_module_id,
					bu->extension.r.dst_instance_id);
	uint32_t buffer_id = IPC4_COMP_ID(bu->extension.r.src_queue, bu->extension.r.dst_queue);
	struct comp_dev *src = ipc4_get_comp_dev(src_id);
	struct comp_dev *sink = ipc4_get_comp_dev(sink_id);
	struct comp_buffer *buffer = NULL;
	struct bind_info unbind_data;
	struct comp_buffer *buf;
	int ret, ret1;

	if (!src || !sink)
		return IPC4_INVALID_RESOURCE_ID;

	/* the buffer ID only has the queues: fan-out buffers can share it */
	comp_dev_for_each_consumer(src, buf) {
		if (buf_get_id(buf) == buffer_id && comp_buffer_get_sink_component(buf) == sink) {
			buffer = buf;
			break;
		}
	}
	if (!buffer)
		return IPC4_INVALID_RESOURCE_ID;

	pipeline_disconnect(src, buffer, PPL_CONN_DIR_COMP_TO_BUFFER);
	pipeline_disconnect(sink, buffer, PPL_CONN_DIR_BUFFER_TO_COMP);

	unbind_data.ipc4_data = bu;
	unbind_data.bind_type = COMP_BIND_TYPE_SINK;
	unbind_data.sink = audio_buffer_get_sink(&buffer->audio_buffer);
	ret = comp_unbind(src, &unbind_data);

	unbind_data.bind_type = COMP_BIND_TYPE_SOURCE;
	unbind_data.source = audio_buffer_get_source(&buffer->audio_buffer);
	ret1 = comp_unbind(sink, &unbind_data);

	buffer_free(buffer);

	return ret || ret1 ? IPC4_INVALID_RESOURCE_ID : IPC4_SUCCESS;
}

/*
 * Module configuration
 */

static struct comp_dev *tb_config_dev(uint32_t module_id, uint32_t instance_id,
				      const struct comp_driver **drv)
{
	struct comp_dev *dev;

	/* there is no base firmware module on the host */
	if (!module_id)
		return NULL;

	dev = ipc4_get_comp_dev(IPC4_COMP_ID(module_id, instance_id));
	if (dev)
		*drv = dev->drv;

	return dev;
}

int tb_graph_module_config(const struct ipc4_module_config *config, bool set,
			   uint32_t *reply_ext)
{
	int (*function)(struct comp_dev *dev, uint32_t type, void *value);
	uint32_t value = config->extension.dat;
	const struct comp_driver *drv;
	struct comp_dev *dev;

	dev = tb_config_dev(config->primary.r.module_id, config->primary.r.instance_id, &drv);
	if (!dev)
		return IPC4_INVALID_RESOURCE_ID;

	function = set ? drv->ops.set_attribute : drv->ops.get_attribute;
	if (!function)
		return IPC4_INVALID_REQUEST;

	if (function(dev, COMP_ATTR_IPC4_CONFIG, &value) < 0)
		return IPC4_INVALID_CONFIG_PARAM_ID;

	if (!set)
		*reply_ext = value;

	return IPC4_SUCCESS;
}

int tb_graph_large_config_set(const struct ipc4_module_large_config *config,
			      const unsigned char *data)
{
	const struct comp_driver *drv;
	struct comp_dev *dev;

	dev = tb_config_dev(config->primary.r.module_id, config->primary.r.instance_id, &drv);
	if (!dev)
		return IPC4_MOD_INVALID_ID;

	if (!drv->ops.set_large_config)
		return IPC4_INVALID_REQUEST;

	if (drv->ops.set_large_config(dev, config->extension.r.large_param_id,
				      config->extension.r.init_block,
				      config->extension.r.final_block,
				      config->extension.r.data_off_size, (const char *)data) < 0)
		return IPC4_INVALID_RESOURCE_ID;

	return IPC4_SUCCESS;
}

int tb_graph_large_config_get(const struct ipc4_module_large_config *config,
			      unsigned char *data, uint32_t *reply_ext)
{
	struct ipc4_module_large_config_reply reply;
	uint32_t data_offset = config->extension.r.data_off_size;
	const struct comp_driver *drv;
	struct comp_dev *dev;

	dev = tb_config_dev(config->primary.r.module_id, config->primary.r.instance_id, &drv);
	if (!dev)
		return IPC4_MOD_INVALID_ID;

	if (!drv->ops.get_large_config)
		return IPC4_INVALID_REQUEST;

	if (drv->ops.get_large_config(dev, config->extension.r.large_param_id,
				      config->extension.r.init_block,
				      config->extension.r.final_block, &data_offset,
				      (char *)data) < 0)
		return IPC4_MOD_INVALID_ID;

	reply.extension.dat = config->extension.dat;
	reply.extension.r.data_off_size = data_offset;
	if (!config->extension.r.final_block && data_offset < SOF_IPC_MSG_MAX_SIZE)
		reply.extension.r.final_block = 1;
	*reply_ext = reply.extension.dat;

	return IPC4_SUCCESS;
}
