// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * Components of the testbench host runtime: the driver registry, the
 * component state machine, the copy of one component in a pipeline and the
 * copy helpers SOF modules call.
 */

#include <sof/lib/alloc.h>
#include <sof/lib/string.h>
#include <sof/audio/audio_buffer.h>
#include <sof/audio/audio_stream.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component_ext.h>
#include <sof/audio/pipeline.h>
#include <sof/audio/sink_source_utils.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <ipc4/base-config.h>
#include <zephyr/logging/log.h>
#if defined(SOF_HOST_TELEMETRY)
#include <platform/lib/telemetry_sched.h>
#endif

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

LOG_MODULE_REGISTER(component, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(component);


static struct comp_driver_list drivers;

void sys_comp_init(struct sof *sof)
{
	sof->comp_drivers = &drivers;
	sys_dlist_init(&drivers.list);
}

int comp_register(struct comp_driver_info *drv)
{
	sys_dlist_prepend(&comp_drivers_get()->list, &drv->list);

	return 0;
}

void comp_unregister(struct comp_driver_info *drv)
{
	sys_dlist_remove(&drv->list);
}

/* the state of @dev after @cmd, or an error for a command not valid in its state */
int comp_set_state(struct comp_dev *dev, int cmd)
{
	int requested_state = comp_get_requested_state(cmd);
	int valid;

	if (dev->state == requested_state)
		return 0;

	switch (cmd) {
	case COMP_TRIGGER_START:
	case COMP_TRIGGER_RELEASE:
		valid = dev->state == COMP_STATE_PRE_ACTIVE;
		break;
	case COMP_TRIGGER_STOP:
		valid = dev->state == COMP_STATE_ACTIVE || dev->state == COMP_STATE_PAUSED;
		break;
	case COMP_TRIGGER_PAUSE:
		valid = dev->state == COMP_STATE_ACTIVE;
		break;
	case COMP_TRIGGER_RESET:
		valid = true;
		break;
	case COMP_TRIGGER_PREPARE:
		valid = dev->state == COMP_STATE_READY;
		break;
	case COMP_TRIGGER_PRE_START:
		valid = dev->state == COMP_STATE_PREPARE;
		break;
	case COMP_TRIGGER_PRE_RELEASE:
		valid = dev->state == COMP_STATE_PAUSED;
		break;
	default:
		return 0;
	}

	if (!valid) {
		LOG_ERR_COMP(dev, "wrong state %u for command %d", dev->state, cmd);
		return -EINVAL;
	}

	dev->state = requested_state;

	return 0;
}

void comp_get_copy_limits(struct comp_buffer *source, struct comp_buffer *sink,
			  struct comp_copy_limits *cl)
{
	cl->frames = audio_stream_avail_frames(&source->stream, &sink->stream);
	cl->source_frame_bytes = audio_stream_frame_bytes(&source->stream);
	cl->sink_frame_bytes = audio_stream_frame_bytes(&sink->stream);
	cl->source_bytes = cl->frames * cl->source_frame_bytes;
	cl->sink_bytes = cl->frames * cl->sink_frame_bytes;
}

void comp_get_copy_limits_frame_aligned(const struct comp_buffer *source,
					const struct comp_buffer *sink,
					struct comp_copy_limits *cl)
{
	cl->frames = audio_stream_avail_frames_aligned(&source->stream, &sink->stream);
	cl->source_frame_bytes = audio_stream_frame_bytes(&source->stream);
	cl->sink_frame_bytes = audio_stream_frame_bytes(&sink->stream);
	cl->source_bytes = cl->frames * cl->source_frame_bytes;
	cl->sink_bytes = cl->frames * cl->sink_frame_bytes;
}

int audio_stream_copy(const struct audio_stream *source, uint32_t ioffset,
		      struct audio_stream *sink, uint32_t ooffset, uint32_t samples)
{
	int ssize = audio_stream_sample_bytes(source);
	uint8_t *src = audio_stream_wrap(source, (uint8_t *)audio_stream_get_rptr(source) +
					 ioffset * ssize);
	uint8_t *snk = audio_stream_wrap(sink, (uint8_t *)audio_stream_get_wptr(sink) +
					 ooffset * ssize);
	size_t bytes = samples * ssize;

	while (bytes) {
		size_t n = MIN(MIN(audio_stream_bytes_without_wrap(source, src),
				   audio_stream_bytes_without_wrap(sink, snk)), bytes);

		memcpy(snk, src, n);
		bytes -= n;
		src = audio_stream_wrap(source, src + n);
		snk = audio_stream_wrap(sink, snk + n);
	}

	return samples;
}

void cir_buf_copy(const void *src, const void *src_addr, const void *src_end, void *dst,
		  void *dst_addr, void *dst_end, size_t byte_size)
{
	const uint8_t *in = src;
	uint8_t *out = dst;

	while (byte_size) {
		size_t n = MIN(MIN(cir_buf_bytes_without_wrap(in, src_end),
				   cir_buf_bytes_without_wrap(out, dst_end)), byte_size);

		memcpy(out, in, n);
		byte_size -= n;
		in = cir_buf_wrap(in + n, src_addr, src_end);
		out = cir_buf_wrap(out + n, dst_addr, dst_end);
	}
}

void audio_stream_copy_from_linear(const void *linear_source, int ioffset,
				   struct audio_stream *sink, int ooffset, unsigned int samples)
{
	int ssize = audio_stream_sample_bytes(sink);
	const uint8_t *src = (const uint8_t *)linear_source + ioffset * ssize;
	uint8_t *snk = audio_stream_wrap(sink, (uint8_t *)audio_stream_get_wptr(sink) +
					 ooffset * ssize);
	size_t bytes = samples * ssize;

	while (bytes) {
		size_t n = MIN(bytes, audio_stream_bytes_without_wrap(sink, snk));

		memcpy(snk, src, n);
		bytes -= n;
		src += n;
		snk = audio_stream_wrap(sink, snk + n);
	}
}

void audio_stream_copy_to_linear(const struct audio_stream *source, int ioffset,
				 void *linear_sink, int ooffset, unsigned int samples)
{
	int ssize = audio_stream_sample_bytes(source);
	uint8_t *src = audio_stream_wrap(source, (uint8_t *)audio_stream_get_rptr(source) +
					 ioffset * ssize);
	uint8_t *snk = (uint8_t *)linear_sink + ooffset * ssize;
	size_t bytes = samples * ssize;

	while (bytes) {
		size_t n = MIN(bytes, audio_stream_bytes_without_wrap(source, src));

		memcpy(snk, src, n);
		bytes -= n;
		src = audio_stream_wrap(source, src + n);
		snk += n;
	}
}

/*
 * End of stream: once the source of a component in its pipeline has ended
 * and holds less than a block, pass the end of stream on to its sinks
 * instead of running the component. A DP module gets a block of silence
 * to flush its data first.
 */
static bool comp_check_eos(struct comp_dev *dev)
{
	enum sof_audio_buffer_state sink_state = AUDIOBUF_STATE_INITIAL;
	struct comp_buffer *buffer;

	if (!dev->expect_eos)
		return false;

	comp_dev_for_each_producer(dev, buffer) {
		struct sof_source *source = audio_buffer_get_source(&buffer->audio_buffer);
		enum sof_audio_buffer_state state = source_get_state(source);
		size_t min_avail;

		if (source_get_pipeline_id(source) != dev->pipeline->pipeline_id)
			continue;

		if (state == AUDIOBUF_STATE_END_OF_STREAM_FLUSH) {
			sink_state = AUDIOBUF_STATE_END_OF_STREAM_FLUSH;
			break;
		}

		if (state != AUDIOBUF_STATE_END_OF_STREAM)
			continue;

		min_avail = source_get_min_available(source);
		if (source_get_data_available(source) >= min_avail)
			continue;

		if (dev->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP) {
			sink_fill_with_silence(audio_buffer_get_sink(&buffer->audio_buffer),
					       min_avail);
			sink_state = AUDIOBUF_STATE_END_OF_STREAM_FLUSH;
		} else {
			sink_state = AUDIOBUF_STATE_END_OF_STREAM;
			break;
		}
	}

	if (sink_state == AUDIOBUF_STATE_INITIAL)
		return false;

	comp_dev_for_each_consumer(dev, buffer)
		audio_buffer_set_state(&buffer->audio_buffer, sink_state);

	return sink_state != AUDIOBUF_STATE_END_OF_STREAM_FLUSH;
}

int comp_copy(struct comp_dev *dev)
{
	int ret;

	if (comp_check_eos(dev))
		return 0;

#if defined(SOF_HOST_TELEMETRY)
	uint64_t telem_start = host_telem_mod_entry(dev, false);
#endif
	ret = dev->drv->ops.copy(dev);
#if defined(SOF_HOST_TELEMETRY)
	host_telem_mod_exit(dev, false, telem_start, ret);
#endif

	return ret;
}

/* the block sizes and the cycles per chunk of a module, from its base configuration */
void comp_update_ibs_obs_cpc(struct comp_dev *dev)
{
	struct ipc4_base_module_cfg cfg;

	if (comp_get_attribute(dev, COMP_ATTR_BASE_CONFIG, &cfg) < 0) {
		dev->ll_chunk_size = 0;
		dev->cpc = 0;
		dev->obs = 0;
		dev->ibs = 0;
		return;
	}

	/* one millisecond of data */
	dev->ll_chunk_size = (cfg.audio_fmt.depth >> 3) * cfg.audio_fmt.channels_count *
			     DIV_ROUND_UP(cfg.audio_fmt.sampling_frequency, 1000);
	dev->obs = cfg.obs;
	dev->ibs = cfg.ibs;
	dev->cpc = cfg.cpc;
}
