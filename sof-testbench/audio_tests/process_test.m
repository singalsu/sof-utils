% process_test - test objective audio quality parameters
% SPDX-License-Identifier: BSD-3-Clause
%
% process_test(comp, bits_in_list, bits_out_list, fs, fulltest, show_plots, xtrun)
%
% Inputs
%   comp - component to test
%   bits_in_list - input word lengths
%   bits_out_list - output word lengths
%   fs - sample rate
%   fulltest - 0 perform only chirp test, 1 perform all
%   show_plots - use 1 to show, defaults to hidden with 0
%                with value 2 also temporary sound files are preserved
%   xtrun - set to 'xt-run' or 'xt-run --turbo' to test with xt-testbench
%
% Copyright(c) 2017-2026 Intel Corporation. All rights reserved.
% Author: Seppo Ingalsuo <seppo.ingalsuo@linux.intel.com>

function  [n_fail, n_pass, n_na] = process_test(comp, bits_in_list, bits_out_list, fs, fulltest, show_plots, xtrun)
	%% Defaults for call parameters
	if nargin < 1
		comp = 'eqiir';
	end

	if nargin < 2
		bits_in_list = 32;
	end

	if nargin < 3
		bits_out_list = 32;
	end

	if nargin < 4
		fs = 48e3;
	end

	if nargin < 5
		fulltest = 1;
	end

	if nargin < 6
		show_plots = 0;
	end

	if nargin < 7
		xtrun = '';
	end

	%% Paths
	tplg_repo = getenv('SOF_TOPOLOGIES_DIR');
	if isempty(tplg_repo)
		script_dir = fileparts(mfilename('fullpath'));
		cand = fullfile(script_dir, '..', '..', '..', 'sof-topologies');
		if exist(cand, 'dir') == 7
			tplg_repo = cand;
		end
	end
	if ~isempty(tplg_repo) && exist(fullfile(tplg_repo, 'topology1', 'm4'), 'dir') == 7
		t.blobpath = fullfile(tplg_repo, 'topology1', 'm4');
	else
		t.blobpath = '../../topology1/m4';
	end
	plots = 'plots';
	reports = 'reports';

	%% Defaults for test
	t.comp = comp;                         % Pass component name from func arguments
	t.fmt = 'raw';                         % Can be 'raw' (fast binary) or 'txt' (debug)
	t.iirblob = 'eq_iir_coef_loudness.m4'; % Use loudness type response
	t.firblob = 'eq_fir_coef_loudness.m4'; % Use loudness type response
	t.fs = fs;                             % Sample rate from func arguments
	t.nch = 2;                             % Number of channels
	t.ch = [1 2];                          % Test channel 1 and 2
	t.bits_in = bits_in_list;              % Input word length from func arguments
	t.bits_out = bits_out_list;            % Output word length from func arguments
	t.full_test = fulltest;                % 0 is quick check only, 1 is full test
	t.xtrun = xtrun;

	if show_plots > 0
		t.plot_close_windows = 0;
		t.plot_visible = 'on';
	else
		t.plot_close_windows = 1;
		t.plot_visible = 'off';
	end

	if show_plots > 1
		t.files_delete = 0;
	else
		t.files_delete = 1;
	end

	%% Prepare
	process_test_paths(true);
	mkdir_check(plots);
	mkdir_check(reports);
	n_meas = 6;
	n_bits_in = length(bits_in_list);
	n_bits_out = length(bits_out_list);
	r.bits_in_list = bits_in_list;
	r.bits_out_list = bits_out_list;
	r.g = NaN(n_bits_in, n_bits_out);
	r.g_min = NaN(n_bits_in, n_bits_out);
	r.g_max = NaN(n_bits_in, n_bits_out);
	r.dr = NaN(n_bits_in, n_bits_out);
	r.thdnf = NaN(n_bits_in, n_bits_out);
	r.pf = -ones(n_bits_in, n_bits_out, n_meas);
	r.n_fail = 0;
	r.n_pass = 0;
	r.n_skipped = 0;
	r.n_na = 0;

	%% Loop all modes to test
	for b = 1:n_bits_out
		for a = 1:n_bits_in
			v = -ones(n_meas, 1); % Set pass/fail test verdict to not executed
			t.bits_in = bits_in_list(a);
			t.bits_out = bits_out_list(b);

			v(1) = chirp_test(t);
			if v(1) ~= -1 && t.full_test
				[v(2), g] = g_test(t);
				[v(3), dr] = dr_test(t);
				[v(4), thdnf] = thdnf_test(t);
				v(5) = fr_test(t);
				[v(6), g_min, g_max] = ldlg_test(t);

				r.g(a, b) = g(1);
				r.dr(a, b) = min(dr);
				r.thdnf(a, b) = max(thdnf);
				r.g_min(a, b) = g_min;
				r.g_max(a, b) = g_max;
				r.pf(a, b, :) = v;
			end

			%% Done, store pass/fail
			if v(1) ~= -1
				idx = find(v > 0);
				r.n_fail = r.n_fail + length(idx);
				idx = find(v == 0);
				r.n_pass = r.n_pass + length(idx);
				idx = find(v == -1);
				r.n_skipped = r.n_skipped + length(idx);
				idx = find(v == -2);
				r.n_na = r.n_na + length(idx);
			end
		end
	end

	fn = sprintf('%s/g_%s_%d.txt', reports, t.comp, t.bits_in);
	print_val(t.comp, 'Gain (dB)', fn, bits_in_list, bits_out_list, r.g, r.pf);

	fn = sprintf('%s/dr_%s_%d.txt', reports, t.comp, t.bits_in);
	print_val(t.comp, 'Dynamic range (dB CCIR-RMS)', fn, bits_in_list, bits_out_list, r.dr, r.pf);

	fn = sprintf('%s/thdnf_%s_%d.txt', reports, t.comp, t.bits_in);
	print_val(t.comp, 'Worst-case THD+N vs. frequency', fn, bits_in_list, bits_out_list, r.thdnf, r.pf);

	fn = sprintf('%s/ldlg_%s_%d.txt', reports, t.comp, t.bits_in);
	print_val(t.comp, 'Level-dependent logarithmic gain min (dB)', fn, bits_in_list, bits_out_list, r.g_min, r.pf);
	print_val(t.comp, 'Level-dependent logarithmic gain max (dB)', fn, bits_in_list, bits_out_list, r.g_max, r.pf);

	fn = sprintf('%s/pf_%s_%d.txt', reports, t.comp, t.bits_in);
	print_pf(t.comp', fn, bits_in_list, bits_out_list, r.pf, 'Fails chirp/gain/DR/THD+N/FR/LDLG');

	fprintf('\n');
	fprintf('============================================================\n');
	fprintf('Number of passed tests = %d\n', r.n_pass);
	fprintf('Number of failed tests = %d\n', r.n_fail);
	fprintf('Number of non-applicable tests = %d\n', r.n_na);
	fprintf('Number of skipped tests = %d\n', r.n_skipped);
	fprintf('============================================================\n');

	n_fail = r.n_fail;
	n_pass = r.n_pass;
	n_na = r.n_na;
	if r.n_fail < 1 && r.n_pass < 1
		fprintf('\nERROR: No test results.\n');
		n_fail = 1;
	elseif r.n_fail > 0
		fprintf('\nERROR: TEST FAILED!!!\n');
	else
		fprintf('\nTest passed.\n');
	end

	process_test_paths(false);
end

function fail = chirp_test(t)
	fprintf('Spectrogram test %d Hz ...\n', t.fs);

	test = test_defaults(t);
	test = chirp_test_input(test);
	test = test_run_process(test);
	test = chirp_test_analyze(test);
	test_result_print(t, 'Continuous frequency sweep', 'chirpf', test);

	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);

	fail = test.fail;
