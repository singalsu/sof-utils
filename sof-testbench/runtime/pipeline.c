// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * Pipelines of the testbench host runtime.
 *
 * A pipeline is a chain of components bound by buffers. Its components are
 * walked from the host end: to prepare, trigger and reset them and, once per
 * LL period, to run them in the pipeline task. State changes that need the
 * pipeline task are deferred to a trigger task, which runs before it. DP
 * modules run in DP tasks, see pipeline_comp_dp_task_init().
 *
 * The host has no DAIs and no clock scaling.
 */

#include <sof/lib/alloc.h>
#include <sof/audio/audio_buffer.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component_ext.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/audio/pipeline.h>
#include <sof/ipc/common.h>
#include <sof/ipc/topology.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <sof/schedule/dp_schedule.h>
#include <sof/schedule/ll_schedule.h>
#include <sof/schedule/schedule.h>
#include <rtos/interrupt.h>
#include <sof/schedule/task.h>
#include <ipc4/base-config.h>
#include <ipc4/notification.h>
#include <zephyr/logging/log.h>
#if defined(SOF_HOST_TELEMETRY)
#include <platform/lib/telemetry_sched.h>
#endif

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>

LOG_MODULE_REGISTER(pipe, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(pipe);
SOF_DEFINE_REG_UUID(pipe_task);
SOF_DEFINE_REG_UUID(pipe_trigger_task);
SOF_DEFINE_REG_UUID(dp_task);


/* the pipeline whose delayed trigger blocks the other trigger tasks of a core */
static struct pipeline *delayed_trigger_owner[CONFIG_CORE_COUNT];

/*
 * Graph
 */

struct pipeline *pipeline_new(struct k_heap *heap, uint32_t pipeline_id, uint32_t priority,
			      uint32_t comp_id, struct create_pipeline_params *pparams)
{
	struct mod_alloc_ctx *alloc;
	struct pipeline *p;

	alloc = sof_heap_alloc(heap, SOF_MEM_FLAG_USER, sizeof(*alloc), 0);
	if (!alloc)
		return NULL;

	memset(alloc, 0, sizeof(*alloc));
	alloc->heap = heap;

	p = sof_ctx_zalloc(alloc, SOF_MEM_FLAG_USER, sizeof(*p), 0);
	if (!p) {
		sof_heap_free(heap, alloc);
		return NULL;
	}

	p->alloc = alloc;
	p->comp_id = comp_id;
	p->priority = priority;
	p->pipeline_id = pipeline_id;
	p->status = COMP_STATE_INIT;
	p->trigger.cmd = COMP_TRIGGER_NO_ACTION;

	return p;
}

void pipeline_comp_ll_task_free(struct pipeline *p)
{
	if (delayed_trigger_owner[p->core] == p)
		delayed_trigger_owner[p->core] = NULL;

	/* take the tasks off the scheduler, they can still be queued */
	if (p->trigger_task)
		schedule_task_free(p->trigger_task);
	if (p->pipe_task)
		schedule_task_free(p->pipe_task);
	sof_ctx_free(p->alloc, p->trigger_task);
	sof_ctx_free(p->alloc, p->pipe_task);
	p->trigger_task = NULL;
	p->pipe_task = NULL;
}

int pipeline_free(struct pipeline *p)
{
	struct mod_alloc_ctx *alloc = p->alloc;

	pipeline_comp_ll_task_free(p);
	sof_ctx_free(alloc, p);
	sof_heap_free(alloc->heap, alloc);

	return 0;
}

int pipeline_connect(struct comp_dev *comp, struct comp_buffer *buffer, int dir)
{
	int ret;

	ret = buffer_attach(buffer, comp_buffer_list(comp, dir), dir);
	if (ret < 0)
		return ret;

	if (dir == PPL_CONN_DIR_COMP_TO_BUFFER)
		comp_buffer_set_source_component(buffer, comp);
	else
		comp_buffer_set_sink_component(buffer, comp);

	return 0;
}

void pipeline_disconnect(struct comp_dev *comp, struct comp_buffer *buffer, int dir)
{
	buffer_detach(buffer, comp_buffer_list(comp, dir), dir);

	if (dir == PPL_CONN_DIR_COMP_TO_BUFFER)
		comp_buffer_set_source_component(buffer, NULL);
	else
		comp_buffer_set_sink_component(buffer, NULL);
}

/* call ctx->comp_func for the components bound to @current in direction @dir */
int pipeline_for_each_comp(struct comp_dev *current, struct pipeline_walk_context *ctx, int dir)
{
	sys_dnode_t *clist;

	SYS_DLIST_FOR_EACH_NODE(comp_buffer_list(current, dir), clist) {
		struct comp_buffer *buffer = buffer_from_list(clist, dir);
		struct comp_dev *buffer_comp;
		int err = 0;

		if (ctx->incoming == buffer || buffer->audio_buffer.walking)
			continue;

		buffer_comp = buffer_get_comp(buffer, dir);

		if (ctx->buff_func)
			ctx->buff_func(buffer, ctx->buff_data);

		if (buffer_comp && (!ctx->skip_incomplete || buffer_comp->pipeline) &&
		    ctx->comp_func) {
			buffer->audio_buffer.walking = true;
			err = ctx->comp_func(buffer_comp, buffer, ctx, dir);
			buffer->audio_buffer.walking = false;
		}

		if (err < 0 || err == PPL_STATUS_PATH_STOP)
			return err;
	}

	return 0;
}

static int pipeline_comp_set_eos(struct comp_dev *current, struct comp_buffer *calling_buf,
				 struct pipeline_walk_context *ctx, int dir)
{
	if (ctx->comp_data != (void *)current->pipeline)
		return 0;

	current->expect_eos = *(bool *)ctx->buff_data;

	return pipeline_for_each_comp(current, ctx, dir);
}

void pipeline_set_eos(struct pipeline *p, bool eos)
{
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_set_eos,
		.comp_data = p,
		.buff_data = &eos,
	};

	if (!p->source_comp || !p->sink_comp)
		return;

	if (p->source_comp->direction == SOF_IPC_STREAM_PLAYBACK)
		walk_ctx.comp_func(p->sink_comp, NULL, &walk_ctx, PPL_DIR_UPSTREAM);
	else
		walk_ctx.comp_func(p->source_comp, NULL, &walk_ctx, PPL_DIR_DOWNSTREAM);
}

