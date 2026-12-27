// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2023 Intel Corporation. All rights reserved.
//
// Author: Ranjani Sridharan <ranjani.sridharan@linux.intel.com>

/* FE DAI or PCM parser */

#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stddef.h>
#include <errno.h>
#include <string.h>
#include <ipc/topology.h>
#include <zephyr/sys/dlist.h>
#include <sof/ipc/topology.h>
#include <kernel/header.h>
#include <tplg_parser/topology.h>

/* parse and save the PCM information */
int tplg_parse_pcm(struct tplg_context *ctx, sys_dlist_t *widget_list,
		   sys_dlist_t *pcm_list)
{
	struct tplg_pcm_info *pcm_info;
	struct snd_soc_tplg_pcm *pcm;
	sys_dnode_t *item;

	pcm_info = calloc(sizeof(struct tplg_pcm_info), 1);
	if (!pcm_info)
		return -ENOMEM;

	pcm = tplg_get_pcm(ctx);

	pcm_info->name = strdup(pcm->pcm_name);
	if (!pcm_info->name) {
		free(pcm_info);
		return -ENOMEM;
	}

	pcm_info->id = pcm->pcm_id;

	/* look up from the widget list and populate the PCM info */
	SYS_DLIST_FOR_EACH_NODE(widget_list, item) {
		struct tplg_comp_info *comp_info = container_of(item, struct tplg_comp_info, item);

		if (!strcmp(pcm->caps[0].name, comp_info->stream_name) &&
		    (comp_info->type == SND_SOC_TPLG_DAPM_AIF_IN ||
		     comp_info->type == SND_SOC_TPLG_DAPM_AIF_OUT)) {
			pcm_info->playback_host = comp_info;
			tplg_debug("PCM: '%s' ID: %d Host name: %s\n", pcm_info->name,
				   pcm_info->id, comp_info->name);
		}
		if (!strcmp(pcm->caps[1].name, comp_info->stream_name) &&
		    (comp_info->type == SND_SOC_TPLG_DAPM_AIF_IN ||
		     comp_info->type == SND_SOC_TPLG_DAPM_AIF_OUT)) {
			pcm_info->capture_host = comp_info;
			tplg_debug("PCM: '%s' ID: %d Host name: %s\n", pcm_info->name,
				   pcm_info->id, comp_info->name);
		}
	}

	sys_dlist_append(pcm_list, &pcm_info->item);

	return 0;
}
