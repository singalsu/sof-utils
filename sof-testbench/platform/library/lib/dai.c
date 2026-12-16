// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2020 Google Inc. All rights reserved.
//
// Author: Curtis Malainey <cujomalainey@chromium.org>

#include <rtos/sof.h>
#include <sof/lib/dai.h>

const struct dai_type_info dti[] = {
};

const struct dai_info lib_dai = {
	.dai_type_array = dti,
	.num_dai_types = ARRAY_SIZE(dti)
};

int dai_init(struct sof *sof)
{
	sof->dai_info = &lib_dai;

	return 0;
}

/*
 * DAI helpers of the IPC4 DAI copier. SOF builds src/ipc/ipc4/dai.c only for
 * Zephyr, since it needs the Zephyr DAI drivers. The library has no DAI
 * types, so a DAI copier can't be created and these are never called. They
 * resolve the references from the copier and dai-legacy objects in libsof.
 */
#include <errno.h>
#include <sof/ipc/common.h>

struct sof_ipc_stream_posn;

/* Declared in src/audio/copier/dai_copier.h */
int dai_common_position(struct dai_data *dd, struct comp_dev *dev,
			struct sof_ipc_stream_posn *posn);

/** \brief Host stub, no DAI DMA channels. \return -ENODEV */
int dai_config_dma_channel(struct dai_data *dd, struct comp_dev *dev, const void *config)
{
	return -ENODEV;
}

/** \brief Host stub, no DAI configuration. \return -ENODEV */
int ipc_dai_data_config(struct dai_data *dd, struct comp_dev *dev)
{
	return -ENODEV;
}

/** \brief Host stub, no DAI configuration. \return -ENODEV */
int dai_config(struct dai_data *dd, struct comp_dev *dev,
	       struct ipc_config_dai *common_config, const void *spec_config)
{
	return -ENODEV;
}

/** \brief Host stub, no DAI DMA to release. */
void dai_dma_release(struct dai_data *dd, struct comp_dev *dev)
{
}

/** \brief Host stub, no LLP slots. */
void dai_release_llp_slot(struct dai_data *dd)
{
}

/** \brief Host stub, no DAI DMA position. */
void dai_dma_position_update(struct dai_data *dd, struct comp_dev *dev)
{
}

/** \brief Host stub, no DAI position. \return -ENODEV */
int dai_position(struct comp_dev *dev, struct sof_ipc_stream_posn *posn)
{
	return -ENODEV;
}

/** \brief Host stub, no DAI position. \return -ENODEV */
int dai_common_position(struct dai_data *dd, struct comp_dev *dev,
			struct sof_ipc_stream_posn *posn)
{
	return -ENODEV;
}