static int pipeline_comp_complete(struct comp_dev *current, struct comp_buffer *calling_buf,
				  struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline_data *ppl_data = ctx->comp_data;

	if (!comp_is_single_pipeline(current, ppl_data->start))
		return 0;

	current->pipeline = ppl_data->p;
	/* LL components run once per pipeline period */
	if (current->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_LL)
		current->period = ppl_data->p->period;
	current->priority = ppl_data->p->priority;

	return pipeline_for_each_comp(current, ctx, dir);
}

int pipeline_complete(struct pipeline *p, struct comp_dev *source, struct comp_dev *sink)
{
	struct pipeline_data data = { .start = source, .p = p, };
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_complete,
		.comp_data = &data,
	};
	int ret;

	if (p->status != COMP_STATE_INIT)
		return -EINVAL;

	ret = walk_ctx.comp_func(source, NULL, &walk_ctx, PPL_DIR_DOWNSTREAM);

	p->source_comp = source;
	p->sink_comp = sink;
	p->status = COMP_STATE_READY;

	return ret;
}

static int pipeline_comp_reset(struct comp_dev *current, struct comp_buffer *calling_buf,
			       struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline *p = ctx->comp_data;
	int err;

	if (!p->source_comp)
		return -EINVAL;

	/* the components of other pipelines are reset with their pipeline */
	if (!comp_is_single_pipeline(current, p->source_comp))
		return 0;

	if (current->state == COMP_STATE_ACTIVE &&
	    comp_trigger(current, COMP_TRIGGER_STOP))
		LOG_ERR_PIPE(current->pipeline, "failed to stop component %#x",
			 dev_comp_id(current));

	err = comp_reset(current);
	if (err < 0 || err == PPL_STATUS_PATH_STOP)
		return err;

	return pipeline_for_each_comp(current, ctx, dir);
}

static void buffer_reset_params(struct comp_buffer *buffer, void *data)
{
	audio_buffer_reset_params(&buffer->audio_buffer);
}

int pipeline_reset(struct pipeline *p, struct comp_dev *host)
{
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_reset,
		.comp_data = p,
		.buff_func = buffer_reset_params,
		.skip_incomplete = true,
	};
	int ret;

	ret = walk_ctx.comp_func(host, NULL, &walk_ctx, host->direction);
	if (ret >= 0)
		p->status = COMP_STATE_READY;

	return ret;
}

