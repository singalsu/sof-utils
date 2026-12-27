/* SPDX-License-Identifier: BSD-3-Clause
 *
 * Copyright(c) 2026 Intel Corporation. All rights reserved.
 */

#ifndef __POSIX_ZEPHYR_TOOLCHAIN_H__
#define __POSIX_ZEPHYR_TOOLCHAIN_H__

#include <zephyr/toolchain/common.h>

#ifndef __packed
#define __packed __attribute__((packed))
#endif

#ifndef __unused
#define __unused __attribute__((unused))
#endif

#ifndef __maybe_unused
#define __maybe_unused __attribute__((unused))
#endif

#ifndef __aligned
#define __aligned(x) __attribute__((__aligned__(x)))
#endif

#ifndef __fallthrough
#if ((defined(__GNUC__) && (__GNUC__ >= 7)) || \
	(defined(__clang__) && (__clang_major__ >= 10))) && !defined(__CHECKER__)
#define __fallthrough __attribute__((fallthrough))
#else
#define __fallthrough /* fallthrough */
#endif
#endif

#endif /* __POSIX_ZEPHYR_TOOLCHAIN_H__ */
