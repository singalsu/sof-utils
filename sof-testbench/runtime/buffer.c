// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/*
 * Buffers of the testbench host runtime.
 *
 * - struct comp_buffer: the circular audio_stream buffer between two
 *   modules, created by a bind.
 * - struct ring_buffer: the buffer a DP module reads and writes, attached to
 *   the comp_buffer on its side as its secondary buffer.
 *
 * Both provide the SOF sink/source API to the modules. The host memory is
 * coherent: there is no cache maintenance. The buffers between the core
 * threads are locked, or use atomic offsets.
 */

#include <sof/lib/alloc.h>
#include <sof/audio/audio_buffer.h>
#include <sof/audio/audio_stream.h>
#include <sof/audio/buffer.h>
#include <sof/audio/component.h>
#include <sof/audio/module_adapter/module/generic.h>
#include <sof/audio/ring_buffer.h>
#include <sof/audio/sink_api.h>
#include <sof/audio/sink_source_utils.h>
#include <sof/audio/source_api.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <zephyr/logging/log.h>

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

LOG_MODULE_REGISTER(buffer, CONFIG_SOF_LOG_LEVEL);

SOF_DEFINE_REG_UUID(buffer);


/*
 * The buffers shared between the core threads take one lock, recursive for
 * a thread. The Xtensa simulator build has one thread only.
 */
#if !defined(__XTENSA__) && !defined(CONFIG_XT_SIMULATOR)
static volatile int shared_buf_lock;
static __thread int shared_buf_lock_depth;

static void comp_buffer_shared_lock(struct comp_buffer *buffer)
{
	if (buffer && audio_buffer_is_shared(&buffer->audio_buffer) &&
	    shared_buf_lock_depth++ == 0)
		while (__atomic_test_and_set(&shared_buf_lock, __ATOMIC_ACQUIRE))
			;
}

static void comp_buffer_shared_unlock(struct comp_buffer *buffer)
{
	if (buffer && audio_buffer_is_shared(&buffer->audio_buffer) &&
	    --shared_buf_lock_depth == 0)
		__atomic_clear(&shared_buf_lock, __ATOMIC_RELEASE);
}

#define tb_atomic_load(p)	__atomic_load_n(p, __ATOMIC_ACQUIRE)
#define tb_atomic_store(p, v)	__atomic_store_n(p, v, __ATOMIC_RELEASE)
#else
static void comp_buffer_shared_lock(struct comp_buffer *buffer) {}
static void comp_buffer_shared_unlock(struct comp_buffer *buffer) {}

#define tb_atomic_load(p)	(*(p))
#define tb_atomic_store(p, v)	(*(p) = (v))
#endif

/*
 * Audio buffer: the sink/source API common to both buffer types
 */

static int audio_buffer_set_ipc_params_default(struct sof_audio_buffer *buffer,
					       struct sof_ipc_stream_params *params,
					       bool force_update)
{
	struct sof_audio_stream_params *stream_params = audio_buffer_get_stream_params(buffer);

	if (audio_buffer_hw_params_configured(buffer) && !force_update)
		return 0;

	stream_params->frame_fmt = params->frame_fmt;
	stream_params->rate = params->rate;
	stream_params->channels = params->channels;
	stream_params->buffer_fmt = params->buffer_fmt;
	audio_buffer_set_hw_params_configured(buffer);

	return buffer->ops->on_audio_format_set ? buffer->ops->on_audio_format_set(buffer) : 0;
}

static int audio_buffer_set_ipc_params(struct sof_audio_buffer *buffer,
				       struct sof_ipc_stream_params *params, bool force_update)
{
	if (buffer->ops->audio_set_ipc_params)
		return buffer->ops->audio_set_ipc_params(buffer, params, force_update);

	return audio_buffer_set_ipc_params_default(buffer, params, force_update);
}

static int audio_buffer_format_set(struct sof_audio_buffer *buffer)
{
	return buffer->ops->on_audio_format_set ? buffer->ops->on_audio_format_set(buffer) : 0;
}