/*
 * The latency in blocks between the source of a pipeline and the last
 * component downstream, and that component if it is a DAI: the testbench
 * file component.
 */
struct comp_dev *pipeline_get_dai_comp_latency(uint32_t pipeline_id, uint32_t *latency)
{
	struct ipc *ipc = ipc_get();
	struct ipc_comp_dev *ipc_source, *ipc_sink;
	struct comp_dev *source;

	*latency = 0;

	ipc_source = ipc_get_ppl_src_comp(ipc, pipeline_id);
	if (!ipc_source)
		return NULL;
	source = ipc_source->cd;

	ipc_sink = ipc_get_ppl_sink_comp(ipc, pipeline_id);
	while (ipc_sink) {
		struct ipc4_base_module_cfg in_cfg = { .ibs = 0 };
		struct ipc4_base_module_cfg out_cfg = { .obs = 0 };
		uint64_t input_data = comp_get_total_data_processed(source, 0, true);
		uint64_t output_data = comp_get_total_data_processed(ipc_sink->cd, 0, false);
		struct comp_buffer *buffer;

		if (comp_get_attribute(source, COMP_ATTR_BASE_CONFIG, &in_cfg) < 0 ||
		    comp_get_attribute(ipc_sink->cd, COMP_ATTR_BASE_CONFIG, &out_cfg) < 0)
			return NULL;

		if (input_data && output_data && in_cfg.ibs && out_cfg.obs &&
		    input_data / in_cfg.ibs > output_data / out_cfg.obs)
			*latency += input_data / in_cfg.ibs - output_data / out_cfg.obs;

		if (sys_dlist_is_empty(&ipc_sink->cd->bsink_list))
			return dev_comp_type(ipc_sink->cd) == SOF_COMP_DAI ? ipc_sink->cd : NULL;

		buffer = buffer_from_list(
			sys_dlist_peek_head(comp_buffer_list(ipc_sink->cd, PPL_DIR_DOWNSTREAM)),
			PPL_DIR_DOWNSTREAM);
		source = buffer_get_comp(buffer, PPL_DIR_DOWNSTREAM);
		if (!source || !source->pipeline)
			return NULL;

		ipc_sink = ipc_get_ppl_sink_comp(ipc, source->pipeline->pipeline_id);
	}

	return NULL;
}

/*
 * Scheduling
 */

static enum task_state pipeline_copy_task(void *arg);
static enum task_state pipeline_trigger_task(void *arg);

int pipeline_comp_ll_task_init(struct pipeline *p)
{
	uint32_t type = pipeline_is_timer_driven(p) ? SOF_SCHEDULE_LL_TIMER : SOF_SCHEDULE_LL_DMA;
	struct pipeline_task *task;

	if (!p->trigger_task) {
		p->trigger_task = sof_ctx_zalloc(p->alloc, SOF_MEM_FLAG_USER,
						 sizeof(*p->trigger_task), 0);
		if (!p->trigger_task)
			return -ENOMEM;

		if (schedule_task_init_ll(p->trigger_task, SOF_UUID(pipe_trigger_task_uuid),
					  type, -1, pipeline_trigger_task, p, p->core, 0) < 0) {
			sof_ctx_free(p->alloc, p->trigger_task);
			p->trigger_task = NULL;
			return -ENOMEM;
		}
	}

	if (!p->pipe_task) {
		task = sof_ctx_zalloc(p->alloc, SOF_MEM_FLAG_USER, sizeof(*task), 0);
		if (!task)
			return -ENOMEM;

		if (schedule_task_init_ll(&task->task, SOF_UUID(pipe_task_uuid), type,
					  p->priority, pipeline_copy_task, p, p->core, 0) < 0) {
			sof_ctx_free(p->alloc, task);
			return -ENOMEM;
		}

		task->sched_comp = p->sched_comp;
		task->registrable = p == p->sched_comp->pipeline;
		p->pipe_task = &task->task;
	}

	return 0;
}

