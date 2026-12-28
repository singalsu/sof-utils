// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * Modules of the testbench host runtime.
 *
 * SOF modules declare a comp_driver with the module adapter operations
 * (DECLARE_MODULE_ADAPTER) and their processing in a struct module_interface.
 * This is the host module adapter: it creates a module from its IPC4 init
 * data, configures its stream from its base configuration, binds its
 * sources and sinks, runs its module_interface operations, and tracks the
 * memory and data blob handlers the module allocates.
 */

#include <sof/lib/alloc.h>
#include <sof/lib/string.h>
#include <sof/audio/audio_buffer.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component_ext.h>
#include <sof/audio/data_blob.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/audio/pipeline.h>
#include <sof/audio/sink_api.h>
#include <sof/audio/source_api.h>
#include <sof/ipc/common.h>
#include <sof/ipc/topology.h>
#include <platform/lib/mailbox.h>
#include <zephyr/sys/dlist.h>
#include <sof/schedule/dp_schedule.h>
#include <sof/schedule/ll_schedule.h>
#include <sof/schedule/schedule.h>
#include <ipc4/base-config.h>
#include <ipc4/base_fw.h>
#include <ipc4/module.h>
#include <zephyr/logging/log.h>

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

LOG_MODULE_REGISTER(module_adapter, CONFIG_SOF_LOG_LEVEL);

/*
 * Module resources: the memory and the data blob handlers of a module, in
 * its resource list, freed with the module.
 */

struct tb_mod_res {
	sys_dnode_t list;
	enum mod_resource_type type;
	union {
		void *ptr;
		struct comp_data_blob_handler *bhp;
	};
	size_t size;
};

void mod_resource_init(struct processing_module *mod)
{
	struct module_resources *res = &mod->priv.resources;

	sys_dlist_init(&res->list);
	res->heap_usage = 0;
	res->heap_high_water_mark = 0;
}

static struct tb_mod_res *mod_res_add(struct processing_module *mod, enum mod_resource_type type)
{
	struct tb_mod_res *r = rzalloc(SOF_MEM_FLAG_USER, sizeof(*r));

	if (r) {
		r->type = type;
		sys_dlist_append(&mod->priv.resources.list, &r->list);
	}

	return r;
}

static void mod_res_release(struct processing_module *mod, struct tb_mod_res *r)
{
	struct module_resources *res = &mod->priv.resources;

	switch (r->type) {
	case MOD_RES_HEAP:
		sof_ctx_free(res->alloc, r->ptr);
		res->heap_usage -= r->size;
		break;
	case MOD_RES_BLOB_HANDLER:
		comp_data_blob_handler_free(r->bhp);
		break;
	default:
		break;
	}

	sys_dlist_remove(&r->list);
	rfree(r);
}

static void *mod_heap_alloc(struct processing_module *mod, uint32_t flags, size_t size,
			    size_t alignment)
{
	struct module_resources *res = &mod->priv.resources;
	struct tb_mod_res *r;
	void *ptr;

	if (!size)
		return NULL;

	ptr = sof_ctx_alloc(res->alloc, flags, size, alignment);
	if (!ptr)
		return NULL;

	r = mod_res_add(mod, MOD_RES_HEAP);
	if (!r) {
		sof_ctx_free(res->alloc, ptr);
		return NULL;
	}

	r->ptr = ptr;
	r->size = size;
	res->heap_usage += size;
	if (res->heap_usage > res->heap_high_water_mark)
		res->heap_high_water_mark = res->heap_usage;

	return ptr;
}

void *z_impl_mod_balloc_align(struct processing_module *mod, size_t size, size_t alignment)
{
	return mod_heap_alloc(mod, SOF_MEM_FLAG_USER | SOF_MEM_FLAG_LARGE_BUFFER, size, alignment);
}

void *z_impl_mod_alloc_ext(struct processing_module *mod, uint32_t flags, size_t size,
			   size_t alignment)
{
	return mod_heap_alloc(mod, flags, size, alignment);
}

int z_impl_mod_free(struct processing_module *mod, const void *ptr)
{
	sys_dnode_t *item, *tmp;

	if (!ptr)
		return 0;

	SYS_DLIST_FOR_EACH_NODE_SAFE(&mod->priv.resources.list, item, tmp) {
		struct tb_mod_res *r = container_of(item, struct tb_mod_res, list);

		if (r->ptr == ptr) {
			mod_res_release(mod, r);
			return 0;
		}
	}

	LOG_ERR_COMP(mod->dev, "no allocation at %p", ptr);
	return -EINVAL;
}