static int audio_buffer_set_alignment(struct sof_audio_buffer *buffer, uint32_t byte_align,
				      uint32_t frame_align_req)
{
	if (buffer->ops->set_alignment_constants)
		return buffer->ops->set_alignment_constants(buffer, byte_align, frame_align_req);

	return 0;
}

int audio_buffer_sink_set_ipc_params(struct sof_sink *sink, struct sof_ipc_stream_params *params,
				     bool force_update)
{
	return audio_buffer_set_ipc_params(sof_audio_buffer_from_sink(sink), params,
					   force_update);
}

int audio_buffer_source_set_ipc_params(struct sof_source *source,
				       struct sof_ipc_stream_params *params, bool force_update)
{
	return audio_buffer_set_ipc_params(sof_audio_buffer_from_source(source), params,
					   force_update);
}

int audio_buffer_sink_on_audio_format_set(struct sof_sink *sink)
{
	return audio_buffer_format_set(sof_audio_buffer_from_sink(sink));
}

int audio_buffer_source_on_audio_format_set(struct sof_source *source)
{
	return audio_buffer_format_set(sof_audio_buffer_from_source(source));
}

int audio_buffer_sink_set_alignment_constants(struct sof_sink *sink, const uint32_t byte_align,
					      const uint32_t frame_align_req)
{
	return audio_buffer_set_alignment(sof_audio_buffer_from_sink(sink), byte_align,
					  frame_align_req);
}

int audio_buffer_source_set_alignment_constants(struct sof_source *source,
						const uint32_t byte_align,
						const uint32_t frame_align_req)
{
	return audio_buffer_set_alignment(sof_audio_buffer_from_source(source), byte_align,
					  frame_align_req);
}

/* last feeding time: the microseconds of data in the buffer */
uint32_t audio_buffer_sink_get_lft(struct sof_sink *sink)
{
	struct sof_audio_buffer *buffer = sof_audio_buffer_from_sink(sink);
	size_t bytes_per_sec = sink_get_frame_bytes(&buffer->_sink_api) *
			       sink_get_rate(&buffer->_sink_api);
	size_t bytes_per_ms = (bytes_per_sec + 999) / 1000;

	return 1000 * source_get_data_available(&buffer->_source_api) / bytes_per_ms;
}

void audio_buffer_init(struct sof_audio_buffer *buffer, uint32_t buffer_type, bool is_shared,
		       const struct source_ops *source_ops, const struct sink_ops *sink_ops,
		       const struct audio_buffer_ops *audio_buffer_ops,
		       struct sof_audio_stream_params *audio_stream_params)
{
	buffer->buffer_type = buffer_type;
	buffer->ops = audio_buffer_ops;
	buffer->audio_stream_params = audio_stream_params;
	buffer->is_shared = is_shared;
	source_init(audio_buffer_get_source(buffer), source_ops,
		    audio_buffer_get_stream_params(buffer));
	sink_init(audio_buffer_get_sink(buffer), sink_ops, audio_buffer_get_stream_params(buffer));
}

void audio_buffer_free(struct sof_audio_buffer *buffer)
{
	if (!buffer)
		return;

	audio_buffer_free(buffer->secondary_buffer_sink);
	audio_buffer_free(buffer->secondary_buffer_source);
	buffer->ops->free(buffer);
}

int audio_buffer_attach_secondary_buffer(struct sof_audio_buffer *buffer, bool at_input,
					 struct sof_audio_buffer *secondary_buffer)
{
	if (buffer->secondary_buffer_sink || buffer->secondary_buffer_source)
		return -EINVAL;

	/* the secondary buffer shares the stream parameters of the primary */
	secondary_buffer->audio_stream_params = buffer->audio_stream_params;
	secondary_buffer->_sink_api.audio_stream_params = buffer->audio_stream_params;
	secondary_buffer->_source_api.audio_stream_params = buffer->audio_stream_params;