/* schedule the pipeline task in the order of the stream through the pipelines */
void pipeline_schedule_copy(struct pipeline *p, uint64_t start)
{
	if (task_is_active(p->pipe_task))
		return;

	if (p->sched_next && task_is_active(p->sched_next->pipe_task))
		schedule_task_before(p->pipe_task, start, p->period, p->sched_next->pipe_task);
	else if (p->sched_prev && task_is_active(p->sched_prev->pipe_task))
		schedule_task_after(p->pipe_task, start, p->period, p->sched_prev->pipe_task);
	else
		schedule_task(p->pipe_task, start, p->period);
}

/* add the pipeline of @comp to the pipelines to schedule, once, by its scheduling component */
void pipeline_comp_trigger_sched_comp(struct pipeline *p, struct comp_dev *comp,
					     struct pipeline_walk_context *ctx)
{
	if (dev_comp_id(p->sched_comp) != dev_comp_id(comp) &&
	    (pipeline_id(p) == pipeline_id(p->sched_comp->pipeline) ||
	     dev_comp_id(p->sink_comp) != dev_comp_id(comp)))
		return;

	sys_dlist_append(&ctx->pipelines, &p->list);
}

/* defer the trigger to the trigger task of the triggered pipelines */
void pipeline_schedule_triggered(struct pipeline_walk_context *ctx, int cmd)
{
	struct pipeline_data *ppl_data = ctx->comp_data;
	sys_dnode_t *tlist;
	struct pipeline *p;
	uint32_t flags;

	irq_local_disable(flags);

	SYS_DLIST_FOR_EACH_NODE(&ctx->pipelines, tlist) {
		p = container_of(tlist, struct pipeline, list);

		switch (cmd) {
		case COMP_TRIGGER_PAUSE:
		case COMP_TRIGGER_STOP:
			if (pipeline_is_timer_driven(p) && p->status != COMP_STATE_PAUSED) {
				p->trigger.cmd = cmd;
				p->trigger.pending = true;
				p->trigger.host = ppl_data->start;
				ppl_data->start = NULL;
				schedule_task(p->trigger_task, 0, 0);
			} else {
				schedule_task_cancel(p->pipe_task);
				p->status = COMP_STATE_PAUSED;
			}
			break;
		case COMP_TRIGGER_PRE_RELEASE:
		case COMP_TRIGGER_PRE_START:
			p->xrun_bytes = 0;
			if (pipeline_is_timer_driven(p)) {
				p->trigger.cmd = cmd;
				p->trigger.pending = true;
				p->trigger.host = ppl_data->start;
				ppl_data->start = NULL;
				schedule_task(p->trigger_task, 0, 0);
			} else {
				p->status = COMP_STATE_ACTIVE;
			}
			pipeline_schedule_copy(p, 0);
			break;
		case COMP_TRIGGER_XRUN:
			if (!p->xrun_bytes)
				p->xrun_bytes = 1;
			break;
		}
	}

	irq_local_enable(flags);
}

/*
 * Prepare and trigger
 */

static int pipeline_comp_prepare(struct comp_dev *current, struct comp_buffer *calling_buf,
				 struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline_data *ppl_data = ctx->comp_data;
	int err;

	if (!comp_is_single_pipeline(current, ppl_data->start))
		return 0;

	err = pipeline_comp_ll_task_init(current->pipeline);
	if (err < 0)
		return err;

	err = comp_prepare(current);
	if (err < 0 || err == PPL_STATUS_PATH_STOP)
		return err;

	return pipeline_for_each_comp(current, ctx, dir);
}

static void buffer_reset_pos(struct comp_buffer *buffer, void *data)
{
	audio_buffer_reset(&buffer->audio_buffer);
}

int pipeline_prepare(struct pipeline *p, struct comp_dev *dev)
{
	struct pipeline_data ppl_data = { .start = dev, };
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_prepare,
		.comp_data = &ppl_data,
		.buff_func = buffer_reset_pos,
		.skip_incomplete = true,
	};
	int ret;

	ret = walk_ctx.comp_func(dev, NULL, &walk_ctx, dev->direction);
	if (ret < 0)
		return ret;

	p->status = COMP_STATE_PREPARE;

	return ret;
}

static int pipeline_comp_list(struct comp_dev *current, struct comp_buffer *calling_buf,
			      struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline_data *ppl_data = ctx->comp_data;

	if (!comp_is_single_pipeline(current, ppl_data->start))
		return 0;

	pipeline_comp_trigger_sched_comp(current->pipeline, current, ctx);

	return pipeline_for_each_comp(current, ctx, dir);
}