void z_impl_mod_free_all(struct processing_module *mod)
{
	sys_dnode_t *item, *tmp;

	SYS_DLIST_FOR_EACH_NODE_SAFE(&mod->priv.resources.list, item, tmp)
		mod_res_release(mod, container_of(item, struct tb_mod_res, list));

	mod_resource_init(mod);
}

/* a module has one data blob handler */
struct comp_data_blob_handler *z_impl_mod_data_blob_handler_new(struct processing_module *mod)
{
	sys_dnode_t *item;
	struct tb_mod_res *r;

	SYS_DLIST_FOR_EACH_NODE(&mod->priv.resources.list, item) {
		r = container_of(item, struct tb_mod_res, list);
		if (r->type == MOD_RES_BLOB_HANDLER)
			return r->bhp;
	}

	r = mod_res_add(mod, MOD_RES_BLOB_HANDLER);
	if (!r)
		return NULL;

	r->bhp = comp_data_blob_handler_new_ext(mod->dev, false, NULL, NULL);
	if (!r->bhp) {
		sys_dlist_remove(&r->list);
		rfree(r);
		return NULL;
	}

	return r->bhp;
}

void mod_data_blob_handler_free(struct processing_module *mod, struct comp_data_blob_handler *dbh)
{
	z_impl_mod_free(mod, dbh);
}

int z_impl_mod_data_blob_set(struct processing_module *mod,
			     enum module_cfg_fragment_position pos, uint32_t data_offset_size,
			     const uint8_t *fragment_in, size_t fragment_size)
{
	sys_dnode_t *item;

	SYS_DLIST_FOR_EACH_NODE(&mod->priv.resources.list, item) {
		struct tb_mod_res *r = container_of(item, struct tb_mod_res, list);

		if (r->type == MOD_RES_BLOB_HANDLER)
			return comp_data_blob_set(r->bhp, pos, data_offset_size, fragment_in,
						  fragment_size);
	}

	return -EFAULT;
}

size_t module_adapter_heap_usage(struct processing_module *mod, size_t *hwm)
{
	struct module_resources *res = &mod->priv.resources;

	if (hwm)
		*hwm = res->heap_high_water_mark;

	return res->heap_usage;
}

/*
 * Module configuration: the initial configuration and the runtime
 * configuration, received in fragments
 */

/*
 * A DP module keeps its configuration buffers in its own memory, and reuses
 * them when they are large enough. Those of an LL module have the exact size.
 */
static bool module_cfg_in_mod_heap(const struct processing_module *mod)
{
	return mod->dev->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP;
}

static void *module_cfg_alloc(struct processing_module *mod, size_t size)
{
	if (module_cfg_in_mod_heap(mod))
		return mod_alloc_ext(mod, SOF_MEM_FLAG_USER | SOF_MEM_FLAG_LARGE_BUFFER, size, 0);

	return rballoc(SOF_MEM_FLAG_USER | SOF_MEM_FLAG_LARGE_BUFFER, size);
}

static void module_cfg_release(struct processing_module *mod, void *ptr)
{
	if (!ptr)
		return;

	if (module_cfg_in_mod_heap(mod))
		mod_free(mod, ptr);
	else
		rfree(ptr);
}

static void *module_cfg_buf_get(struct processing_module *mod, void **buf, size_t *buf_size,
				size_t size)
{
	bool fits = module_cfg_in_mod_heap(mod) ? *buf_size >= size : *buf_size == size;

	if (!*buf || !fits) {
		module_cfg_release(mod, *buf);
		*buf = module_cfg_alloc(mod, size);
		*buf_size = *buf ? size : 0;
	}

	return *buf;
}

static void module_cfg_free(struct processing_module *mod, void **buf, size_t *buf_size)
{
	module_cfg_release(mod, *buf);
	*buf = NULL;
	*buf_size = 0;
}

static void *module_cfg_staging_get(struct processing_module *mod, size_t size)
{
	if (!module_cfg_in_mod_heap(mod))
		return module_cfg_alloc(mod, size);

	return module_cfg_buf_get(mod, &mod->cfg_staging, &mod->cfg_staging_size, size);
}

static void module_cfg_staging_put(struct processing_module *mod, void *buf)
{
	if (!module_cfg_in_mod_heap(mod))
		module_cfg_release(mod, buf);
}