end

function [fail, g_db] = g_test(t)
	test = test_defaults(t);
	test = g_test_input(test);
	test = test_run_process(test);
	test = g_spec(test, t);
	test = g_test_measure(test);

	fail = test.fail;
	g_db = test.g_db;
	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);
end

function [fail, dr_db] = dr_test(t)
	test = test_defaults(t);
	test = dr_test_input(test);
	test = test_run_process(test);
	test = dr_test_measure(test);

	fail = test.fail;
	dr_db = test.dr_db;
	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);
end

function [fail, thdnf] = thdnf_test(t)
	test = test_defaults(t);
	test = thdnf_test_input(test);
	test = test_run_process(test);
	test = thdnf_mask(test);
	test = thdnf_test_measure(test);

	thdnf = max(test.thdnf_low);
	fail = test.fail;
	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);

	test_result_print(t, 'THD+N ratio vs. frequency', 'THDNF', test);
end

function fail = fr_test(t)
	test = test_defaults(t);
	test = fr_test_input(test);
	test = test_run_process(test);
	test = fr_mask(test, t);
	test = fr_test_measure(test);
	fail = test.fail;
	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);

	test_result_print(t, 'Frequency response', 'FR', test);
end

function [fail, g_min, g_max] = ldlg_test(t)
	test = test_defaults(t);
	test = ldlg_test_input(test);
	test = test_run_process(test);
	test = ldlg_test_measure(test);
	test_result_print(t, 'Level-dependent gain', 'ldlg', test);

	fail = test.fail;
	g_min = min(min(test.gain_db));
	g_max = max(max(test.gain_db));
	delete_check(t.files_delete, test.fn_in);
	delete_check(t.files_delete, test.fn_out);
