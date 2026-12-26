/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 *         Xiuli Pan <xiuli.pan@linux.intel.com>
 */

/*
 * Testbench copy of SOF src/include/sof/lib/mailbox.h (SOF 6ae9675f8): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */

#ifndef __SOF_LIB_MAILBOX_H__
#define __SOF_LIB_MAILBOX_H__

#include <kernel/mailbox.h>
#include <platform/lib/mailbox.h>
#include <assert.h>
#include <string.h>
#include <stddef.h>
#include <stdint.h>

#define mailbox_get_exception_base() \
	MAILBOX_EXCEPTION_BASE

#define mailbox_get_exception_size() \
	MAILBOX_EXCEPTION_SIZE

#define mailbox_get_dspbox_base() \
	MAILBOX_DSPBOX_BASE

#define mailbox_get_dspbox_size() \
	MAILBOX_DSPBOX_SIZE

#define mailbox_get_hostbox_base() \
	MAILBOX_HOSTBOX_BASE

#define mailbox_get_hostbox_size() \
	MAILBOX_HOSTBOX_SIZE

#define mailbox_get_debug_base() \
	MAILBOX_DEBUG_BASE

#define mailbox_get_debug_size() \
	MAILBOX_DEBUG_SIZE

static inline
void mailbox_dspbox_write(size_t offset, const void *src, size_t bytes)
{
	assert(offset + bytes <= MAILBOX_DSPBOX_SIZE);
	memcpy(MAILBOX_DSPBOX_BASE + offset, src, bytes);
}

static inline
void mailbox_dspbox_read(void *dest, size_t dest_size,
			 size_t offset, size_t bytes)
{
	assert(bytes <= dest_size);
	memcpy(dest, MAILBOX_DSPBOX_BASE + offset, bytes);
}

#define mailbox_hostbox_write(_offset, _src, _bytes) \
	memcpy((char *)ipc->comp_data + _offset, _src, _bytes)

static inline
void mailbox_hostbox_read(void *dest, size_t dest_size,
			  size_t offset, size_t bytes)
{
	assert(bytes <= dest_size);
	memcpy(dest, MAILBOX_HOSTBOX_BASE + offset, bytes);
}

static inline
void mailbox_stream_write(size_t offset, const void *src, size_t bytes)
{
	/* in IPC4, the stream mailbox must not be used */
	assert(false);
}

#endif /* __SOF_LIB_MAILBOX_H__ */
