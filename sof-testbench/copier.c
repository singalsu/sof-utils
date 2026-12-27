// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2021-2026 Intel Corporation. All rights reserved.
//
// Author: Rander Wang <rander.wang@linux.intel.com>

/*
 * The copier of the testbench: the SOF copier module without its host and
 * DAI gateways, which the host does not have (the testbench file component
 * takes the place of the gateway copiers of a topology). It copies its
 * source to up to four sinks, converting the format of each sink, as the
 * SOF copier does between two modules.
 */

#include <sof/audio/audio_stream.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component.h>
#include <sof/audio/format.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/audio/pcm_converter.h>
#include <sof/audio/sink_api.h>
#include <sof/audio/source_api.h>
#include <sof/ipc/topology.h>
#include <sof/lib/uuid.h>
#include <zephyr/logging/log.h>
#include <zephyr/init.h>
#include <ipc4/base-config.h>
#include <ipc4/gateway.h>

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "copier/copier.h"

LOG_MODULE_REGISTER(copier, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(copier);


static bool use_no_container_convert_function(enum sof_ipc_frame in,
					      enum sof_ipc_frame valid_in_bits,
					      enum sof_ipc_frame out,
					      enum sof_ipc_frame valid_out_bits)
{
	/* the 24 bit packed format has no container variant */
	return in == valid_in_bits && out == valid_out_bits &&
	       in != SOF_IPC_FRAME_S24_3LE && out != SOF_IPC_FRAME_S24_3LE;
}

/* the PCM conversion from @in_fmt to @out_fmt between two modules */
static pcm_converter_func copier_converter(const struct ipc4_audio_format *in_fmt,
					   const struct ipc4_audio_format *out_fmt)
{
	enum sof_ipc_frame in, in_valid, out, out_valid;

	audio_stream_fmt_conversion(in_fmt->depth, in_fmt->valid_bit_depth, &in, &in_valid,
				    in_fmt->s_type);
	audio_stream_fmt_conversion(out_fmt->depth, out_fmt->valid_bit_depth, &out, &out_valid,
				    out_fmt->s_type);

	if (in_fmt->channels_count != out_fmt->channels_count) {
		if (in_valid == SOF_IPC_FRAME_S16_LE && in == SOF_IPC_FRAME_S32_LE)
			in = SOF_IPC_FRAME_S16_4LE;
		if (out_valid == SOF_IPC_FRAME_S16_LE && out == SOF_IPC_FRAME_S32_LE)
			out = SOF_IPC_FRAME_S16_4LE;
		if (in_valid == SOF_IPC_FRAME_S24_4LE && in == SOF_IPC_FRAME_S32_LE)
			in = in_valid;
		if (out_valid == SOF_IPC_FRAME_S24_4LE && out == SOF_IPC_FRAME_S32_LE)
			out = out_valid;
		return pcm_get_remap_function(in, out);
	}

	if (use_no_container_convert_function(in, in_valid, out, out_valid))
		return pcm_get_conversion_function(in, out);

	return pcm_get_conversion_vc_function(in, in_valid, out, out_valid, ipc4_gtw_none,
					      ipc4_bidirection);
}

static int copier_init(struct processing_module *mod)
{
	struct module_data *md = &mod->priv;
	const struct ipc4_copier_module_cfg *copier = md->cfg.init_data;
	size_t cfg_total_size = sizeof(*copier);
	size_t gtw_cfg_var_size = 0;
	struct comp_dev *dev = mod->dev;
	struct copier_data *cd;
	int i;

	if (copier->gtw_cfg.config_length > 1) {
		if (copier->gtw_cfg.config_length > md->cfg.size / sizeof(uint32_t))
			return -EINVAL;
		gtw_cfg_var_size = (copier->gtw_cfg.config_length - 1) << 2;
		cfg_total_size += gtw_cfg_var_size;
	}
	if (cfg_total_size > md->cfg.size)
		return -EINVAL;

	/* the host has no host or DAI gateways */
	if (copier->gtw_cfg.node_id.dw != IPC4_INVALID_NODE_ID) {
		LOG_ERR_COMP(dev, "no gateway %#x on the host", copier->gtw_cfg.node_id.dw);
		return -ENODEV;
	}

	cd = mod_zalloc(mod, sizeof(*cd) + gtw_cfg_var_size);
	if (!cd)
		return -ENOMEM;

	memcpy(&cd->config, copier, cfg_total_size);
	for (i = 0; i < IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT; i++)
		cd->out_fmt[i] = cd->config.out_fmt;

	md->private = cd;
	mod->max_sinks = IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT;
	dev->direction = cd->direction;
	dev->state = COMP_STATE_READY;

	return 0;
}

static int copier_free(struct processing_module *mod)
{
	mod_free(mod, module_get_private_data(mod));

	return 0;
}

static int copier_prepare(struct processing_module *mod,
			  struct sof_source **sources, int num_of_sources,
			  struct sof_sink **sinks, int num_of_sinks)
{
	struct sof_ipc_stream_params *params = mod->stream_params;
	struct copier_data *cd = module_get_private_data(mod);
	struct comp_dev *dev = mod->dev;
	struct comp_buffer *sink;

	/* the stream parameters of the copier, as SOF copier_update_params() */
	memset(params, 0, sizeof(*params));
	params->direction = cd->direction;
	params->channels = cd->config.base.audio_fmt.channels_count;
	params->rate = cd->config.base.audio_fmt.sampling_frequency;
	params->sample_container_bytes = cd->config.base.audio_fmt.depth / 8;
	params->sample_valid_bytes = cd->config.base.audio_fmt.valid_bit_depth / 8;
	params->stream_tag = cd->config.gtw_cfg.node_id.f.v_index + 1;
	params->frame_fmt = dev->ipc_config.frame_fmt;
	params->buffer_fmt = cd->config.base.audio_fmt.interleaving_style;
	params->buffer.size = cd->config.base.ibs;
	params->no_stream_position = 1;

	/* the format of each sink */
	comp_dev_for_each_consumer(dev, sink) {
		int j = IPC4_SRC_QUEUE_ID(buf_get_id(sink));

		if (j >= IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT) {
			LOG_ERR_COMP(dev, "invalid src_queue id %d", j);
			continue;
		}
		ipc4_update_buffer_format(sink, &cd->out_fmt[j]);
	}

	/* pin 0 has the output format of the configuration, or the one set since */
	cd->converter[0] = copier_converter(&cd->config.base.audio_fmt, &cd->out_fmt[0]);
	if (!cd->converter[0]) {
		LOG_ERR_COMP(dev, "can't support for in format %d, out format %d",
			 cd->config.base.audio_fmt.depth, cd->out_fmt[0].depth);
		return -EINVAL;
	}

	return 0;
}

static int copier_reset(struct processing_module *mod)
{
	struct copier_data *cd = module_get_private_data(mod);

	cd->input_total_data_processed = 0;
	cd->output_total_data_processed = 0;

	return 0;
}

static int copier_process(struct processing_module *mod,
			  struct sof_source **sources, int num_of_sources,
			  struct sof_sink **sinks, int num_of_sinks)
{
	struct copier_data *cd = module_get_private_data(mod);
	const void *data_ptr, *buf_start;
	bool active = false;
	uint32_t frames;
	struct cir_buf_source src_cir;
	struct sof_source *source;
	size_t buf_size;
	int ret;
	int i;

	if (!num_of_sources || !num_of_sinks)
		return 0;

	source = sources[0];

	/*
	 * Every active sink gets the same frames: as many as the source has and
	 * the sink with the least free space can take, consumed once. The SOF
	 * copier consumes the count of the last sink instead, which repeats or
	 * drops frames on the others.
	 */
	frames = source_get_data_frames_available(source);
	for (i = 0; i < num_of_sinks; i++) {
		struct comp_buffer *sink_c = comp_buffer_get_from_sink(sinks[i]);

		if (comp_buffer_get_sink_component(sink_c)->state != COMP_STATE_ACTIVE)
			continue;
		if (IPC4_SRC_QUEUE_ID(sink_get_id(sinks[i])) >= IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT)
			return -EINVAL;
		frames = MIN(frames, sink_get_free_frames(sinks[i]));
		active = true;
	}
	if (!active)
		return 0;

	ret = source_get_data(source, frames * source_get_frame_bytes(source),
			      &data_ptr, &buf_start, &buf_size);
	if (ret)
		return ret;

	src_cir.buf_start = buf_start;
	src_cir.buf_end = (const char *)buf_start + buf_size;
	src_cir.ptr = data_ptr;

	for (i = 0; i < num_of_sinks; i++) {
		struct comp_buffer *sink_c = comp_buffer_get_from_sink(sinks[i]);
		struct comp_dev *sink_dev = comp_buffer_get_sink_component(sink_c);
		int sink_queue_id = IPC4_SRC_QUEUE_ID(sink_get_id(sinks[i]));
		void *sink_ptr, *sink_start;
		struct cir_buf_sink snk_cir;
		size_t sink_size, sink_bytes;

		if (sink_dev->state != COMP_STATE_ACTIVE)
			continue;

		sink_bytes = frames * sink_get_frame_bytes(sinks[i]);

		ret = sink_get_buffer(sinks[i], sink_bytes, &sink_ptr, &sink_start, &sink_size);
		if (ret) {
			source_release_data(source, 0);
			return ret;
		}

		snk_cir.buf_start = sink_start;
		snk_cir.buf_end = (char *)sink_start + sink_size;
		snk_cir.ptr = sink_ptr;

		cd->converter[sink_queue_id](&src_cir, source_get_channels(source),
					     &snk_cir, sink_get_channels(sinks[i]),
					     frames * source_get_channels(source), DUMMY_CHMAP);
		sink_commit_buffer(sinks[i], sink_bytes);
		cd->output_total_data_processed += sink_bytes;
	}

	source_release_data(source, frames * source_get_frame_bytes(source));
	cd->input_total_data_processed += frames * source_get_frame_bytes(source);

	return 0;
}

static int copier_set_sink_fmt(struct processing_module *mod, const void *data,
			       size_t data_size)
{
	const struct ipc4_copier_config_set_sink_format *sink_fmt = data;
	struct copier_data *cd = module_get_private_data(mod);
	struct comp_dev *dev = mod->dev;
	pcm_converter_func converter;

	if (data_size < sizeof(*sink_fmt))
		return -EINVAL;

	if (sink_fmt->sink_id >= IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT) {
		LOG_ERR_COMP(dev, "sink id %u is out of range", sink_fmt->sink_id);
		return -EINVAL;
	}

	if (memcmp(&cd->config.base.audio_fmt, &sink_fmt->source_fmt,
		   sizeof(sink_fmt->source_fmt))) {
		LOG_ERR_COMP(dev, "source fmt should be equal to input fmt");
		return -EINVAL;
	}

	converter = copier_converter(&sink_fmt->source_fmt, &sink_fmt->sink_fmt);
	if (!converter) {
		LOG_ERR_COMP(dev, "no conversion from depth %u to depth %u",
			 sink_fmt->source_fmt.depth, sink_fmt->sink_fmt.depth);
		return -EINVAL;
	}

	cd->out_fmt[sink_fmt->sink_id] = sink_fmt->sink_fmt;
	cd->converter[sink_fmt->sink_id] = converter;

	return 0;
}

/* the attenuation only applies to a DAI gateway, as in SOF it is only checked */
static int copier_set_attenuation(struct processing_module *mod, const void *data,
				  size_t data_size)
{
	struct copier_data *cd = module_get_private_data(mod);
	enum sof_ipc_frame valid_fmt, frame_fmt;
	uint32_t attenuation;

	if (data_size != sizeof(uint32_t))
		return -EINVAL;

	attenuation = *(const uint32_t *)data;
	if (attenuation > 31)
		return -EINVAL;

	audio_stream_fmt_conversion(cd->config.out_fmt.depth, cd->config.out_fmt.valid_bit_depth,
				    &frame_fmt, &valid_fmt, cd->config.out_fmt.s_type);
	if (frame_fmt < SOF_IPC_FRAME_S24_4LE)
		return -EINVAL;

	cd->attenuation = attenuation;

	return 0;
}

static int copier_set_configuration(struct processing_module *mod, uint32_t config_id,
				    enum module_cfg_fragment_position pos,
				    uint32_t data_offset_size, const uint8_t *fragment,
				    size_t fragment_size, uint8_t *response,
				    size_t response_size)
{
	switch (config_id) {
	case IPC4_COPIER_MODULE_CFG_PARAM_SET_SINK_FORMAT:
		return copier_set_sink_fmt(mod, fragment, fragment_size);
	case IPC4_COPIER_MODULE_CFG_ATTENUATION:
		return copier_set_attenuation(mod, fragment, fragment_size);
	default:
		/* the channel map and drain bytes apply to gateways only */
		return -EINVAL;
	}
}

/* the sink of an output pin has the format of the pin */
static int copier_bind(struct processing_module *mod, const struct bind_info *bind_data)
{
	const struct ipc4_module_bind_unbind *const bu = bind_data->ipc4_data;
	uint32_t src_id = IPC4_COMP_ID(bu->primary.r.module_id, bu->primary.r.instance_id);
	uint32_t src_queue_id = bu->extension.r.src_queue;
	struct copier_data *cd = module_get_private_data(mod);
	struct comp_dev *dev = mod->dev;
	struct comp_buffer *buffer;

	if (dev->ipc_config.id != src_id)
		return 0;

	if (src_queue_id >= IPC4_COPIER_MODULE_OUTPUT_PINS_COUNT) {
		LOG_ERR_COMP(dev, "invalid src_queue %u", src_queue_id);
		return -EINVAL;
	}

	comp_dev_for_each_consumer(dev, buffer) {
		uint32_t id = IPC4_SRC_QUEUE_ID(buf_get_id(buffer));

		if (src_queue_id == id) {
			ipc4_update_buffer_format(buffer, &cd->out_fmt[id]);
			return 0;
		}
	}

	LOG_ERR_COMP(dev, "No sink buffer found for src_queue = %u", src_queue_id);
	return -ENODEV;
}

static uint64_t copier_get_processed_data(struct comp_dev *dev, uint32_t stream_no, bool input)
{
	struct copier_data *cd = module_get_private_data(comp_mod(dev));

	if (stream_no)
		return 0;

	return input ? cd->input_total_data_processed : cd->output_total_data_processed;
}

static const struct module_endpoint_ops copier_endpoint_ops = {
	.get_total_data_processed = copier_get_processed_data,
};

static const struct module_interface copier_interface = {
	.init = copier_init,
	.prepare = copier_prepare,
	.process = copier_process,
	.reset = copier_reset,
	.free = copier_free,
	.set_configuration = copier_set_configuration,
	.bind = copier_bind,
	.endpoint_ops = &copier_endpoint_ops,
};

DECLARE_MODULE_ADAPTER(copier_interface, copier_uuid, copier_comp_tr);
SYS_INIT(sys_comp_module_copier_interface_init, APPLICATION, CONFIG_APPLICATION_INIT_PRIORITY);