int module_load_config(struct comp_dev *dev, const void *cfg, size_t size)
{
	struct processing_module *mod = comp_mod(dev);
	struct module_config *dst = &mod->priv.cfg;

	if (!cfg || !size)
		return -EINVAL;

	if (!module_cfg_buf_get(mod, &dst->data, &mod->cfg_data_size, size))
		return -ENOMEM;

	memcpy(dst->data, cfg, size);
	dst->size = size;
	dst->avail = true;

	return 0;
}

int module_set_configuration(struct processing_module *mod, uint32_t config_id,
			     enum module_cfg_fragment_position pos, size_t data_offset_size,
			     const uint8_t *fragment, size_t fragment_size,
			     uint8_t *response, size_t response_size)
{
	struct module_data *md = &mod->priv;
	size_t offset = 0;
	int ret;

	switch (pos) {
	case MODULE_CFG_FRAGMENT_FIRST:
	case MODULE_CFG_FRAGMENT_SINGLE:
		/* the first fragment has the size of the whole configuration */
		if (md->runtime_params)
			return -EBUSY;
		if (!data_offset_size)
			return 0;
		if (data_offset_size > CONFIG_MODULE_MAX_BLOB_SIZE)
			return -EINVAL;
		/* the fragment is part of the configuration, SOF does not check it */
		if (fragment_size > data_offset_size)
			return -EINVAL;

		md->runtime_params = module_cfg_staging_get(mod, data_offset_size);
		if (!md->runtime_params)
			return -ENOMEM;
		md->new_cfg_size = data_offset_size;
		memset(md->runtime_params, 0, data_offset_size);
		break;
	default:
		/* the next fragments have their offset in it */
		if (!md->runtime_params)
			return -EIO;
		offset = data_offset_size;
		if (offset > md->new_cfg_size || fragment_size > md->new_cfg_size - offset)
			return -EINVAL;
		break;
	}

	memcpy((uint8_t *)md->runtime_params + offset, fragment, fragment_size);

	if (pos == MODULE_CFG_FRAGMENT_MIDDLE || pos == MODULE_CFG_FRAGMENT_FIRST)
		return 0;

	ret = module_load_config(mod->dev, md->runtime_params, md->new_cfg_size);

	md->new_cfg_size = 0;
	module_cfg_staging_put(mod, md->runtime_params);
	md->runtime_params = NULL;

	return ret;
}

int module_set_large_config(struct comp_dev *dev, uint32_t param_id, bool first_block,
			    bool last_block, uint32_t data_offset_size, const char *data)
{
	struct processing_module *mod = comp_mod(dev);
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct module_data *md = &mod->priv;
	enum module_cfg_fragment_position pos;
	size_t fragment_size;

	pos = first_last_block_to_frag_pos(first_block, last_block);

	switch (pos) {
	case MODULE_CFG_FRAGMENT_SINGLE:
		fragment_size = data_offset_size;
		break;
	case MODULE_CFG_FRAGMENT_MIDDLE:
		fragment_size = MAILBOX_DSPBOX_SIZE;
		break;
	case MODULE_CFG_FRAGMENT_FIRST:
		if (md->runtime_params)
			return -EBUSY;
		md->new_cfg_size = data_offset_size;
		fragment_size = MAILBOX_DSPBOX_SIZE;
		break;
	case MODULE_CFG_FRAGMENT_LAST:
		fragment_size = md->new_cfg_size - data_offset_size;
		break;
	default:
		return -EINVAL;
	}

	if (fragment_size > MAILBOX_HOSTBOX_SIZE)
		return -EINVAL;

	if (!ops->set_configuration)
		return 0;

	return ops->set_configuration(mod, param_id, pos, data_offset_size,
				      (const uint8_t *)data, fragment_size, NULL, 0);
}

int module_get_large_config(struct comp_dev *dev, uint32_t param_id, bool first_block,
			    bool last_block, uint32_t *data_offset_size, char *data)
{
	struct processing_module *mod = comp_mod(dev);
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct module_data *md = &mod->priv;
	size_t fragment_size;

	if (first_block) {
		fragment_size = last_block ? md->cfg.size : SOF_IPC_MSG_MAX_SIZE;
	} else if (!last_block) {
		fragment_size = SOF_IPC_MSG_MAX_SIZE;
	} else {
		if (*data_offset_size > md->cfg.size)
			return -EINVAL;
		fragment_size = md->cfg.size - *data_offset_size;
	}

	/* the host must not take a missing getter for an empty configuration */
	if (!ops->get_configuration)
		return -EIO;

	return ops->get_configuration(mod, param_id, data_offset_size, (uint8_t *)data,
				      fragment_size);
}

