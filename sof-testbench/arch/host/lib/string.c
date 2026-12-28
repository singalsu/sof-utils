// SPDX-License-Identifier: BSD-3-Clause
//
// Copyright(c) 2026 Intel Corporation. All rights reserved.

/* The bounded memory functions of the SOF library API */

#include <sof/lib/string.h>
#include <stddef.h>

int memcpy_s(void *dest, size_t dest_size, const void *src, size_t count)
{
	return arch_memcpy_s(dest, dest_size, src, count);
}

int memset_s(void *dest, size_t dest_size, int data, size_t count)
{
	return arch_memset_s(dest, dest_size, data, count);
}
