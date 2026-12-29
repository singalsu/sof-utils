// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/* Standalone unit tests for sof-tplg-parser and IPC4 topology parsing */

#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <ipc/topology.h>
#include <sof/ipc/topology.h>
#include <sof/lib/uuid.h>
#include <zephyr/sys/dlist.h>
#include <tplg_parser/tokens.h>
#include <tplg_parser/topology.h>

static void test_find_format(void)
{
	assert(tplg_find_format("s16le") == SOF_IPC_FRAME_S16_LE);
	assert(tplg_find_format("s24le") == SOF_IPC_FRAME_S24_4LE);
	assert(tplg_find_format("s32le") == SOF_IPC_FRAME_S32_LE);
	assert(tplg_find_format("float") == SOF_IPC_FRAME_FLOAT);
	assert(tplg_find_format("S16_LE") == SOF_IPC_FRAME_S16_LE);
	assert(tplg_find_format("S24_LE") == SOF_IPC_FRAME_S24_4LE);
	assert(tplg_find_format("S32_LE") == SOF_IPC_FRAME_S32_LE);
	assert(tplg_find_format("FLOAT_LE") == SOF_IPC_FRAME_FLOAT);
	assert(tplg_find_format("unknown_fmt") == SOF_IPC_FRAME_S32_LE);
}

static void test_token_getters_and_parsers(void)
{
	struct sof_ipc4_pin_format pin_fmt;
	struct tplg_comp_info comp_info;
	uint8_t buf[256];
	struct snd_soc_tplg_vendor_array *arr = (struct snd_soc_tplg_vendor_array *)buf;
	struct snd_soc_tplg_vendor_value_elem velem = {
		.token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_RATE,
		.value = 48000,
	};
	struct snd_soc_tplg_vendor_string_elem selem;
	struct snd_soc_tplg_vendor_uuid_elem uelem;
	char *parsed_str = NULL;
	const struct sof_topology_token word_tokens[] = {
		{SOF_TKN_CAVS_AUDIO_FORMAT_IN_RATE, SND_SOC_TPLG_TUPLE_TYPE_WORD,
		 tplg_token_get_uint32_t,
		 offsetof(struct sof_ipc4_pin_format, audio_fmt.sampling_frequency)},
		{SOF_TKN_CAVS_AUDIO_FORMAT_IN_BIT_DEPTH, SND_SOC_TPLG_TUPLE_TYPE_WORD,
		 tplg_token_get_uint32_t,
		 offsetof(struct sof_ipc4_pin_format, audio_fmt.bit_depth)},
	};
	int ret;

	memset(&pin_fmt, 0, sizeof(pin_fmt));
	ret = tplg_token_get_uint32_t(&velem, &pin_fmt,
				      offsetof(struct sof_ipc4_pin_format,
					       audio_fmt.sampling_frequency),
				      sizeof(uint32_t));
	assert(ret == 0);
	assert(pin_fmt.audio_fmt.sampling_frequency == 48000);

	memset(&selem, 0, sizeof(selem));
	snprintf(selem.string, sizeof(selem.string), "s24le");
	ret = tplg_token_get_comp_format(&selem, &pin_fmt,
					 offsetof(struct sof_ipc4_pin_format,
						  audio_fmt.fmt_cfg),
					 sizeof(uint32_t));
	assert(ret == 0);
	assert(pin_fmt.audio_fmt.fmt_cfg == SOF_IPC_FRAME_S24_4LE);

	memset(&comp_info, 0, sizeof(comp_info));
	snprintf(selem.string, sizeof(selem.string), "dp");
	ret = tplg_token_get_comp_domain(&selem, &comp_info,
					 offsetof(struct tplg_comp_info, proc_domain),
					 sizeof(uint32_t));
	assert(ret == 0);
	assert(comp_info.proc_domain == COMP_PROCESSING_DOMAIN_DP);

	snprintf(selem.string, sizeof(selem.string), "ll");
	ret = tplg_token_get_comp_domain(&selem, &comp_info,
					 offsetof(struct tplg_comp_info, proc_domain),
					 sizeof(uint32_t));
	assert(ret == 0);
	assert(comp_info.proc_domain == COMP_PROCESSING_DOMAIN_LL);

	snprintf(selem.string, sizeof(selem.string), "invalid_domain");
	ret = tplg_token_get_comp_domain(&selem, &comp_info,
					 offsetof(struct tplg_comp_info, proc_domain),
					 sizeof(uint32_t));
	assert(ret == 0);
	assert(comp_info.proc_domain == COMP_PROCESSING_DOMAIN_LL);

	snprintf(selem.string, sizeof(selem.string), "copier.host.1.playback");
	ret = tplg_token_get_string(&selem, &parsed_str, 0, sizeof(char *));
	assert(ret == 0 && parsed_str != NULL);
	assert(strcmp(parsed_str, "copier.host.1.playback") == 0);
	free(parsed_str);

	memset(&uelem, 0, sizeof(uelem));
	for (uint32_t i = 0; i < SOF_UUID_SIZE; i++)
		uelem.uuid[i] = (uint8_t)(0x10 + i);
	ret = tplg_token_get_uuid(&uelem, &comp_info,
				  offsetof(struct tplg_comp_info, uuid),
				  sizeof(comp_info.uuid));
	assert(ret == 0);
	assert(memcmp(&comp_info.uuid, uelem.uuid, SOF_UUID_SIZE) == 0);

	memset(buf, 0, sizeof(buf));
	arr->type = SND_SOC_TPLG_TUPLE_TYPE_WORD;
	arr->num_elems = 2;
	arr->size = sizeof(*arr) + 2 * sizeof(struct snd_soc_tplg_vendor_value_elem);
	arr->value[0].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_RATE;
	arr->value[0].value = 96000;
	arr->value[1].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_BIT_DEPTH;
	arr->value[1].value = 32;

	memset(&pin_fmt, 0, sizeof(pin_fmt));
	assert(tplg_is_valid_priv_size(0, arr->size, arr));
	assert(!tplg_is_valid_priv_size(arr->size, arr->size, arr));
	assert(sof_parse_tokens(&pin_fmt, word_tokens, ARRAY_SIZE(word_tokens),
				arr, arr->size) == 0);
	assert(pin_fmt.audio_fmt.sampling_frequency == 96000);
	assert(pin_fmt.audio_fmt.bit_depth == 32);

	/* Short priv_size must fail safely */
	assert(sof_parse_tokens(&pin_fmt, word_tokens, ARRAY_SIZE(word_tokens),
				arr, sizeof(*arr) - 1) < 0);
}