int module_adapter_get_attribute(struct comp_dev *dev, uint32_t type, void *value)
{
	struct processing_module *mod = comp_mod(dev);
	const struct module_interface *ops = dev->drv->adapter_ops;

	switch (type) {
	case COMP_ATTR_BASE_CONFIG:
		memcpy(value, &mod->priv.cfg.base_cfg, sizeof(mod->priv.cfg.base_cfg));
		return 0;
	case COMP_ATTR_IPC4_CONFIG:
		return ops->get_config_param ? ops->get_config_param(mod, value) : -ENOEXEC;
	default:
		return -EINVAL;
	}
}

int module_adapter_set_attribute(struct comp_dev *dev, uint32_t type, void *value)
{
	struct processing_module *mod = comp_mod(dev);
	const struct module_interface *ops = dev->drv->adapter_ops;

	if (type != COMP_ATTR_IPC4_CONFIG)
		return -EINVAL;

	return ops->set_config_param ? ops->set_config_param(mod, *(uint32_t *)value) : -ENOEXEC;
}

/*
 * Creation
 */

/* the objects of an extended init: DP data and the module data */
int module_ext_init_decode(const struct comp_driver *drv, struct module_ext_init_data *ext_data,
			   struct ipc_config_process *spec)
{
	const struct ipc4_module_init_ext_init *ext_init =
		(const struct ipc4_module_init_ext_init *)spec->data;
	const struct ipc4_module_init_ext_object *obj;
	bool last_object;

	if (spec->size < sizeof(*ext_init))
		return -EINVAL;

	last_object = !ext_init->data_obj_array;
	obj = (const struct ipc4_module_init_ext_object *)(ext_init + 1);

	while (!last_object) {
		const struct ipc4_module_init_ext_object *next_obj =
			(const void *)((const uint32_t *)(obj + 1) + obj->object_words);

		if ((const unsigned char *)next_obj - spec->data > spec->size)
			return -EINVAL;

		switch (obj->object_id) {
		case IPC4_MOD_INIT_DATA_ID_DP_DATA:
			if (obj->object_words * sizeof(uint32_t) >=
			    sizeof(struct ipc4_module_init_ext_obj_dp_data))
				ext_data->dp_data = (const void *)(obj + 1);
			break;
		case IPC4_MOD_INIT_DATA_ID_MODULE_DATA:
			ext_data->module_data = (const void *)(obj + 1);
			ext_data->module_data_size = obj->object_words * sizeof(uint32_t);
			break;
		default:
			break;
		}

		last_object = obj->last_object;
		obj = next_obj;
	}

	spec->size -= (const unsigned char *)obj - spec->data;
	spec->data = (const unsigned char *)obj;

	return 0;
}

/* the base configuration, the pin formats and the init data of a module */
static int module_init_data(struct processing_module *mod, const struct comp_ipc_config *config,
			    const struct ipc_config_process *spec)
{
	const struct ipc4_base_module_extended_cfg *cfg = (const void *)spec->data;
	struct module_config *dst = &mod->priv.cfg;
	size_t cfgsz = spec->size;

	if (!cfg || cfgsz > MAILBOX_HOSTBOX_SIZE || cfgsz < sizeof(cfg->base_cfg))
		return -EINVAL;

	dst->base_cfg = cfg->base_cfg;
	dst->size = cfgsz;

	if (!dst->base_cfg.audio_fmt.channels_count ||
	    dst->base_cfg.audio_fmt.channels_count > CONFIG_PLATFORM_MAX_CHANNELS)
		return -EINVAL;

	/* the pin formats follow the extended base configuration */
	if (cfgsz >= sizeof(*cfg)) {
		uint32_t n_in = cfg->base_cfg_ext.nb_input_pins;
		uint32_t n_out = cfg->base_cfg_ext.nb_output_pins;
		size_t pinsz = n_in * sizeof(*dst->input_pins) + n_out * sizeof(*dst->output_pins);

		if (cfgsz == sizeof(*cfg) + pinsz) {
			if (n_in > IPC4_MAX_SRC_QUEUE || n_out > IPC4_MAX_DST_QUEUE)
				return -EINVAL;

			dst->nb_input_pins = n_in;
			dst->nb_output_pins = n_out;
			dst->input_pins = sof_ctx_alloc(mod->priv.resources.alloc,
							SOF_MEM_FLAG_USER, pinsz, 0);
			if (!dst->input_pins)
				return -ENOMEM;
			dst->output_pins = (void *)&dst->input_pins[n_in];
			memcpy(dst->input_pins, &cfg->base_cfg_ext.pin_formats[0], pinsz);
		}
	}

	/* valid until module_init() returns */
	dst->init_data = cfg;
	if (!config->ipc_extended_init || !dst->ext_data->module_data)
		dst->avail = true;

	return 0;
}