	if (at_input)
		buffer->secondary_buffer_sink = secondary_buffer;
	else
		buffer->secondary_buffer_source = secondary_buffer;

	return 0;
}

/* move up to @limit bytes between a buffer and its secondary buffer */
int audio_buffer_sync_secondary_buffer(struct sof_audio_buffer *buffer, size_t limit)
{
	struct sof_source *data_src;
	struct sof_sink *data_dst;

	if (buffer->secondary_buffer_sink) {
		data_src = audio_buffer_get_source(buffer->secondary_buffer_sink);
		data_dst = &buffer->_sink_api;
	} else if (buffer->secondary_buffer_source) {
		data_src = &buffer->_source_api;
		data_dst = audio_buffer_get_sink(buffer->secondary_buffer_source);
	} else {
		return -EINVAL;
	}

	return source_to_sink_copy(data_src, data_dst, true,
				   MIN(MIN(source_get_data_available(data_src),
					   sink_get_free_size(data_dst)), limit));
}

/*
 * comp_buffer
 */

static size_t comp_buffer_get_data_available(struct sof_source *source)
{
	struct comp_buffer *buffer = comp_buffer_get_from_source(source);
	size_t avail;

	comp_buffer_shared_lock(buffer);
	avail = audio_stream_get_avail_bytes(&buffer->stream);
	comp_buffer_shared_unlock(buffer);

	return avail;
}

static int comp_buffer_get_data(struct sof_source *source, size_t req_size,
				void const **data_ptr, void const **buffer_start,
				size_t *buffer_size)
{
	struct comp_buffer *buffer = comp_buffer_get_from_source(source);
	int ret = -ENODATA;

	comp_buffer_shared_lock(buffer);
	if (req_size <= audio_stream_get_avail_bytes(&buffer->stream)) {
		*data_ptr = buffer->stream.r_ptr;
		*buffer_start = buffer->stream.addr;
		*buffer_size = buffer->stream.size;
		ret = 0;
	}
	comp_buffer_shared_unlock(buffer);

	return ret;
}

static int comp_buffer_release_data(struct sof_source *source, size_t free_size)
{
	struct comp_buffer *buffer = comp_buffer_get_from_source(source);

	if (free_size) {
		comp_buffer_shared_lock(buffer);
		audio_stream_consume(&buffer->stream, free_size);
		comp_buffer_shared_unlock(buffer);
	}

	return 0;
}

static size_t comp_buffer_get_free_size(struct sof_sink *sink)
{
	struct comp_buffer *buffer = comp_buffer_get_from_sink(sink);
	size_t free_size;

	comp_buffer_shared_lock(buffer);
	free_size = audio_stream_get_free_bytes(&buffer->stream);
	comp_buffer_shared_unlock(buffer);

	return free_size;
}

static int comp_buffer_get_buffer(struct sof_sink *sink, size_t req_size,
				  void **data_ptr, void **buffer_start, size_t *buffer_size)
{
	struct comp_buffer *buffer = comp_buffer_get_from_sink(sink);
	int ret = -ENODATA;

	comp_buffer_shared_lock(buffer);
	if (req_size <= audio_stream_get_free_bytes(&buffer->stream)) {
		*data_ptr = buffer->stream.w_ptr;
		*buffer_start = buffer->stream.addr;
		*buffer_size = buffer->stream.size;
		ret = 0;
	}
	comp_buffer_shared_unlock(buffer);

	return ret;
}

static int comp_buffer_commit_buffer(struct sof_sink *sink, size_t commit_size)
{
	comp_update_buffer_produce(comp_buffer_get_from_sink(sink), commit_size);

	return 0;
}

static int comp_buffer_sink_get_state(struct sof_sink *sink)
{
	return comp_get_state(comp_buffer_get_sink_component(comp_buffer_get_from_sink(sink)));
}

static int comp_buffer_source_get_state(struct sof_source *source)
{
	struct comp_buffer *buffer = comp_buffer_get_from_source(source);

	return comp_get_state(comp_buffer_get_source_component(buffer));
}