end

function test = thdnf_mask(test)
	test.thdnf_mask_f = [50 400 test.f_max];
	test.thdnf_mask_hi = [-40 -50 -50];
end

function test = g_spec(test, prm)
	switch lower(test.comp)
		case {'eq-iir', 'eqiir'}
			blob = fullfile(prm.blobpath, prm.iirblob);
			h = sof_eq_blob_plot(blob, 'iir', test.fs, test.f, 0);
		case {'eq-fir', 'eqfir'}
			blob = fullfile(prm.blobpath, prm.firblob);
			h = sof_eq_blob_plot(blob, 'fir', test.fs, test.f, 0);
		otherwise
			test.g_db_expect = zeros(1, test.nch);
			return
	end

	test.g_db_expect = h.m(:, test.ch);
end

function test = fr_mask(test, prm)
	switch lower(test.comp)
		case {'eq-iir', 'eqiir'}
			blob = fullfile(prm.blobpath, prm.iirblob);
			h = sof_eq_blob_plot(blob, 'iir', test.fs, test.f, 0);
		case {'eq-fir', 'eqfir'}
			blob = fullfile(prm.blobpath, prm.firblob);
			h = sof_eq_blob_plot(blob, 'fir', test.fs, test.f, 0);
		otherwise
			test.fr_mask_fhi = [20 test.f_max];
			test.fr_mask_flo = [200 400 3500 3600];
			for i = 1:test.nch
				test.fr_mask_mhi(:, i) = [1 1];
				test.fr_mask_mlo(:, i) = [-10 -1 -1 -10];
			end
			return
	end

	i997 = find(test.f > 997, 1, 'first') - 1;
	j = 1;
	for channel = test.ch
		m = h.m(:, channel) - h.m(i997, channel);
		test.fr_mask_flo = test.f;
		test.fr_mask_fhi = test.f;
		test.fr_mask_mlo(:, j) = m - test.fr_rp_max_db;
		test.fr_mask_mhi(:, j) = m + test.fr_rp_max_db;
		j = j + 1;
	end
end