void module_adapter_set_params(struct processing_module *mod, struct sof_ipc_stream_params *params)
{
	ipc4_base_module_cfg_to_stream_params(&mod->priv.cfg.base_cfg, params);
}

/* the stream parameters of a module, from its base configuration */
int module_adapter_params(struct comp_dev *dev, struct sof_ipc_stream_params *params)
{
	struct processing_module *mod = comp_mod(dev);
	struct sof_ipc_stream_params *stream_params;

	module_adapter_set_params(mod, params);

	mod_free(mod, mod->stream_params);
	mod->stream_params = NULL;

	stream_params = mod_alloc(mod, sizeof(*stream_params) + params->ext_data_length);
	if (!stream_params)
		return -ENOMEM;

	memcpy(stream_params, params, sizeof(*params));
	if (params->ext_data_length)
		memcpy(stream_params->data, params->data, params->ext_data_length);
	mod->stream_params = stream_params;

	return 0;
}

static void module_adapter_mem_free(struct processing_module *mod)
{
	struct mod_alloc_ctx *alloc = mod->priv.resources.alloc;

	sof_ctx_free(alloc, mod->priv.cfg.input_pins);
	sof_ctx_free(alloc, mod->dev);
	sof_ctx_free(alloc, mod);
	sof_heap_free(alloc->heap, alloc);
}

int module_init(struct processing_module *mod)
{
	const struct module_interface *ops = mod->dev->drv->adapter_ops;
	int ret;

	/* a module must process */
	if (!ops || !ops->init || !ops->process)
		return -EIO;

	ret = ops->init(mod);
	if (ret)
		mod_free_all(mod);

	return ret;
}

int module_free(struct processing_module *mod)
{
	const struct module_interface *ops = mod->dev->drv->adapter_ops;
	struct module_data *md = &mod->priv;

	if (ops->free && ops->free(mod))
		LOG_WRN_COMP(mod->dev, "module free failed");

	md->cfg.avail = false;
	md->cfg.size = 0;
	module_cfg_free(mod, &md->cfg.data, &mod->cfg_data_size);
	if (md->runtime_params) {
		module_cfg_staging_put(mod, md->runtime_params);
		md->runtime_params = NULL;
	}
	module_cfg_free(mod, &mod->cfg_staging, &mod->cfg_staging_size);

	return 0;
}

struct comp_dev *module_adapter_new_ext(const struct comp_driver *drv,
					const struct comp_ipc_config *config,
					const void *const_spec, void *mod_priv,
					struct userspace_context *user_ctx)
{
	struct ipc_config_process spec = *(const struct ipc_config_process *)const_spec;
	struct module_ext_init_data ext_data = { 0 };
	struct sof_ipc_stream_params params;
	struct ipc_comp_dev *ipc_pipe;
	struct processing_module *mod;
	struct mod_alloc_ctx *alloc;
	struct comp_dev *dev;
	int ret;

	if (!config)
		return NULL;

	if (config->ipc_extended_init && module_ext_init_decode(drv, &ext_data, &spec))
		return NULL;

	/* the module memory is freed with the module */
	alloc = rzalloc(SOF_MEM_FLAG_USER, sizeof(*alloc));
	if (!alloc)
		return NULL;

	mod = sof_ctx_zalloc(alloc, SOF_MEM_FLAG_USER, sizeof(*mod), 0);
	dev = sof_ctx_zalloc(alloc, SOF_MEM_FLAG_USER, sizeof(*dev), 0);
	if (!mod || !dev) {
		sof_ctx_free(alloc, mod);
		sof_ctx_free(alloc, dev);
		rfree(alloc);
		return NULL;
	}

	mod->priv.resources.alloc = alloc;
	mod_resource_init(mod);

	comp_init(drv, dev, sizeof(*dev));
	dev->ipc_config = *config;
	mod->dev = dev;
	dev->mod = mod;
	module_set_private_data(mod, mod_priv);

	/* only valid during creation, it points to the IPC payload */
	mod->priv.cfg.ext_data = &ext_data;

