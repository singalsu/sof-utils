/* SPDX-License-Identifier: BSD-3-Clause */
/*
 * Copyright(c) 2026 Intel Corporation. All rights reserved.
 *
 * Host shim for <zephyr/logging/log.h> used by testbench / posix builds.
 */

#ifndef __POSIX_ZEPHYR_LOGGING_LOG_H__
#define __POSIX_ZEPHYR_LOGGING_LOG_H__

#include <user/trace.h>
#include <stdio.h>
#include <string.h>
#include <sys/time.h>

/* the trace level of the testbench, set with its -d option */
extern int host_trace_level;

#define _sof_tb_log_message(level, format, ...)					\
do {										\
	if ((level) <= host_trace_level) {					\
		static const char slevel[5][4] = {"dis", "err", "wrn", "inf", "dbg"}; \
		/* not a literal: the messages are written for 32-bit DSPs */	\
		const char *msg = "(%s:%d) " format "\n";			\
		struct timeval tv;						\
										\
		gettimeofday(&tv, NULL);					\
		fprintf(stderr, "trace: [%ld.%6.6ld] <%s> ", tv.tv_sec,		\
			tv.tv_usec, slevel[level]);				\
		fprintf(stderr, msg, strrchr(__FILE__, '/') + 1, __LINE__,	\
			##__VA_ARGS__);						\
	}									\
} while (0)

#ifndef LOG_ERR
#define LOG_ERR(fmt, ...) _sof_tb_log_message(LOG_LEVEL_CRITICAL, fmt, ##__VA_ARGS__)
#endif
#ifndef LOG_WRN
#define LOG_WRN(fmt, ...) _sof_tb_log_message(LOG_LEVEL_WARNING, fmt, ##__VA_ARGS__)
#endif
#ifndef LOG_INF
#define LOG_INF(fmt, ...) _sof_tb_log_message(LOG_LEVEL_INFO, fmt, ##__VA_ARGS__)
#endif
#ifndef LOG_DBG
#define LOG_DBG(fmt, ...) _sof_tb_log_message(LOG_LEVEL_VERBOSE, fmt, ##__VA_ARGS__)
#endif

#ifndef LOG_MODULE_REGISTER
#define LOG_MODULE_REGISTER(ctx, level)
#endif
#ifndef LOG_MODULE_DECLARE
#define LOG_MODULE_DECLARE(ctx, level)
#endif

#endif /* __POSIX_ZEPHYR_LOGGING_LOG_H__ */