static void test_widget_audio_formats_and_graph(void)
{
	uint8_t widget_buf[1024];
	struct snd_soc_tplg_dapm_widget *w = (struct snd_soc_tplg_dapm_widget *)widget_buf;
	struct snd_soc_tplg_vendor_array *a1, *a2, *a3;
	struct tplg_comp_info comp_info;
	struct tplg_context ctx;
	sys_dlist_t widget_list, route_list, pcm_list;
	struct tplg_comp_info c_src, c_snk;
	struct {
		struct snd_soc_tplg_dapm_graph_elem route;
	} graph_blob;
	struct {
		struct snd_soc_tplg_pcm pcm;
	} pcm_blob;

	memset(widget_buf, 0, sizeof(widget_buf));
	w->size = sizeof(*w);
	assert(tplg_valid_widget(w) == 1);
	w->size = 0;
	assert(tplg_valid_widget(w) == 0);
	w->size = sizeof(*w);

	/* Build vendor arrays: counts (1 in, 1 out), 1 input fmt, 1 output fmt */
	a1 = (struct snd_soc_tplg_vendor_array *)w->priv.data;
	a1->type = SND_SOC_TPLG_TUPLE_TYPE_WORD;
	a1->num_elems = 2;
	a1->size = sizeof(*a1) + 2 * sizeof(struct snd_soc_tplg_vendor_value_elem);
	a1->value[0].token = SOF_TKN_COMP_NUM_INPUT_AUDIO_FORMATS;
	a1->value[0].value = 1;
	a1->value[1].token = SOF_TKN_COMP_NUM_OUTPUT_AUDIO_FORMATS;
	a1->value[1].value = 1;

	a2 = (struct snd_soc_tplg_vendor_array *)((uint8_t *)a1 + a1->size);
	a2->type = SND_SOC_TPLG_TUPLE_TYPE_WORD;
	a2->num_elems = 8;
	a2->size = sizeof(*a2) + 8 * sizeof(struct snd_soc_tplg_vendor_value_elem);
	a2->value[0].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_RATE;
	a2->value[0].value = 48000;
	a2->value[1].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_BIT_DEPTH;
	a2->value[1].value = 32;
	a2->value[2].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_CH_MAP;
	a2->value[2].value = 0xFFFFFF10u;
	a2->value[3].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_CH_CFG;
	a2->value[3].value = 1;
	a2->value[4].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_INTERLEAVING_STYLE;
	a2->value[4].value = 0;
	a2->value[5].token = SOF_TKN_CAVS_AUDIO_FORMAT_IN_FMT_CFG;
	a2->value[5].value = 0x02002000u;
	a2->value[6].token = SOF_TKN_CAVS_AUDIO_FORMAT_INPUT_PIN_INDEX;
	a2->value[6].value = 0;
	a2->value[7].token = SOF_TKN_CAVS_AUDIO_FORMAT_IBS;
	a2->value[7].value = 384;

	a3 = (struct snd_soc_tplg_vendor_array *)((uint8_t *)a2 + a2->size);
	a3->type = SND_SOC_TPLG_TUPLE_TYPE_WORD;
	a3->num_elems = 8;
	a3->size = sizeof(*a3) + 8 * sizeof(struct snd_soc_tplg_vendor_value_elem);
	a3->value[0].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_RATE;
	a3->value[0].value = 48000;
	a3->value[1].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_BIT_DEPTH;
	a3->value[1].value = 32;
	a3->value[2].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_CH_MAP;
	a3->value[2].value = 0xFFFFFF10u;
	a3->value[3].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_CH_CFG;
	a3->value[3].value = 1;
	a3->value[4].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_INTERLEAVING_STYLE;
	a3->value[4].value = 0;
	a3->value[5].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUT_FMT_CFG;
	a3->value[5].value = 0x02002000u;
	a3->value[6].token = SOF_TKN_CAVS_AUDIO_FORMAT_OUTPUT_PIN_INDEX;
	a3->value[6].value = 0;
	a3->value[7].token = SOF_TKN_CAVS_AUDIO_FORMAT_OBS;
	a3->value[7].value = 384;

	w->priv.size = a1->size + a2->size + a3->size;

	memset(&comp_info, 0, sizeof(comp_info));
	memset(&ctx, 0, sizeof(ctx));
	ctx.widget = w;
	ctx.current_comp_info = &comp_info;

	assert(tplg_parse_widget_audio_formats(&ctx) == 0);
	assert(comp_info.available_fmt.num_input_formats == 1);
	assert(comp_info.available_fmt.num_output_formats == 1);
	assert(comp_info.available_fmt.input_pin_fmts[0].audio_fmt.sampling_frequency == 48000);
	assert(comp_info.available_fmt.input_pin_fmts[0].buffer_size == 384);
	assert(comp_info.available_fmt.output_pin_fmts[0].audio_fmt.sampling_frequency == 48000);
	assert(comp_info.available_fmt.output_pin_fmts[0].buffer_size == 384);
	free(comp_info.available_fmt.input_pin_fmts);
	free(comp_info.available_fmt.output_pin_fmts);

	/* Graph + PCM parsing */
	sys_dlist_init(&widget_list);
	sys_dlist_init(&route_list);
	sys_dlist_init(&pcm_list);

	memset(&c_src, 0, sizeof(c_src));
	memset(&c_snk, 0, sizeof(c_snk));
	c_src.id = 1;
	c_src.name = "host-copier.0.playback";
	c_src.stream_name = "Playback Stream";
	c_src.type = SND_SOC_TPLG_DAPM_AIF_IN;
	c_snk.id = 2;
	c_snk.name = "dai-copier.SSP.0.playback";
	c_snk.stream_name = "";
	c_snk.type = SND_SOC_TPLG_DAPM_DAI_IN;
	sys_dlist_append(&widget_list, &c_src.item);
	sys_dlist_append(&widget_list, &c_snk.item);

	memset(&graph_blob, 0, sizeof(graph_blob));
	snprintf(graph_blob.route.source, sizeof(graph_blob.route.source), "%s", c_src.name);
	snprintf(graph_blob.route.sink, sizeof(graph_blob.route.sink), "%s", c_snk.name);

	memset(&ctx, 0, sizeof(ctx));
	ctx.tplg_base = &graph_blob;
	ctx.tplg_size = sizeof(graph_blob);
	assert(tplg_parse_graph(&ctx, &widget_list, &route_list) == 0);
	assert(!sys_dlist_is_empty(&route_list));
	struct tplg_route_info *rinfo =
		CONTAINER_OF(sys_dlist_peek_head(&route_list), struct tplg_route_info, item);
	assert(rinfo->source == &c_src && rinfo->sink == &c_snk);
	free(rinfo);

	/* Unmatched route source returns -EINVAL */
	snprintf(graph_blob.route.source, sizeof(graph_blob.route.source), "nonexistent");
	ctx.tplg_offset = 0;
	sys_dlist_init(&route_list);
	assert(tplg_parse_graph(&ctx, &widget_list, &route_list) == -EINVAL);

	/* PCM parsing links playback_host via stream_name */
	memset(&pcm_blob, 0, sizeof(pcm_blob));
	pcm_blob.pcm.size = sizeof(pcm_blob.pcm);
	pcm_blob.pcm.pcm_id = 0;
	snprintf(pcm_blob.pcm.pcm_name, sizeof(pcm_blob.pcm.pcm_name), "Port0");
	snprintf(pcm_blob.pcm.caps[0].name, sizeof(pcm_blob.pcm.caps[0].name), "Playback Stream");
	ctx.tplg_base = &pcm_blob;
	ctx.tplg_size = sizeof(pcm_blob);
	ctx.tplg_offset = 0;
	assert(tplg_parse_pcm(&ctx, &widget_list, &pcm_list) == 0);
	assert(!sys_dlist_is_empty(&pcm_list));
	struct tplg_pcm_info *pinfo =
		CONTAINER_OF(sys_dlist_peek_head(&pcm_list), struct tplg_pcm_info, item);
	assert(pinfo->id == 0 && strcmp(pinfo->name, "Port0") == 0);
	assert(pinfo->playback_host == &c_src);
	assert(pinfo->capture_host == NULL);
	free(pinfo->name);
	free(pinfo);
}

int main(void)
{
	test_find_format();
	test_token_getters_and_parsers();
	test_widget_audio_formats_and_graph();
	printf("test_tplg_parser: all assertions passed.\n");
	return 0;
}