	ipc_pipe = ipc_get_comp_by_ppl_id(ipc_get(), COMP_TYPE_PIPELINE, config->pipeline_id, 0);
	if (ipc_pipe) {
		dev->pipeline = ipc_pipe->pipeline;
		/* LL modules run with the period of their pipeline */
		if (config->proc_domain == COMP_PROCESSING_DOMAIN_LL)
			dev->period = ipc_pipe->pipeline->period;
	}

	if (config->proc_domain == COMP_PROCESSING_DOMAIN_DP) {
		const struct scheduler_dp_module dpm = {
			.mod = mod,
			.dev = dev,
			.drv = drv,
			.comp_id = config->id,
			.core = config->core,
		};

		if (pipeline_comp_dp_task_init(&dpm, &ext_data)) {
			LOG_ERR("DP task creation failed");
			goto err;
		}
	}

	ret = module_init_data(mod, config, &spec);
	if (ret)
		goto err_task;

	/* modules with more than one source or sink set their maximum */
	mod->max_sources = 1;
	mod->max_sinks = 1;

	ret = module_init(mod);
	if (ret)
		goto err_task;

	mod->priv.cfg.init_data = NULL;
	dev->state = COMP_STATE_READY;

	ret = module_adapter_params(dev, &params);
	if (ret) {
		module_free(mod);
		goto err_task;
	}

	component_set_nearest_period_frames(dev, params.rate);
	mod->priv.cfg.ext_data = NULL;

	return dev;

err_task:
	if (dev->task)
		schedule_task_free(dev->task);
err:
	mod_free_all(mod);
	module_adapter_mem_free(mod);
	return NULL;
}

struct comp_dev *module_adapter_new(const struct comp_driver *drv,
				    const struct comp_ipc_config *config, const void *spec)
{
	return module_adapter_new_ext(drv, config, spec, NULL, NULL);
}

void module_adapter_free(struct comp_dev *dev)
{
	struct processing_module *mod = comp_mod(dev);

	module_free(mod);

	if (dev->task)
		schedule_task_free(dev->task);

	mod_free(mod, mod->stream_params);
	mod_free_all(mod);
	module_adapter_mem_free(mod);
}

/*
 * Binding
 */

/* the sink and source API of the buffers of a module */
static void module_adapter_update_sinks_sources(struct comp_dev *dev)
{
	struct processing_module *mod = comp_mod(dev);
	struct comp_buffer *buffer;
	int i = 0;

	comp_dev_for_each_consumer(dev, buffer)
		mod->sinks[i++] = audio_buffer_get_sink(&buffer->audio_buffer);
	mod->num_of_sinks = i;

	i = 0;
	comp_dev_for_each_producer(dev, buffer)
		mod->sources[i++] = audio_buffer_get_source(&buffer->audio_buffer);
	mod->num_of_sources = i;
}

/* the format of the buffer bound to an input pin: the base configuration or the pin format */
static void module_update_source_buffer_params(struct processing_module *mod,
					       const struct bind_info *bind_data)
{
	uint32_t dst_queue = bind_data->ipc4_data->extension.r.dst_queue;
	struct module_config *dst = &mod->priv.cfg;
	struct sof_ipc_stream_params params;
	struct comp_buffer *buffer;

	if (bind_data->bind_type != COMP_BIND_TYPE_SOURCE)
		return;

	comp_dev_for_each_producer(mod->dev, buffer) {
		if (IPC4_SINK_QUEUE_ID(buffer->stream.runtime_stream_params.id) != dst_queue)
			continue;

		if (!dst_queue || dst_queue >= dst->nb_input_pins) {
			buffer_set_params(buffer, mod->stream_params, BUFFER_UPDATE_FORCE);
		} else {
			ipc4_audio_format_to_stream_params(&dst->input_pins[dst_queue].audio_fmt,
							   &params);
			buffer_set_params(buffer, &params, BUFFER_UPDATE_FORCE);
		}
		return;
	}
}

int module_adapter_bind(struct comp_dev *dev, const struct bind_info *bind_data)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);
	struct comp_buffer *buffer;
	unsigned int count = 0;
	int ret;

	if (bind_data->bind_type == COMP_BIND_TYPE_SINK) {
		comp_dev_for_each_consumer(dev, buffer)
			count++;
	} else {
		comp_dev_for_each_producer(dev, buffer)
			count++;
	}
	if (count > CONFIG_MODULE_MAX_CONNECTIONS)
		return -EINVAL;

	module_update_source_buffer_params(mod, bind_data);

	ret = bind_data->bind_type == COMP_BIND_TYPE_SINK ? sink_bind(bind_data->sink, mod) :
							     source_bind(bind_data->source, mod);
	if (ret)
		return ret;

	if (ops->bind) {
		ret = ops->bind(mod, bind_data);
		if (ret < 0)
			return ret;
	}

	module_adapter_update_sinks_sources(dev);

	return 0;
}