static int pipeline_trigger_list(struct pipeline *p, struct comp_dev *host, int cmd)
{
	struct pipeline_data data = { .start = host, .cmd = cmd, };
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_list,
		.comp_data = &data,
		.skip_incomplete = true,
	};
	int ret;

	sys_dlist_init(&walk_ctx.pipelines);

	ret = walk_ctx.comp_func(host, NULL, &walk_ctx, host->direction);
	if (ret < 0)
		return ret;

	if (cmd == COMP_TRIGGER_PRE_START) {
		struct pipeline *current, *upstream = NULL;
		sys_dnode_t *list;

		/* link the pipelines in stream order for scheduling */
		SYS_DLIST_FOR_EACH_NODE(&walk_ctx.pipelines, list) {
			current = CONTAINER_OF(list, struct pipeline, list);
			if (current->sched_comp->direction == SOF_IPC_STREAM_PLAYBACK) {
				current->sched_prev = upstream;
				if (upstream)
					upstream->sched_next = current;
			} else {
				current->sched_next = upstream;
				if (upstream)
					upstream->sched_prev = current;
			}
			upstream = current;
		}
	}

	pipeline_schedule_triggered(&walk_ctx, cmd);

	return ret;
}

/* follow the stream to the host component of an active pipeline */
static void pipeline_trigger_xrun(struct pipeline *p, struct comp_dev **host)
{
	for (;;) {
		int dir = (*host)->direction == PPL_DIR_DOWNSTREAM ? PPL_DIR_UPSTREAM :
								      PPL_DIR_DOWNSTREAM;
		sys_dlist_t *buffer_list = comp_buffer_list(*host, dir);
		sys_dnode_t *clist;
		bool found = false;

		if (sys_dlist_is_empty(buffer_list))
			return;

		SYS_DLIST_FOR_EACH_NODE(buffer_list, clist) {
			struct comp_buffer *buffer = buffer_from_list(clist, dir);
			struct comp_dev *buffer_comp = buffer_get_comp(buffer, dir);

			if (buffer_comp->pipeline->status == COMP_STATE_ACTIVE ||
			    buffer_comp->pipeline->status == COMP_STATE_PREPARE) {
				*host = (*host)->direction == PPL_DIR_DOWNSTREAM ?
					buffer_comp->pipeline->source_comp :
					buffer_comp->pipeline->sink_comp;
				found = true;
				break;
			}
		}

		if (!found)
			return;
	}
}

int pipeline_trigger(struct pipeline *p, struct comp_dev *host, int cmd)
{
	int ret;

	p->trigger.aborted = false;

	switch (cmd) {
	case COMP_TRIGGER_PAUSE:
	case COMP_TRIGGER_STOP:
		if (p->status == COMP_STATE_PAUSED || p->xrun_bytes) {
			ret = pipeline_trigger_run(p, host, cmd);
			return ret < 0 ? ret : 0;
		}
		COMPILER_FALLTHROUGH;
	case COMP_TRIGGER_XRUN:
		if (cmd == COMP_TRIGGER_XRUN)
			pipeline_trigger_xrun(p, &host);
		COMPILER_FALLTHROUGH;
	case COMP_TRIGGER_PRE_RELEASE:
	case COMP_TRIGGER_PRE_START:
		ret = pipeline_trigger_list(p, host, cmd);
		return ret < 0 ? ret : PPL_STATUS_SCHEDULED;
	}

	return 0;
}

static int pipeline_comp_trigger(struct comp_dev *current, struct comp_buffer *calling_buf,
				 struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline_data *ppl_data = ctx->comp_data;
	int err;

	switch (ppl_data->cmd) {
	case COMP_TRIGGER_PRE_RELEASE:
	case COMP_TRIGGER_PRE_START:
	case COMP_TRIGGER_PAUSE:
	case COMP_TRIGGER_STOP:
	case COMP_TRIGGER_RELEASE:
	case COMP_TRIGGER_START:
		break;
	default:
		return -EINVAL;
	}

	/* the components of other pipelines are triggered with their pipeline */
	if (!comp_is_single_pipeline(current, ppl_data->start))
		return 0;

	current->pipeline->trigger.pending = false;

	err = comp_trigger(current, ppl_data->cmd);
	switch (err) {
	case 0:
		break;
	case PPL_STATUS_PATH_STOP:
		current->pipeline->trigger.aborted = true;
		COMPILER_FALLTHROUGH;
	case PPL_STATUS_PATH_TERMINATE:
		return PPL_STATUS_PATH_STOP;
	default:
		return err;
	}

	if ((ppl_data->cmd == COMP_TRIGGER_PAUSE || ppl_data->cmd == COMP_TRIGGER_STOP) &&
	    pipeline_is_timer_driven(current->pipeline))
		current->pipeline->status = COMP_STATE_PAUSED;

	if (!pipeline_is_timer_driven(current->pipeline))
		pipeline_comp_trigger_sched_comp(current->pipeline, current, ctx);

	return pipeline_for_each_comp(current, ctx, dir);
}