static int comp_buffer_sink_set_size(struct sof_sink *sink, size_t size)
{
	struct comp_buffer *buffer = comp_buffer_get_from_sink(sink);

	return buffer_set_size(buffer, size, buffer->stream.byte_align_req);
}

static int comp_buffer_source_set_size(struct sof_source *source, size_t size)
{
	struct comp_buffer *buffer = comp_buffer_get_from_source(source);

	return buffer_set_size(buffer, size, buffer->stream.byte_align_req);
}

static int comp_buffer_set_ipc_params(struct sof_audio_buffer *audio_buffer,
				      struct sof_ipc_stream_params *params, bool force_update)
{
	return buffer_set_params(container_of(audio_buffer, struct comp_buffer, audio_buffer),
				 params, force_update);
}

static int comp_buffer_format_set(struct sof_audio_buffer *audio_buffer)
{
	audio_stream_recalc_align(&container_of(audio_buffer, struct comp_buffer,
						audio_buffer)->stream);
	return 0;
}

static int comp_buffer_set_alignment_constants(struct sof_audio_buffer *audio_buffer,
					       const uint32_t byte_align,
					       const uint32_t frame_align_req)
{
	audio_stream_set_align(byte_align, frame_align_req,
			       &container_of(audio_buffer, struct comp_buffer,
					     audio_buffer)->stream);
	return 0;
}

static void comp_buffer_reset(struct sof_audio_buffer *audio_buffer)
{
	struct comp_buffer *buffer = container_of(audio_buffer, struct comp_buffer, audio_buffer);

	audio_stream_reset(&buffer->stream);
	buffer_zero(buffer);
}

static void comp_buffer_free(struct sof_audio_buffer *audio_buffer)
{
	struct comp_buffer *buffer = container_of(audio_buffer, struct comp_buffer, audio_buffer);
	struct mod_alloc_ctx *alloc = audio_buffer->alloc;

	sof_ctx_free(alloc, buffer->stream.addr);
	sof_ctx_free(alloc, buffer);
}

static const struct source_ops comp_buffer_source_ops = {
	.get_data_available = comp_buffer_get_data_available,
	.get_data = comp_buffer_get_data,
	.release_data = comp_buffer_release_data,
	.audio_set_ipc_params = audio_buffer_source_set_ipc_params,
	.on_audio_format_set = audio_buffer_source_on_audio_format_set,
	.set_alignment_constants = audio_buffer_source_set_alignment_constants,
	.get_state = comp_buffer_source_get_state,
	.set_size = comp_buffer_source_set_size,
};

static const struct sink_ops comp_buffer_sink_ops = {
	.get_free_size = comp_buffer_get_free_size,
	.get_buffer = comp_buffer_get_buffer,
	.commit_buffer = comp_buffer_commit_buffer,
	.audio_set_ipc_params = audio_buffer_sink_set_ipc_params,
	.on_audio_format_set = audio_buffer_sink_on_audio_format_set,
	.set_alignment_constants = audio_buffer_sink_set_alignment_constants,
	.get_lft = audio_buffer_sink_get_lft,
	.get_state = comp_buffer_sink_get_state,
	.set_size = comp_buffer_sink_set_size,
};

static const struct audio_buffer_ops comp_buffer_ops = {
	.free = comp_buffer_free,
	.reset = comp_buffer_reset,
	.audio_set_ipc_params = comp_buffer_set_ipc_params,
	.on_audio_format_set = comp_buffer_format_set,
	.set_alignment_constants = comp_buffer_set_alignment_constants,
};

