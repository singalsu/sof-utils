// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2019 Intel Corporation. All rights reserved.
//
// Author: Ranjani Sridharan <ranjani.sridharan@linux.intel.com>

/* Topology parser */

#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stddef.h>
#include <errno.h>
#include <string.h>
#include <ipc/topology.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <sof/ipc/topology.h>
#include <kernel/header.h>
#include <tplg_parser/topology.h>
#include <tplg_parser/tokens.h>

/* load pipeline graph DAPM widget*/
int tplg_create_graph(struct tplg_context *ctx, int count, int pipeline_id,
		      struct tplg_comp_info *temp_comp_list, char *pipeline_string,
		      size_t pipeline_string_size,
		      struct sof_ipc_pipe_comp_connect *connection,
		      int route_num)
{
	struct snd_soc_tplg_dapm_graph_elem *graph_elem;
	char *source = NULL, *sink = NULL;
	int j;

	/* configure route */
	connection->hdr.size = sizeof(*connection);
	connection->hdr.cmd = SOF_IPC_GLB_TPLG_MSG | SOF_IPC_TPLG_COMP_CONNECT;


	/* set up component connections */
	connection->source_id = -1;
	connection->sink_id = -1;

	graph_elem = tplg_get_graph(ctx);

	/* look up component id from the component list */
	for (j = 0; j < count; j++) {
		if (strcmp(temp_comp_list[j].name,
			   graph_elem->source) == 0) {
			connection->source_id = temp_comp_list[j].id;
			source = graph_elem->source;
		}

		if (strcmp(temp_comp_list[j].name,
			   graph_elem->sink) == 0) {
			connection->sink_id = temp_comp_list[j].id;
			sink = graph_elem->sink;
		}
	}

	if (!source || !sink) {
		fprintf(stderr, "%s() error: source=%p, sink=%p\n",
			__func__, source, sink);
		return -EINVAL;
	}

	printf("loading route %s -> %s\n", source, sink);

	size_t cur_len = strnlen(pipeline_string, pipeline_string_size);
	size_t remaining = pipeline_string_size > cur_len ?
		pipeline_string_size - cur_len : 0;
	int written;

	if (route_num == (count - 1))
		written = snprintf(pipeline_string + cur_len, remaining,
				   "%s->%s\n", graph_elem->source,
				   graph_elem->sink);
	else
		written = snprintf(pipeline_string + cur_len, remaining,
				   "%s->", graph_elem->source);

	if (written < 0 || (size_t)written >= remaining)
		fprintf(stderr, "warning: pipeline string truncated\n");

	return 0;
}

/* parse and save the route information for IPC4 */
int tplg_parse_graph(struct tplg_context *ctx, sys_dlist_t *widget_list,
		     sys_dlist_t *route_list)
{
	struct snd_soc_tplg_dapm_graph_elem *graph_elem;
	struct tplg_route_info *route;
	sys_dnode_t *item;

	route = calloc(sizeof(struct tplg_route_info), 1);
	if (!route)
		return -ENOMEM;

	graph_elem = tplg_get_graph(ctx);

	/* look up from the widget list and populate the route info */
	SYS_DLIST_FOR_EACH_NODE(widget_list, item) {
		struct tplg_comp_info *comp_info = container_of(item, struct tplg_comp_info, item);

		if (!strcmp(comp_info->name, graph_elem->source))
			route->source = comp_info;

		if (!strcmp(comp_info->name, graph_elem->sink))
			route->sink = comp_info;
	}

	if (!route->source || !route->sink) {
		fprintf(stderr, "%s() error loading route: source=%s, sink=%s\n",
			__func__, graph_elem->source, graph_elem->sink);
		free(route);
		return -EINVAL;
	}

	sys_dlist_append(route_list, &route->item);

	tplg_debug("loading route %s -> %s\n", route->source->name, route->sink->name);

	return 0;
}