/* an xrun pipeline is prepared again on start and is already stopped on stop */
int pipeline_xrun_handle_trigger(struct pipeline *p, int cmd)
{
	int ret = 0;

	if (!p->xrun_bytes || p->status != COMP_STATE_PAUSED)
		return 0;

	switch (cmd) {
	case COMP_TRIGGER_START:
		ret = pipeline_prepare(p, p->source_comp);
		if (ret < 0)
			return ret;
		p->xrun_bytes = 0;
		break;
	case COMP_TRIGGER_STOP:
		ret = PPL_STATUS_PATH_STOP;
		break;
	}

	return ret;
}

int pipeline_trigger_run(struct pipeline *p, struct comp_dev *host, int cmd)
{
	struct pipeline_data data = { .start = host, .cmd = cmd, };
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_trigger,
		.comp_data = &data,
		.skip_incomplete = true,
	};
	int ret;

	sys_dlist_init(&walk_ctx.pipelines);
	p->trigger.aborted = false;

	if (p->xrun_bytes) {
		ret = pipeline_xrun_handle_trigger(p, cmd);
		if (ret < 0)
			return ret;
		if (ret == PPL_STATUS_PATH_STOP)
			return pipeline_is_timer_driven(p);
	}

	ret = walk_ctx.comp_func(host, NULL, &walk_ctx, host->direction);
	if (ret < 0)
		goto out;

	/* the second phase of a start or release */
	if (cmd == COMP_TRIGGER_PRE_START)
		data.cmd = COMP_TRIGGER_START;
	else if (cmd == COMP_TRIGGER_PRE_RELEASE)
		data.cmd = COMP_TRIGGER_RELEASE;

	if (data.cmd != cmd) {
		sys_dlist_init(&walk_ctx.pipelines);
		ret = walk_ctx.comp_func(host, NULL, &walk_ctx, host->direction);
		if (ret == PPL_STATUS_PATH_STOP)
			ret = 0;
		if (pipeline_is_timer_driven(p))
			return ret;
	}

out:
	pipeline_schedule_triggered(&walk_ctx, cmd);
	return ret;
}

int pipeline_xrun_recover(struct pipeline *p)
{
	int ret;

	ret = pipeline_prepare(p, p->source_comp);
	if (ret < 0)
		return ret;

	p->xrun_bytes = 0;

	/*
	 * pipeline_trigger() starts with PRE_START, its trigger task then
	 * starts the pipeline. SOF asks for START, which pipeline_trigger()
	 * ignores, so the pipeline stays prepared.
	 */
	ret = pipeline_trigger(p, p->source_comp, COMP_TRIGGER_PRE_START);

	return ret < 0 ? ret : 0;
}

/*
 * Pipeline tasks
 */

static int pipeline_comp_copy(struct comp_dev *current, struct comp_buffer *calling_buf,
			      struct pipeline_walk_context *ctx, int dir)
{
	struct pipeline_data *ppl_data = ctx->comp_data;
	int err;

	if (!comp_is_single_pipeline(current, ppl_data->start) || !comp_is_active(current))
		return 0;

	/* the components run from the source end of the pipeline */
	if (dir == PPL_DIR_DOWNSTREAM) {
		err = comp_copy(current);
		if (err < 0 || err == PPL_STATUS_PATH_STOP)
			return err;
	}

	err = pipeline_for_each_comp(current, ctx, dir);
	if (err < 0 || err == PPL_STATUS_PATH_STOP)
		return err;

	if (dir == PPL_DIR_UPSTREAM)
		err = comp_copy(current);