struct comp_buffer *buffer_alloc(struct mod_alloc_ctx *alloc, size_t size, uint32_t flags,
				 uint32_t align, bool is_shared)
{
	struct comp_buffer *buffer;
	void *stream_addr;

	if (!size)
		return NULL;

	stream_addr = sof_ctx_alloc(alloc, flags, size, align);
	if (!stream_addr)
		return NULL;

	if (is_shared)
		flags |= SOF_MEM_FLAG_COHERENT;

	buffer = sof_ctx_zalloc(alloc, flags, sizeof(*buffer), 0);
	if (!buffer) {
		sof_ctx_free(alloc, stream_addr);
		return NULL;
	}

	buffer->flags = flags;
	buffer->stream.runtime_stream_params.channels = 2;
	audio_buffer_init(&buffer->audio_buffer, BUFFER_TYPE_LEGACY_BUFFER, is_shared,
			  &comp_buffer_source_ops, &comp_buffer_sink_ops, &comp_buffer_ops,
			  &buffer->stream.runtime_stream_params);
	audio_stream_set_addr(&buffer->stream, stream_addr);
	buffer_init_stream(buffer, size);
	audio_stream_set_underrun(&buffer->stream, !!(flags & SOF_BUF_UNDERRUN_PERMITTED));
	audio_stream_set_overrun(&buffer->stream, !!(flags & SOF_BUF_OVERRUN_PERMITTED));
	buffer->audio_buffer.alloc = alloc;
	comp_buffer_reset_source_list(buffer);
	comp_buffer_reset_sink_list(buffer);

	return buffer;
}

void buffer_zero(struct comp_buffer *buffer)
{
	memset(audio_stream_get_addr(&buffer->stream), 0, audio_stream_get_size(&buffer->stream));
}

int buffer_set_size(struct comp_buffer *buffer, uint32_t size, uint32_t alignment)
{
	struct mod_alloc_ctx *alloc = buffer->audio_buffer.alloc;
	void *new_ptr;

	if (!size)
		return -EINVAL;

	if (size == audio_stream_get_size(&buffer->stream))
		return 0;

	new_ptr = sof_ctx_alloc(alloc, buffer->flags, size, alignment);
	if (!new_ptr) {
		/* a smaller size can reuse the current memory */
		if (size > audio_stream_get_size(&buffer->stream))
			return -ENOMEM;
	} else {
		sof_ctx_free(alloc, audio_stream_get_addr(&buffer->stream));
		audio_stream_set_addr(&buffer->stream, new_ptr);
	}

	buffer_init_stream(buffer, size);

	return 0;
}

int buffer_set_params(struct comp_buffer *buffer, struct sof_ipc_stream_params *params,
		      bool force_update)
{
	int i;

	if (!params)
		return -EINVAL;

	if (audio_buffer_hw_params_configured(&buffer->audio_buffer) && !force_update)
		return 0;

	if (audio_stream_set_params(&buffer->stream, params) < 0)
		return -EINVAL;

	audio_stream_set_buffer_fmt(&buffer->stream, params->buffer_fmt);
	for (i = 0; i < SOF_IPC_MAX_CHANNELS; i++)
		audio_buffer_set_chmap(&buffer->audio_buffer, i, params->chmap[i]);
	audio_buffer_set_hw_params_configured(&buffer->audio_buffer);

	return 0;
}

bool buffer_params_match(struct comp_buffer *buffer, struct sof_ipc_stream_params *params,
			 uint32_t flag)
{
	if ((flag & BUFF_PARAMS_FRAME_FMT) &&
	    audio_stream_get_frm_fmt(&buffer->stream) != params->frame_fmt)
		return false;
	if ((flag & BUFF_PARAMS_RATE) && audio_stream_get_rate(&buffer->stream) != params->rate)
		return false;
	if ((flag & BUFF_PARAMS_CHANNELS) &&
	    audio_stream_get_channels(&buffer->stream) != params->channels)
		return false;

	return true;
}

void comp_update_buffer_produce(struct comp_buffer *buffer, uint32_t bytes)
{
	if (!bytes)
		return;

	comp_buffer_shared_lock(buffer);
	audio_stream_produce(&buffer->stream, bytes);
	comp_buffer_shared_unlock(buffer);
}