int module_adapter_unbind(struct comp_dev *dev, const struct bind_info *unbind_data)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);
	int ret;

	ret = unbind_data->bind_type == COMP_BIND_TYPE_SINK ? sink_unbind(unbind_data->sink) :
							       source_unbind(unbind_data->source);
	if (ret)
		return ret;

	if (ops->unbind) {
		ret = ops->unbind(mod, unbind_data);
		if (ret < 0)
			return ret;
	}

	module_adapter_update_sinks_sources(dev);

	return 0;
}

/*
 * Processing
 */

/* the period of a DP module: its output block, or its input block for a sink-less module */
static void module_adapter_calculate_dp_period(struct comp_dev *dev)
{
	struct processing_module *mod = comp_mod(dev);
	unsigned int period = UINT32_MAX;
	int i;

	for (i = 0; i < mod->num_of_sinks; i++) {
		unsigned int sink_period = 1000000ULL * sink_get_min_free_space(mod->sinks[i]) /
					   (sink_get_frame_bytes(mod->sinks[i]) *
					    sink_get_rate(mod->sinks[i]));

		period = MIN(period, sink_period);
	}

	if (period == UINT32_MAX && mod->num_of_sources > 0) {
		size_t frame_bytes = source_get_frame_bytes(mod->sources[0]);
		unsigned int rate = source_get_rate(mod->sources[0]);

		period = frame_bytes && rate ?
			1000000ULL * source_get_min_available(mod->sources[0]) /
			(frame_bytes * rate) : 0;
	}

	dev->period = period;
}

int module_adapter_prepare(struct comp_dev *dev)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);
	struct comp_buffer *sink;
	int ret;

	if (!mod->stream_params) {
		struct sof_ipc_stream_params params;

		ret = module_adapter_params(dev, &params);
		if (ret)
			return ret;
	}

	if (ops->prepare) {
		ret = ops->prepare(mod, mod->sources, mod->num_of_sources, mod->sinks,
				   mod->num_of_sinks);
		if (ret) {
			if (ret != PPL_STATUS_PATH_STOP)
				LOG_ERR_COMP(dev, "module prepare failed %d", ret);
			return ret;
		}
	}

	/* the configuration has been applied */
	module_cfg_free(mod, &mod->priv.cfg.data, &mod->cfg_data_size);
	mod->priv.cfg.avail = false;

	if (dev->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP) {
		if (!dev->period)
			module_adapter_calculate_dp_period(dev);

		if (dev->period < LL_TIMER_PERIOD_US) {
			LOG_ERR_COMP(dev, "DP period %u us shorter than the LL period", dev->period);
			return -EINVAL;
		}

		/* whole LL periods */
		dev->period -= dev->period % LL_TIMER_PERIOD_US;
	}

	/* a mixer component can already run for another source */
	if (dev->state == COMP_STATE_ACTIVE)
		return PPL_STATUS_PATH_STOP;

	ret = comp_set_state(dev, COMP_TRIGGER_PREPARE);
	if (ret < 0)
		return ret;

	sink = comp_dev_get_first_data_consumer(dev);
	if (!sink && !comp_dev_get_first_data_producer(dev))
		return -EINVAL;

	mod->period_bytes = sink ? audio_stream_period_bytes(&sink->stream, dev->frames) : 0;

	return 0;
}

/* the LL side of a DP module: move its data between the LL buffers and its ring buffers */
static int module_adapter_copy_ring_buffers(struct comp_dev *dev)
{
	struct processing_module *mod = comp_mod(dev);
	struct comp_buffer *buffer;
	int err;

	comp_dev_for_each_producer(dev, buffer) {
		err = audio_buffer_sync_secondary_buffer(&buffer->audio_buffer, UINT_MAX);
		if (err)
			return err;
	}

	if (mod->dp_startup_delay)
		return 0;

	/* one block of the next module per LL period, it drains its input */
	comp_dev_for_each_consumer(dev, buffer) {
		struct sof_source *next = audio_buffer_get_source(&buffer->audio_buffer);

		err = audio_buffer_sync_secondary_buffer(&buffer->audio_buffer,
							 source_get_min_available(next));
		if (err)
			return err;
	}

	return 0;
}