	return err;
}

int pipeline_copy(struct pipeline *p)
{
	struct pipeline_data data = { .p = p, };
	struct pipeline_walk_context walk_ctx = {
		.comp_func = pipeline_comp_copy,
		.comp_data = &data,
		.skip_incomplete = true,
	};
	struct comp_dev *start;
	uint32_t dir;
	int ret;

#if defined(SOF_HOST_TELEMETRY)
	/* the telemetry counts the period, also when nothing runs */
	uint64_t telem_start = host_telem_pipe_begin(p);
#endif
	if (!p->source_comp)
		return 0;

	if (p->source_comp->direction == SOF_IPC_STREAM_PLAYBACK) {
		dir = PPL_DIR_UPSTREAM;
		start = p->sink_comp;
	} else {
		dir = PPL_DIR_DOWNSTREAM;
		start = p->source_comp;
	}
	if (!start)
		return 0;

	data.start = start;
	ret = walk_ctx.comp_func(start, NULL, &walk_ctx, dir);
#if defined(SOF_HOST_TELEMETRY)
	host_telem_pipe_end(p, telem_start, ret);
#endif

	return ret;
}

/* the LL task of a pipeline: process its components once per period */
static enum task_state pipeline_copy_task(void *arg)
{
	struct pipeline *p = arg;

	if (p->xrun_bytes && pipeline_xrun_recover(p) < 0)
		return SOF_TASK_STATE_COMPLETED;

	/* a deferred trigger runs first */
	if (task_is_active(p->trigger_task))
		return SOF_TASK_STATE_RESCHEDULE;

	if (p->status == COMP_STATE_PAUSED)
		return SOF_TASK_STATE_COMPLETED;

	if (pipeline_copy(p) < 0 && pipeline_xrun_recover(p) < 0) {
		LOG_ERR_PIPE(p, "xrun recovery failed, pipeline stopped");
		return SOF_TASK_STATE_COMPLETED;
	}

	return SOF_TASK_STATE_RESCHEDULE;
}

/* run the deferred trigger of a pipeline, and reply to its IPC */
static enum task_state pipeline_task_cmd(struct pipeline *p, struct sof_ipc_reply *reply)
{
	struct comp_dev *host = p->trigger.host;
	int cmd = p->trigger.cmd;
	int err;

	if (!host) {
		/* the pipeline of another host component */
		p->trigger.cmd = COMP_TRIGGER_NO_ACTION;
		switch (cmd) {
		case COMP_TRIGGER_STOP:
		case COMP_TRIGGER_PAUSE:
			err = p->trigger.aborted || p->trigger.pending ?
				SOF_TASK_STATE_RUNNING : SOF_TASK_STATE_COMPLETED;
			break;
		case COMP_TRIGGER_PRE_START:
		case COMP_TRIGGER_PRE_RELEASE:
			if (p->status == COMP_STATE_ACTIVE) {
				err = SOF_TASK_STATE_RUNNING;
				break;
			}
			p->status = COMP_STATE_ACTIVE;
			COMPILER_FALLTHROUGH;
		default:
			err = SOF_TASK_STATE_RESCHEDULE;
			break;
		}
		p->trigger.aborted = false;
		return err;
	}

	err = pipeline_trigger_run(p, host, cmd);
	if (err < 0) {
		reply->error = err;
		err = SOF_TASK_STATE_COMPLETED;
	} else {
		switch (cmd) {
		case COMP_TRIGGER_START:
		case COMP_TRIGGER_RELEASE:
			p->status = COMP_STATE_ACTIVE;
			break;
		case COMP_TRIGGER_PRE_START:
		case COMP_TRIGGER_PRE_RELEASE:
			p->status = COMP_STATE_PRE_ACTIVE;
			break;
		case COMP_TRIGGER_STOP:
		case COMP_TRIGGER_PAUSE:
			p->status = COMP_STATE_PAUSED;
			break;
		}

		if (err == PPL_STATUS_PATH_STOP) {
			if (p->trigger.aborted && p->status == COMP_STATE_PAUSED) {
				p->status = COMP_STATE_ACTIVE;
				err = SOF_TASK_STATE_RUNNING;
			} else {
				err = SOF_TASK_STATE_COMPLETED;
			}
		} else if (p->trigger.cmd != cmd) {
			/* a new trigger, set by the walk */
			err = SOF_TASK_STATE_RESCHEDULE;
		} else if (p->status == COMP_STATE_PAUSED) {
			if (cmd == COMP_TRIGGER_STOP && pipeline_reset(host->pipeline, host) < 0)
				reply->error = -EINVAL;
			err = SOF_TASK_STATE_COMPLETED;
		} else {
			p->status = COMP_STATE_ACTIVE;
			err = SOF_TASK_STATE_RUNNING;
		}
	}