void comp_update_buffer_consume(struct comp_buffer *buffer, uint32_t bytes)
{
	if (!bytes)
		return;

	comp_buffer_shared_lock(buffer);
	audio_stream_consume(&buffer->stream, bytes);
	comp_buffer_shared_unlock(buffer);
}

/* link a buffer into the buffer list @head of a component */
int buffer_attach(struct comp_buffer *buffer, sys_dlist_t *head, int dir)
{
	sys_dnode_t *list = dir == PPL_DIR_DOWNSTREAM ? &buffer->source_list :
							&buffer->sink_list;

	if (sys_dnode_is_linked(list))
		return -EALREADY;

	sys_dlist_prepend(head, list);

	return 0;
}

void buffer_detach(struct comp_buffer *buffer, sys_dlist_t *head, int dir)
{
	sys_dnode_t *node = dir == PPL_DIR_DOWNSTREAM ? &buffer->source_list : &buffer->sink_list;

	if (sys_dnode_is_linked(node))
		sys_dlist_remove(node);
}

/*
 * ring_buffer: two offsets in [0, 2 * size), so that a full and an empty
 * buffer differ
 */

static inline struct ring_buffer *ring_buffer_from_sink(struct sof_sink *sink)
{
	return container_of(sof_audio_buffer_from_sink(sink), struct ring_buffer, audio_buffer);
}

static inline struct ring_buffer *ring_buffer_from_source(struct sof_source *source)
{
	return container_of(sof_audio_buffer_from_source(source), struct ring_buffer,
			    audio_buffer);
}

static uint8_t *ring_buffer_get_pointer(struct ring_buffer *rb, size_t offset)
{
	if (offset >= rb->data_buffer_size)
		offset -= rb->data_buffer_size;

	return (uint8_t *)rb->_data_buffer + offset;
}

static size_t ring_buffer_inc_offset(struct ring_buffer *rb, size_t offset, size_t inc)
{
	offset += inc;
	if (offset >= 2 * rb->data_buffer_size)
		offset -= 2 * rb->data_buffer_size;

	return offset;
}

static size_t ring_buffer_avail(struct ring_buffer *rb)
{
	int32_t avail = (int32_t)tb_atomic_load(&rb->_write_offset) -
			(int32_t)tb_atomic_load(&rb->_read_offset);

	return avail < 0 ? 2 * rb->data_buffer_size + avail : avail;
}

static size_t ring_buffer_get_data_available(struct sof_source *source)
{
	return ring_buffer_avail(ring_buffer_from_source(source));
}

static size_t ring_buffer_get_free_size(struct sof_sink *sink)
{
	struct ring_buffer *rb = ring_buffer_from_sink(sink);

	return rb->data_buffer_size - ring_buffer_avail(rb);
}

static int ring_buffer_get_buffer(struct sof_sink *sink, size_t req_size,
				  void **data_ptr, void **buffer_start, size_t *buffer_size)
{
	struct ring_buffer *rb = ring_buffer_from_sink(sink);

	if (req_size > ring_buffer_get_free_size(sink))
		return -ENODATA;

	*data_ptr = ring_buffer_get_pointer(rb, rb->_write_offset);
	*buffer_start = (void *)rb->_data_buffer;
	*buffer_size = rb->data_buffer_size;

	return 0;
}

static int ring_buffer_commit_buffer(struct sof_sink *sink, size_t commit_size)
{
	struct ring_buffer *rb = ring_buffer_from_sink(sink);

	if (commit_size)
		tb_atomic_store(&rb->_write_offset,
				ring_buffer_inc_offset(rb, rb->_write_offset, commit_size));

	return 0;
}

static int ring_buffer_get_data(struct sof_source *source, size_t req_size,
				void const **data_ptr, void const **buffer_start,
				size_t *buffer_size)
{
	struct ring_buffer *rb = ring_buffer_from_source(source);

	if (req_size > ring_buffer_avail(rb))
		return -ENODATA;

	*data_ptr = ring_buffer_get_pointer(rb, rb->_read_offset);
	*buffer_start = (void *)rb->_data_buffer;
	*buffer_size = rb->data_buffer_size;

	return 0;
}