int module_process_sink_src(struct processing_module *mod,
			    struct sof_source **sources, int num_of_sources,
			    struct sof_sink **sinks, int num_of_sinks)
{
	const struct module_interface *ops = mod->dev->drv->adapter_ops;
	int ret;

	ret = ops->process(mod, sources, num_of_sources, sinks, num_of_sinks);
	if (ret && ret != -ENOSPC && ret != -ENODATA) {
		LOG_ERR_COMP(mod->dev, "process failed %d", ret);
		return ret;
	}

	return 0;
}

int module_adapter_copy(struct comp_dev *dev)
{
	struct processing_module *mod = comp_mod(dev);
	int ret;
	int i;

	if (dev->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP)
		return module_adapter_copy_ring_buffers(dev);

	for (i = 0; i < mod->num_of_sources; i++)
		source_reset_num_of_processed_bytes(mod->sources[i]);
	for (i = 0; i < mod->num_of_sinks; i++)
		sink_reset_num_of_processed_bytes(mod->sinks[i]);

	ret = module_process_sink_src(mod, mod->sources, mod->num_of_sources, mod->sinks,
				      mod->num_of_sinks);

	for (i = 0; i < mod->num_of_sources; i++)
		mod->total_data_consumed += source_get_num_of_processed_bytes(mod->sources[i]);
	for (i = 0; i < mod->num_of_sinks; i++)
		mod->total_data_produced += sink_get_num_of_processed_bytes(mod->sinks[i]);

	return ret;
}

int module_adapter_set_state(struct processing_module *mod, struct comp_dev *dev, int cmd)
{
	return comp_set_state(dev, cmd);
}

int module_adapter_trigger(struct comp_dev *dev, int cmd)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);

	if (ops->trigger) {
		uint16_t state = dev->state;
		int ret = ops->trigger(mod, cmd);

		if (ret)
			return ret;

		/*
		 * As the SOF module adapter does: set the component state after
		 * the module trigger operation, unless the module has set it.
		 */
		if (dev->state != state)
			return 0;

		return comp_set_state(dev, cmd);
	}

	return module_adapter_set_state(mod, dev, cmd);
}

int module_adapter_reset(struct comp_dev *dev)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);
	struct module_data *md = &mod->priv;
	int ret;

	/* a DP module stops processing first */
	if (dev->ipc_config.proc_domain == COMP_PROCESSING_DOMAIN_DP && dev->task)
		schedule_task_cancel(dev->task);

	if (ops->reset) {
		ret = ops->reset(mod);
		if (ret) {
			if (ret != PPL_STATUS_PATH_STOP)
				LOG_ERR_COMP(dev, "module reset failed %d", ret);
			return ret;
		}
	}

	md->cfg.avail = false;
	md->cfg.size = 0;
	module_cfg_free(mod, &md->cfg.data, &mod->cfg_data_size);

	mod->total_data_consumed = 0;
	mod->total_data_produced = 0;
	mod_free(mod, mod->stream_params);
	mod->stream_params = NULL;

	return comp_set_state(dev, COMP_TRIGGER_RESET);
}

uint64_t module_adapter_get_total_data_processed(struct comp_dev *dev, uint32_t stream_no,
						 bool input)
{
	const struct module_interface *ops = dev->drv->adapter_ops;
	struct processing_module *mod = comp_mod(dev);

	if (ops->endpoint_ops && ops->endpoint_ops->get_total_data_processed)
		return ops->endpoint_ops->get_total_data_processed(dev, stream_no, input);

	/* SOF returns them the other way round */
	return input ? mod->total_data_consumed : mod->total_data_produced;
}

/* endpoint operations: there are no host or DAI endpoints on the host */

int module_adapter_get_hw_params(struct comp_dev *dev, struct sof_ipc_stream_params *params,
				 int dir)
{
	return -EOPNOTSUPP;
}

int module_adapter_position(struct comp_dev *dev, struct sof_ipc_stream_posn *posn)
{
	return -EOPNOTSUPP;
}

int module_adapter_ts_config_op(struct comp_dev *dev)
{
	return -EOPNOTSUPP;
}

int module_adapter_ts_start_op(struct comp_dev *dev)
{
	return -EOPNOTSUPP;
}

int module_adapter_ts_stop_op(struct comp_dev *dev)
{
	return -EOPNOTSUPP;
}

int module_adapter_ts_get_op(struct comp_dev *dev, struct timestamp_data *tsd)
{
	return -EOPNOTSUPP;
}