function test = test_defaults(t)
	test.comp = t.comp;
	test.fmt = t.fmt;
	test.bits_in = t.bits_in;
	test.bits_out = t.bits_out;
	test.nch = t.nch;
	test.ch = t.ch;
	test.fs = t.fs;
	test.plot_visible = t.plot_visible;
	test.xtrun = t.xtrun;
	test.fh = [];
	test.ph = [];

	test.quick = 0;
	test.att_rec_db = 0;

	test.plot_channels_combine = 1;
	test.plot_thdn_axis = [];
	test.plot_fr_axis = [];
	test.plot_passband_zoom = 0;

	test.f_start = 20;
	test.f_end = test.fs * 0.41667;
	test.fu = test.fs * 0.41667;
	test.f_max = 0.999 * t.fs / 2;
	test.fs1 = test.fs;
	test.fs2 = test.fs;

	test.g_db_tol = 0.1;
	test.thdnf_max = [];
	test.dr_db_min = 80;
	test.fr_rp_max_db = 0.5;

	test.trace = [tempname('/tmp') '.txt'];

	switch t.comp
		case 'phase_vocoder'
			[fh, name, msg] = mkstemp('/tmp/phase_vocoder_enable.sh.XXXXXX');
			if (fh < 0)
				error('mkstemp() failed: %s', msg);
			end
			test.extra_opts = sprintf('-s %s', name);
			test.extra_opts_file = name;
			fprintf(fh, "amixer -c0 cset name='Analog Playback Phase Vocoder speed' 1.0\n");
			fprintf(fh, "amixer -c0 cset name='Analog Playback Phase Vocoder enable' on\n");
			fclose(fh);
		case 'tdfb'
			[fh, name, msg] = mkstemp('/tmp/tdfb_enable.sh.XXXXXX');
			if (fh < 0)
				error('mkstemp() failed: %s', msg);
			end
			test.extra_opts = sprintf('-s %s', name);
			test.extra_opts_file = name;
			fprintf(fh, "amixer -c0 cset name='Analog Playback TDFB track' off\n");
			fprintf(fh, "amixer -c0 cset name='Analog Playback TDFB angle set' 90\n");
			fprintf(fh, "amixer -c0 cset name='Analog Playback TDFB beam' on\n");
			fclose(fh);
	end
end

function test = test_run_process(test)
	delete_check(1, test.fn_out);
	test = test_run(test);
	delete_check(1, test.trace);
	if isfield(test, 'extra_opts_file') && ~isempty(test.extra_opts_file)
		delete_check(1, test.extra_opts_file);
	end
end

function test_result_print(t, testverbose, testacronym, test)
	tstr = sprintf('%s %s %d-%d %d Hz', ...
			testverbose, t.comp, t.bits_in, t.bits_out, t.fs);

	for i = 1:length(test.ph)
		title(test.ph(i), tstr, 'Interpreter', 'none');
	end

	for i = 1:length(test.fh)
		figure(test.fh(i));
		set(test.fh(i), 'visible', test.plot_visible);
		pfn = sprintf('plots/%s_%s_%d_%d_%d_%d.png', ...
				testacronym, t.comp, ...
				t.bits_in, t.bits_out, t.fs, i);
		print(pfn, '-dpng');
	end
end

function process_test_paths(enable)
	script_dir = fileparts(mfilename('fullpath'));
	sof_dir = getenv('SOF_SRC_DIR');
	if isempty(sof_dir)
		cand = fullfile(script_dir, '..', '..', '..', 'sof');
		if exist(fullfile(cand, 'Kconfig'), 'file') == 2
			sof_dir = cand;
		end
	end
	tune_common = fullfile(sof_dir, 'tools', 'tune', 'common');
	tune_iir = fullfile(sof_dir, 'src', 'audio', 'eq_iir', 'tune');
	if enable
		addpath(fullfile(script_dir, 'std_utils'));
		addpath(fullfile(script_dir, 'test_utils'));
		if ~isempty(sof_dir) && exist(tune_common, 'dir') == 7
			addpath(tune_common);
		end
		if ~isempty(sof_dir) && exist(tune_iir, 'dir') == 7
			addpath(tune_iir);
		end
	else
		rmpath(fullfile(script_dir, 'std_utils'));
		rmpath(fullfile(script_dir, 'test_utils'));
		if ~isempty(sof_dir) && exist(tune_common, 'dir') == 7
			rmpath(tune_common);
		end
		if ~isempty(sof_dir) && exist(tune_iir, 'dir') == 7
			rmpath(tune_iir);
		end
	end
end