static int ring_buffer_release_data(struct sof_source *source, size_t free_size)
{
	struct ring_buffer *rb = ring_buffer_from_source(source);

	if (free_size)
		tb_atomic_store(&rb->_read_offset,
				ring_buffer_inc_offset(rb, rb->_read_offset, free_size));

	return 0;
}

static void ring_buffer_reset(struct sof_audio_buffer *audio_buffer)
{
	struct ring_buffer *rb = container_of(audio_buffer, struct ring_buffer, audio_buffer);

	rb->_write_offset = 0;
	rb->_read_offset = 0;
	memset((void *)rb->_data_buffer, 0, rb->data_buffer_size);
}

static void ring_buffer_free(struct sof_audio_buffer *audio_buffer)
{
	struct ring_buffer *rb = container_of(audio_buffer, struct ring_buffer, audio_buffer);

	sof_ctx_free(audio_buffer->alloc, (void *)rb->_data_buffer);
	sof_ctx_free(audio_buffer->alloc, rb);
}

static const struct source_ops ring_buffer_source_ops = {
	.get_data_available = ring_buffer_get_data_available,
	.get_data = ring_buffer_get_data,
	.release_data = ring_buffer_release_data,
	.audio_set_ipc_params = audio_buffer_source_set_ipc_params,
	.on_audio_format_set = audio_buffer_source_on_audio_format_set,
	.set_alignment_constants = audio_buffer_source_set_alignment_constants,
};

static const struct sink_ops ring_buffer_sink_ops = {
	.get_free_size = ring_buffer_get_free_size,
	.get_buffer = ring_buffer_get_buffer,
	.commit_buffer = ring_buffer_commit_buffer,
	.audio_set_ipc_params = audio_buffer_sink_set_ipc_params,
	.on_audio_format_set = audio_buffer_sink_on_audio_format_set,
	.set_alignment_constants = audio_buffer_sink_set_alignment_constants,
	.get_lft = audio_buffer_sink_get_lft,
};

static const struct audio_buffer_ops ring_buffer_ops = {
	.free = ring_buffer_free,
	.reset = ring_buffer_reset,
};

struct ring_buffer *ring_buffer_create(struct comp_dev *dev, size_t min_available,
				       size_t min_free_space, bool is_shared, uint32_t id)
{
	/* the ring buffer is freed with its buffer, which can outlive the module */
	struct mod_alloc_ctx *alloc = NULL;
	struct ring_buffer *rb;

	rb = sof_ctx_zalloc(alloc, is_shared ? SOF_MEM_FLAG_COHERENT : 0, sizeof(*rb), 0);
	if (!rb)
		return NULL;

	audio_buffer_init(&rb->audio_buffer, BUFFER_TYPE_RING_BUFFER, is_shared,
			  &ring_buffer_source_ops, &ring_buffer_sink_ops, &ring_buffer_ops, NULL);
	rb->audio_buffer.alloc = alloc;
	sink_set_min_free_space(audio_buffer_get_sink(&rb->audio_buffer), min_free_space);
	source_set_min_available(audio_buffer_get_source(&rb->audio_buffer), min_available);

	/*
	 * Three of the larger of the input and output block sizes: the LL and
	 * the DP side can each be one block ahead of the other, see SOF
	 * ring_buffer_create().
	 */
	rb->data_buffer_size = ROUND_UP(3 * MAX(min_available, min_free_space),
					PLATFORM_DCACHE_ALIGN);
	rb->_data_buffer = sof_ctx_alloc(alloc, 0, rb->data_buffer_size, PLATFORM_DCACHE_ALIGN);
	if (!rb->_data_buffer) {
		sof_ctx_free(alloc, rb);
		return NULL;
	}

	return rb;
}
