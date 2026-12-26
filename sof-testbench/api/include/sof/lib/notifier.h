/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2016 Intel Corporation. All rights reserved.
 *
 * Author: Liam Girdwood <liam.r.girdwood@linux.intel.com>
 */

/*
 * Testbench copy of SOF src/include/sof/lib/notifier.h (SOF 6ae9675f8): the API the SOF
 * modules use, without the firmware internals. Keep it in step with SOF.
 */

#ifndef __SOF_LIB_NOTIFIER_H__
#define __SOF_LIB_NOTIFIER_H__

#include <stdint.h>

/* notifier target core masks */
#define NOTIFIER_TARGET_CORE_MASK(x)	(1 << (x))
#define NOTIFIER_TARGET_CORE_ALL_MASK	0xFFFFFFFF

enum notify_id {
	NOTIFIER_ID_DMA_DOMAIN_CHANGE,		/* struct dma_chan_data * */
	NOTIFIER_ID_DMA_COPY,			/* struct dma_cb_data* */
	NOTIFIER_ID_DMA_IRQ,			/* struct dma_chan_data * */
	NOTIFIER_ID_COUNT
};

typedef void (*notifier_callback_t)(void *receiver_data, enum notify_id event_type,
				    void *caller_data);

/** Register a callback to be run when event 'type' happens.
 *
 * The identifier for un-registration is the tuple (receiver_data,
 * caller_id_filter, event_type), the callback argument is not part of
 * it.
 *
 * caller_data argument from notifier_event()
 *
 * @param receiver_data private data passed to the callback.
 * @param caller_id_filter optional, can be used to be notified only by
 * some specific notifier_event() calls when not NULL.
 * @param event_type list of callbacks to be added to
 * @param callback callback function
 */
int notifier_register(void *receiver_data, void *caller_id_filter, enum notify_id event_type,
		      notifier_callback_t callback);

/** Unregister all callbacks matching that arguments tuple. NULL acts
 * as a wildcard.
 */
void notifier_unregister(void *receiver_data_filter, void *caller_id_filter, enum notify_id type);

/** Unregister callbacks matching the arguments for every notify_id.
 *  A NULL parameter acts as a wildcard.
 */
void notifier_unregister_all(void *receiver_data_filter, void *caller_id_filter);

/* data_size is required to manage cache coherency for notifications
 * across cores.
 */
void notifier_event(const void *caller_id, enum notify_id event_type, uint32_t core_mask,
		    void *caller_data, uint32_t data_size);

#endif /* __SOF_LIB_NOTIFIER_H__ */
