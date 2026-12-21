function ok = can_plot()

% SPDX-License-Identifier: BSD-3-Clause
% Copyright(c) 2026 Intel Corporation. All rights reserved.

if exist('available_graphics_toolkits', 'builtin')
	ok = ~isempty(available_graphics_toolkits());
else
	ok = true;
end

end