	p->trigger.cmd = COMP_TRIGGER_NO_ACTION;
	ipc_msg_reply(reply);

	return err;
}

static enum task_state pipeline_trigger_task(void *arg)
{
	struct sof_ipc_reply reply = {
		.hdr.cmd = SOF_IPC_GLB_REPLY,
		.hdr.size = sizeof(reply),
	};
	struct pipeline *p = arg;
	struct pipeline *owner = delayed_trigger_owner[p->core];
	enum task_state state;

	if (owner && owner != p)
		return SOF_TASK_STATE_RESCHEDULE;

	if (p->xrun_bytes) {
		delayed_trigger_owner[p->core] = NULL;
		if (p->trigger.cmd != COMP_TRIGGER_NO_ACTION) {
			p->trigger.cmd = COMP_TRIGGER_NO_ACTION;
			reply.error = -EPIPE;
			ipc_msg_reply(&reply);
		}
		return SOF_TASK_STATE_COMPLETED;
	}

	if (p->trigger.delay) {
		delayed_trigger_owner[p->core] = p;
		p->trigger.delay--;
		return SOF_TASK_STATE_RESCHEDULE;
	}

	if (p->trigger.cmd == COMP_TRIGGER_NO_ACTION) {
		delayed_trigger_owner[p->core] = NULL;
		return SOF_TASK_STATE_COMPLETED;
	}

	state = pipeline_task_cmd(p, &reply);
	if (state == SOF_TASK_STATE_RESCHEDULE && p->trigger.delay) {
		delayed_trigger_owner[p->core] = p;
		return state;
	}

	delayed_trigger_owner[p->core] = NULL;

	return state == SOF_TASK_STATE_RUNNING ? SOF_TASK_STATE_COMPLETED : state;
}

/* the DP task of a module: process it whenever the DP scheduler runs it */
static enum task_state dp_task_run(void *data)
{
	struct processing_module *mod = data;
	uint32_t i;
	int ret;

	/* the processed bytes of this run, as module_adapter_copy() */
	for (i = 0; i < mod->num_of_sources; i++)
		source_reset_num_of_processed_bytes(mod->sources[i]);
	for (i = 0; i < mod->num_of_sinks; i++)
		sink_reset_num_of_processed_bytes(mod->sinks[i]);

#if defined(SOF_HOST_TELEMETRY)
	uint64_t telem_start = host_telem_mod_entry(mod->dev, true);
#endif
	ret = module_process_sink_src(mod, mod->sources, mod->num_of_sources,
				      mod->sinks, mod->num_of_sinks);
#if defined(SOF_HOST_TELEMETRY)
	host_telem_mod_exit(mod->dev, true, telem_start, ret);
#endif

	for (i = 0; i < mod->num_of_sources; i++)
		mod->total_data_consumed += source_get_num_of_processed_bytes(mod->sources[i]);
	for (i = 0; i < mod->num_of_sinks; i++)
		mod->total_data_produced += sink_get_num_of_processed_bytes(mod->sinks[i]);

	return SOF_TASK_STATE_RESCHEDULE;
}

int pipeline_comp_dp_task_init(const struct scheduler_dp_module *dpm,
			       const struct module_ext_init_data *ext_init)
{
	struct comp_dev *comp = dpm->dev;
	struct task_ops ops = { .run = dp_task_run, };
	size_t stack_size = CONFIG_SOF_STACK_SIZE;

	if (comp->task)
		return 0;

	if (ext_init && ext_init->dp_data && ext_init->dp_data->stack_bytes > 0)
		stack_size = MAX(ext_init->dp_data->stack_bytes,
				 CONFIG_ZEPHYR_DP_SCHEDULER_MIN_STACK_SIZE);

	return scheduler_dp_task_init(&comp->task, SOF_UUID(dp_task_uuid), &ops, dpm,
				      stack_size, 0);
}
