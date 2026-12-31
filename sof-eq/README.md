# SOF EQ (`sof-eq`)

**SOF EQ** measures the frequency response of a device speaker with a
maximum length sequence (MLS) and a measurement microphone, and designs a
speaker equalizer for the SOF EQ IIR and EQ FIR components. The result is
a set of IPC4 configuration blobs and an ALSA UCM2 product configuration
that applies them automatically on the device model.

It is a Python port of the SOF Octave tools in `src/audio/eq_iir/tune/`
of the SOF firmware repository (`sof_mls_freq_resp.m`,
`sof_mls_freq_resp_local.sh` and `sof_ucm2_eq_generate.m` with their
helpers). The quantized biquads, the fitted IIR and the FIR shapes are the
same as with the Octave tools.

The `thd` command measures the distortion limits of the speaker with a
stepped sine level and frequency sweep, and the `drc` command proposes
SOF DRC and multiband DRC settings that keep the speaker under them.

---

## Features

- **MLS measurement** of every speaker channel to every microphone channel
  with `aplay` and `arecord`, on the local machine or on a device over SSH.
  Chirp markers locate the test signal in the capture, the impulse response
  is computed by cross-correlation and the frequency response from a 10 ms
  Hann window around its peak.
- **Device detection**: the speaker PCM from `aplay -l` and the
  microphone from `arecord -l`, a calibrated USB measurement microphone
  (UMM-6, UMIK, miniDSP, EMM-6, ECM8000) preferred and webcams skipped. The
  capture format and channels are probed with `arecord --dump-hw-params`.
- **DSP prep** (`--prep`): the SOF IIR and FIR EQ bytes controls of the
  speaker and microphone cards get a pass-through blob with `sof-ctl` and
  the DRC, MBDRC and TDFB switches are turned off with `amixer`, so that the
  measurement is not affected by the active processing. With a laptop DMIC
  as the microphone this also bypasses the capture IIR, DRC and the TDFB
  beamformer (with the beam switch off the firmware passes the microphones
  through unfiltered). The previous settings are not
  restored, UCM sets them again when the device is enabled the next time.
- **Microphone calibration** files (`--cal`) with `<Hz> <dB>` lines, covering at least
  100 Hz - 12 kHz.
- **EQ design**: a fixed 2nd order high-pass two octaves under the bass
  -3 dB point of the measurement, see below, or at 80 Hz without it
  (`--highpass HZ`, GUI: High-pass) and three IIR biquads (`--n-bq N`, GUI: Fitted IIR
  biquads, 0 for the high-pass only)
  fitted with the Levy equation error method and Steiglitz-McBride
  iterations on a frequency warped axis, then a 63 tap minimum phase FIR
  (`--fir-length N`, GUI: FIR length, 0 for a pass-through FIR)
  for the 400 Hz - 12 kHz residual (linear phase if the minimum phase design
  deviates more from the target), windowed with a Kaiser window of beta 6.
  The high-pass only design without the FIR, e.g. to check the level
  setting, is a flat gain above the high-pass. The target is band limited with the
  same high-pass and a low-pass at 10 kHz, higher with `--lowpass HZ`
  (GUI: Target low-pass) for a flat target up to higher frequencies. Boosts are limited to 8 dB
  over the mid band level (`--max-boost DB`, GUI: Max boost; a larger boost
  costs loudness, the EQ level is lowered for it) and narrow boosts to 3 dB over the 1 octave
  smoothed response, so that position dependent notches are not filled.
  Without `--lowpass`, the target low-pass is set from the measurement:
  for a speaker that falls in the treble faster than the 10 kHz low-pass,
  it is lowered in 1/12 octave steps, not under 3 kHz, until the target
  asks for at most the max boost from 5 kHz to 12 kHz, the same limit as
  for the bass. The user interface sets the Target low-pass field so when
  the measurements are loaded, measured or checked, with the high-pass
  and the IIR fit start below, and the field can be changed before the
  design.
  The IIR is fitted to the 1/2 octave smoothed correction, so that it
  does not spend its biquads on narrow, high Q details of the response
  that change with the microphone position.
  With `--correct-from HZ` and `--correct-up-to HZ` (GUI: Correct) the EQ
  does not correct below and above those frequencies, the target is held
  at its level there, e.g. to leave the bass alone or when the microphone
  response is not reliable at high frequencies. The FIR band is limited to
  the same range and the full weight IIR fit band ends at its upper end,
  the user interface shows them in the IIR fit to and FIR band to fields.
  A measurement that is more than 4 dB higher at 10 - 16 kHz than at
  1 kHz, as measured with a microphone in the laptop lid, is corrected up
  to 2 kHz only without `--correct-up-to`, with a warning, and the user
  interface sets the Correct field so when the measurements are loaded,
  measured or checked. The IIR fit band alone does not limit the
  correction: the fit follows
  the target with a lower weight from 100 Hz up to 12 kHz, and holds the
  EQ gain at 12 kHz up to 24 kHz, without a treble shelf or a low-pass
  that the uncertain measurement there would suggest. The IIR fit band
  starts an octave under the bass -3 dB point of the smoothed measurement,
  the lowest frequency where it reaches 3 dB under its level at 1 kHz, but
  not under the lowest measured frequency (`--fit-from HZ` to set it; GUI:
  IIR fit from), and the high-pass is two octaves under it, e.g. 203 Hz and
  102 Hz for a speaker with the -3 dB point at 407 Hz. The fit then does
  not spend its biquads on the bass the speaker does not play, and the EQ
  does not pass the bass under the speaker's range. The user interface
  sets both fields when the measurements are loaded, measured or checked.
- **Level setting**: the IIR and FIR levels and the biquad scaling use the
  IEC 60268-1 simulated programme signal at 0 dBFS peak, the EQ output
  stays 1 dB under full scale by default (`--headroom DB`; GUI: Headroom,
  where the default is 0 dB). The programme signal is limited to a crest
  factor of 3, 9.5 dB, by default (`--crest X`; GUI: Programme crest).
  Filtering, already the fixed high-pass, raises the peaks of so limited a
  signal and the EQ level is lowered by that: an 80 Hz high-pass alone
  sets the EQ 2.9 dB down with the crest factor 3, 5.3 dB with the crest
  factor 2 of the SOF Octave tool, a strict worst case, and 0.9 dB with 4.
  Loud masters have a crest factor of about 2.5 - 3, films and speech a
  higher one. The EQ mostly attenuates; a DRC after it is
  expected to restore the level. The quantized blobs are checked with an
  independent programme signal. The programme signal RMS change of that
  check is the electrical level change and is nearly the same for every
  EQ, the filtered programme signal always gets a crest factor of about
  12 dB. The heard loudness change follows the EQ: the design also reports
  the loudness change of the programme signal through the measured
  speaker response, K-weighted as in ITU-R BS.1770, and the EQ gain at
  1 kHz. A small speaker does not play the bass an EQ boosts, so e.g. less
  bass boost (Max boost) and fewer biquads give a louder EQ although the
  RMS change stays the same.
- **Outputs**: UCM2 `cset-tlv` binary blobs, `sof-ctl` text blobs for
  manual testing, a UCM2 product configuration that defines the blobs for
  both the HDA analog (`PostMixerAnalogPlayback<Endpoint>...`) and the
  SoundWire (`PostMixer<Endpoint>Playback...`) endpoints, and PNG plots.
  The EQ of each endpoint has its own section in the product
  configuration, exporting e.g. a speaker EQ keeps a headphone EQ in it.
  The comments of the section list the design settings, the measurement
  files, the fitted biquads, the IIR fit band, the max boost, the target,
  the headroom and the crest factor, with the IIR and FIR parameters, so
  that an exported design can be repeated. The EQ design data file next
  to it has the averaged measurement and the design settings as text, to
  repeat or change the design later.

- **GTK4 user interface** (`sof-eq gui`) in the sof-ucm style: target
  selection (local or SSH), device detection, measurement, the
  measurements to average, design options, plots with a hover readout,
  the design summary and the export of a UCM2 tarball. The designed EQ can be written to the
  speaker card for listening and switched back to pass-through, and the
  playback DRC switched on and off. The Design input tab shows the average of
  the checked measurements, its 1 octave smoothed version and the target
  response as the design uses them, already before the design, and the
  target follows the High-pass and Target low-pass fields.
  The DRC page, selected in the header bar, runs the distortion sweep
  below after a confirmation, or loads a `thd-<id>.csv` measurement, and
  shows the heat map, distortion and limit plots. It proposes the DRC
  and multiband DRC with the volume control, band count, margin, boost,
  knee, ratio, ignore and notch options of the `drc` command, designed with the EQ of
  the EQ page or of given blob files. The proposal can be written to the
  speaker card for listening, and exported as the DRC UCM2 tarball,
  merged with an EQ tarball exported into the same folder.

- **Distortion limits** (`sof-eq thd`): sine bursts at the 1/3 octave
  frequencies of 100 Hz - 10 kHz (`--f-min`, `--f-max`, `--octave`,
  `--freqs`) are played with levels rising from -30 to 0 dBFS in 3 dB steps
  (`--levels`). All the frequencies of a level are played in one run, a
  300 ms burst each with 200 ms of silence after it. A frequency whose
  THD+N exceeds the threshold, 3 % by default (`--threshold`, `--metric
  thd` for THD), or where the microphone clips, is not played at the
  higher levels, so the speaker is not driven further into distortion at
  that frequency. The short bursts keep the thermal stress of the speaker
  and the noise exposure of the people near the device low. The noise of
  the room and the microphone is measured before the bursts and its share
  is removed from the THD+N; a burst whose noise alone is over the
  threshold does not stop the frequency. THD+N is computed as in AES17,
  relative to the total capture in 20 Hz - 20 kHz, and THD from the 2nd to
  10th harmonic, with a Blackman-Harris window that tolerates the clock
  drift of a USB microphone. By default the SOF EQs are set to
  pass-through and the DRC switches off as with `--prep` (`--no-prep`
  keeps them), and the SOF gains of the endpoint, e.g. `Pre Mixer Speaker
  Playback Volume`, are set to the maximum and restored afterwards
  (`--no-volume` keeps them), so the limits are in the dBFS scale of the
  DRC output. Other playback volumes that are not at the maximum, e.g. of
  a smart amplifier, are reported. The speaker volume control of the UCM2
  configuration (`alsaucm dump text`) is stored in the result for the DRC
  design, see below. The result is the highest level of
  each frequency under the threshold, interpolated between the last
  passed and the first failed level, written to `thd-<id>.csv` (every
  frequency and level with the harmonics), `thd-<id>-limits.csv` and
  plots of the distortion of each level, the limit and a heat map
  (`thd-<id>-map.png`) of the distortion of every frequency and level with
  the stopped, noisy and buzz points and the limit line; empty cells were
  not played. A frequency that fails within 6 dB of the lowest level,
  before it passed, is played at the next two levels: if its distortion
  grows less than half as much as the level it is a rattle or buzz of a
  loose part, not a speaker limit, and the frequency is measured further
  with a threshold 6 dB over the buzz.

- **DRC proposal** (`sof-eq drc thd-<id>.csv`, also printed after `thd`):
  designs a single band SOF DRC and multiband DRCs with 2, 3 and 4 bands
  whose output for full scale input stays under the distortion limits less
  a margin (`--margin`, 1 dB). The static curve, the knee and the automatic
  make-up gain are computed as in the SOF Octave tool `sof_drc_gen_coefs.m`
  and the crossover bands are the LR4 filters of the firmware, the band
  outputs are summed in magnitude. The post gain of each band is set so
  that the signals under the thresholds get the same gain in every band
  (`--boost`, the default is by the volume control below), so quiet content keeps its tonal balance and
  gets louder, e.g. the dialogue of a movie on small speakers, while the
  loud content is compressed under the limits. `--boost 0` only limits the
  loud content. The threshold of each band is solved for the full scale
  output of its frequencies and lowered where the neighbor bands add up
  near a crossover. The band limits start from a segmentation of the limit
  curve into groups of similar limits and the crossovers, at least an
  octave apart, are moved in 1/6 octave steps while the result improves.
  With `--boost 0` a band that needs no limiting is turned off. The designs
  are compared by the mean unused output range at full scale, the allowed
  level less the output, and the fewest bands within 1 dB of the best are
  recommended (`--band-tol`, `--bands N` to choose). More bands are not
  always better: two limiting bands next to each other both pass nearly
  their full output at their crossover, so their thresholds must be lower.
  The knee (`--knee`, 10 dB) and the ratio (`--ratio`, 10) are the same in
  all bands. `--plots DIR` writes plots of the full scale output of each
  design, the crossover bands and the static curves of the recommended
  design.

- **DRC input model**: by default (`--input programme`) the full scale
  input is the programme signal, the IEC programme noise of the EQ design
  (crest factor 3) through the EQ with its peak at 0 dBFS. The DRC
  detector level of each band is the 99.9 percentile peak of that signal
  through the crossover band, and the output at each frequency is the 1/3
  octave band peak of the signal through the band filter and the band
  gain. The thresholds are solved so that this output stays under the
  limits, and the band peaks together do not exceed full scale.
  `--input sine` is the strict model of a full scale sine at every
  frequency, the band detector at the full scale of each frequency, which
  needs much more compression: music never has full scale at every
  frequency at once, and a DRC designed for that is quiet and pumps
  audibly. The gain reduction at full scale input is limited
  (`--max-reduction`, 0 for no limit): where the limits and the boost
  need more, the boost is lowered by the excess and the summary tells how
  much, or that the limits need more even without a boost. The user
  interface has the same options as Design input and Max reduction.

- **Volume control**: the boost and the gain reduction limit defaults
  depend on where the speaker volume is (`--volume`, by default from the
  measurement). A UCM2 speaker device with a `PlaybackMixerElem`,
  `PlaybackMasterElem` or `PlaybackVolume` of the codec or amplifier, e.g.
  HDA laptops, is a hardware volume after the DRC (`hw`): the DRC input is
  the full scale programme at every volume and all compression is heard,
  so the DRC compresses lightly, boost 6 dB and at most 12 dB of gain
  reduction. Without such elements, e.g. SoundWire laptops with rt1316
  amplifiers, PipeWire scales the samples in software before SOF, or a
  SOF gain (`Pre Mixer`, `Post Mixer`) is the volume before the DRC
  (`sw`): at the usual volumes the DRC input is under the thresholds and
  the boost makes quiet content louder, the compression only works at a
  high volume, so boost 14 dB and at most 24 dB of gain reduction, as the
  default SOF UCM DRC. A measurement without the volume control is
  designed as `hw`. `--boost` and `--max-reduction` override the defaults,
  and on the DRC page the Volume control choice sets the Boost and Max
  reduction fields.

- **Frequency range and notches**: the response of the speaker and the
  microphone at each frequency comes from the `thd` measurement, the
  captured fundamental less the played level. The lowest and highest
  frequencies whose response is 40 dB or more under 1 kHz (`--ignore-db`,
  0 keeps all) are left out of the design, e.g. the bass a small speaker
  does not play. A narrow dip of the limits, a frequency 6 dB or more under
  both neighbors, e.g. a rattle, gets a peaking cut of that depth (at most
  12 dB, Q 4) in the de-emphasis filter of the multiband DRC, after the
  band sum (`--no-notch` turns this off, at most two notches). The output
  at the dip is then lower by the notch depth and the band around it does
  not have to compress down to the dip. The notch must be after the DRC: a
  cut before a compressor is undone by the compressor gain. The emphasis
  filter passes through. The single band SOF DRC has no such filter and
  is designed without notches.

- **EQ before the DRC**: the SOF EQ IIR and FIR run before the DRC and
  mostly attenuate, the EQ level is set so that the programme signal does
  not clip. If the EQ blobs of the device are known, `drc` uses them: the
  blobs that `sof-eq design` wrote for the same vendor, product and
  endpoint in the `--out` tree are found automatically, or they are given
  with `--eq-iir` and `--eq-fir` (`--no-eq` ignores them), the IIR
  and FIR blob whatever their file names. The programme
  signal level loss of the EQ is added to the boost, or with the speaker
  response measurements of the EQ design (`--speaker-resp mls-<id>.txt`,
  or on the DRC page of the user interface the EQ of the EQ page) the EQ
  loudness loss heard through the speaker, which is larger for an EQ
  that boosts bass the speaker does not play. `--boost` is then the
  gain of quiet content over its level without the EQ and the DRC, e.g.
  +10 dB with a 7 dB EQ loss is a DRC gain of 17 dB. The full scale check
  uses the DRC input through the EQ, the programme signal or a full scale
  sine, so a band needs less compression where the EQ cuts. The output
  plot shows that DRC input. The proposal after `thd` uses the EQ found in
  `ucm2_blobs_sof` of the current directory.

- **DRC blobs**: `drc` writes the IPC4 blob of the single band design for
  the SOF DRC and of the recommended design for the multiband DRC (the
  best one with 2 - 4 bands if a single band is recommended), the same
  blobs as the SOF Octave tools `sof_example_drc.m` and
  `sof_example_multiband_drc.m` make for the same parameters, with the
  multiband DRC emphasis filters off. The UCM2 product configuration gets
  a `# sof-eq <endpoint> DRC begin` ... `end` section next to the EQ
  section, with the DRC and multiband DRC blob variables of the HDA analog
  and SoundWire endpoints; the topology has one of the two components.
  The DMI vendor and product are stored in the `thd` measurement file,
  `--vendor` and `--product` override them. `--apply` (with `--ssh`) writes
  the blob into the DRC or MBDRC bytes control of the speaker and switches
  it on, to listen to the design. The SOF UCM2 `dsp.conf` sets DRC blobs
  (`PostMixerSpeakerPlaybackDrcBlob`) but has no multiband DRC variables
  yet, until it does the multiband DRC blob is set with `--apply` or
  `sof-ctl`.

---

## Usage

```bash
# Start the user interface, optionally for a device over SSH. Without a
# command the user interface is started if a display is available:
./sof-eq
./sof-eq gui --ssh root@dut

# Measure the local speaker and design the EQ in one go:
./sof-eq run --prep

# Measure only, then design from one or more measurements:
./sof-eq measure --prep --dir data
./sof-eq design --plots data data/mls-*.txt
./sof-eq design --vendor ACME --product LAPTOP-1 --plots data data/mls-*.txt

# Design again from the EQ design data of an earlier design, with its
# settings and two fitted biquads:
./sof-eq design --n-bq 2 ucm2_blobs_sof/product_configs/ACME/LAPTOP-1-speaker-eq.txt

# Measure a device over SSH:
./sof-eq run --ssh root@dut --prep

# Export the design as a UCM2 tarball, as Export UCM of the user
# interface, merged with the product config installed on the device:
./sof-eq run --ssh root@dut --prep --tarball --out export
./sof-eq design --vendor ACME --product LAPTOP-1 --ssh root@dut --tarball \
    --out export data/mls-*.txt

# Check the detected devices without playing anything:
./sof-eq measure --dry-run

# Check the MLS analysis with a simulated response:
./sof-eq selftest

# Measure the speaker distortion limits of a device, play only the left
# channel, or try the sweep with a simulated speaker:
./sof-eq thd --ssh root@dut
./sof-eq thd --ssh root@dut --play-channel 1 --threshold 1
./sof-eq thd --simulate

# Propose the DRC or multiband DRC settings from a distortion measurement:
./sof-eq drc sof_eq_data/thd-<id>.csv --plots sof_eq_data
./sof-eq drc sof_eq_data/thd-<id>.csv --bands 3 --boost 6
./sof-eq drc sof_eq_data/thd-<id>.csv --input sine --max-reduction 0
./sof-eq drc sof_eq_data/thd-<id>.csv --volume sw

# Design the DRC again from the DRC design data of an earlier design, with
# its settings and EQ and three bands:
./sof-eq drc ucm2_blobs_sof/product_configs/ACME/LAPTOP-1-speaker-drc.csv --bands 3

# Listen to the proposal on the device, then export the blobs as a
# tarball next to the EQ tarball of the same --out folder:
./sof-eq drc sof_eq_data/thd-<id>.csv --apply --ssh root@dut
./sof-eq drc sof_eq_data/thd-<id>.csv --ssh root@dut --tarball --out export
```

The `drc` command writes:

```
ucm2_blobs_sof/ipc4/drc/<endpoint>_<vendor>_<product>_drc.bin
ucm2_blobs_sof/ipc4/multiband_drc/<endpoint>_<vendor>_<product>_mbdrc.bin
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-drc.csv
ucm2_blobs_sof/sof-ctl/{drc,multiband_drc}/<endpoint>_<vendor>_<product>_{drc,mbdrc}.txt
```

The DRC design data `<PRODUCT_NAME>-<endpoint>-drc.csv` is the distortion
measurement that the DRC was designed from, as a `thd-<id>.csv` file with
the DMI names and the volume control of the design. Its `#` comment lines
before the measurement have the DRC settings, e.g.
`# sof-eq drc margin_db: 1`, `auto` bands for the recommended number, and
the EQ in front of the DRC: its loss added to the boost, `none` without
an EQ, and its magnitude response as `# sof-eq drc eq_response: <Hz> <dB>`
lines, so that the design does not need the EQ blobs. It is installed
next to the product config, as the EQ design data.

Load the file as the measurement to repeat the design later, or to change
some of its settings. `sof-eq drc <file>` uses its settings and its EQ,
the options given replace them, e.g. `--margin 2`, and `--eq-iir` and
`--eq-fir` replace the EQ. A `--volume` given uses its boost and max
reduction defaults instead of the stored ones. The DRC page sets its
fields from the file and designs with its EQ until the EQ page has a new
design or EQ blob files are given. After a sweep the DRC page designs
from the measurement as saved, so the DRC design data repeats the
proposal exactly.

The vendor and product names are the DMI `sys_vendor` and `product_name`
values of the device (`/sys/devices/virtual/dmi/id/`), `run` reads them
from the measured device. `measure`, `run` and the user interface write
them as `# sys_vendor:` and `# product_name:` comment lines into
`mls-<id>.txt`, and `design` without `--vendor` and `--product`, and the
user interface when a measurement is loaded, take them from there, so a
design of an earlier measurement gets the names of the measured device.
The file name has only a sanitized form of the names, e.g.
`dell_inc_precision_5490` of `Dell Inc.` and `Precision 5490`, so an older
file without the comment lines is matched by its name against the exact
names known elsewhere: the other measurements and the `thd-<id>.csv` files
in its folder, the product configs of `ucm2_blobs_sof` and the `--out`
tree, and the `*_ucm2.tar.gz` exports in these folders. In the user
interface also the Vendor and Product fields, the detected device and the
last export folder. If the exact names are not found, the user interface
clears the Vendor and Product fields, shows the file name id in their
hints and asks for the names, instead of keeping the names of another
device. The names
of a loaded measurement are kept when the devices are detected, a new
measurement is named for the detected device.
The design writes:

```
ucm2_blobs_sof/ipc4/eq_iir/<endpoint>_<vendor>_<product>_iir.bin
ucm2_blobs_sof/ipc4/eq_fir/<endpoint>_<vendor>_<product>_fir.bin
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-eq.txt
ucm2_blobs_sof/sof-ctl/eq_{iir,fir}/<endpoint>_<vendor>_<product>_{iir,fir}.txt
```

The EQ design data `<PRODUCT_NAME>-<endpoint>-eq.txt` is the averaged
measurement that the EQ was designed from, as a measurement file of
[frequency in Hz, dB] rows, with the DMI names and the design settings in
its `#` comment lines, e.g. `# sof-eq lowpass_hz: 6675`, and the averaged
measurement files listed. The settings are the ones given to the design,
`none` for no correction range limit. It is installed next to the product
config, so the design of an installed EQ stays with it.

Load the file alone as a measurement to repeat the design later, or to
change some of its settings. `sof-eq design <file>` uses its settings,
also the IIR fit band end, the FIR band and the FIR Kaiser window beta
that have no options, and the options given replace them, e.g.
`--n-bq 2`. The user interface sets the design fields from it when it is
the only checked measurement, a field changed by hand stays until the
measurements change. With other measurements checked, the average is a
new design with the automatic settings.

Install by copying `ipc4/`, the product config and the EQ design data
into the UCM2 `blobs/sof/` directory, usually
`/usr/share/alsa/ucm2/blobs/sof/`, and restart the audio server, e.g. `systemctl --user restart wireplumber
pipewire`. A self-built alsa-lib may use `/usr/local/share/alsa/ucm2/`.
Do not overwrite an installed product config, it may have the EQ of
another endpoint or other settings. Each endpoint EQ is written between
`# sof-eq <endpoint> EQ begin` and `end` lines, copy that section into the
installed file, or export into the `blobs/sof/` directory directly, then
the export replaces only the section of the endpoint. The export prints
the commands, with `cp -n` for the product config:

```
sudo mkdir -p '/usr/share/alsa/ucm2/blobs/sof/product_configs/<SYS_VENDOR>'
sudo cp -r ucm2_blobs_sof/ipc4 /usr/share/alsa/ucm2/blobs/sof/
sudo cp -n 'ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf' \
    '/usr/share/alsa/ucm2/blobs/sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf'
sudo cp 'ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-eq.txt' \
    '/usr/share/alsa/ucm2/blobs/sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>-<endpoint>-eq.txt'
```

**Export UCM** in the user interface, and `--tarball` of `design` and
`run` into the `--out` folder, writes a tarball
`<endpoint>_<vendor>_<product>_ucm2.tar.gz` with the blobs, the
product config and the EQ design data relative to the `blobs/sof/`
directory, and the sof-ctl text blobs. The user interface adds the plots
into the folder, the commands write them as without `--tarball`.
`drc --tarball` and Export UCM of the DRC page write the DRC and
multiband DRC blobs and the DRC design data as
`<endpoint>_<vendor>_<product>_drc_ucm2.tar.gz`. The UCM2 tree is built in
a temporary directory, and the product config installed on the target,
if any, is merged into it, so extracting the tarball on that target
keeps the EQs of the other endpoints. The target of
`design --tarball` and `drc --tarball` is this machine unless `--ssh` is
given:

```
sudo mkdir -p /usr/share/alsa/ucm2/blobs/sof
sudo tar -xzf speaker_<vendor>_<product>_ucm2.tar.gz -C /usr/share/alsa/ucm2/blobs/sof
```

The other tarballs of the same product in the `--out` folder are merged
too: the product config sections and the blobs of e.g. the EQ tarball
are added to the DRC tarball exported after it, and the other way round.
The newest tarball has them all, extract only it, or the tarballs in the
order they were exported. The `drc` command finds the EQ of such an
export from the sof-ctl blobs in `--out`.

Notes for the measurement:

- The speaker must be audible from the PCM. If UCM has muted the codec
  speaker, e.g. because an HDMI display took the default output, enable it
  first, e.g. `amixer -c 0 sset Speaker on`.
- Aim for a capture peak level between -30 and -1 dBFS, the measurement
  prints a warning outside it. Adjust the speaker volume control.
- Measure with an external measurement microphone. A microphone in the
  laptop lid reads the treble 7 - 31 dB too high on the measured laptops,
  it matches a measurement microphone roughly only up to 1.5 - 4 kHz, and
  repeated captures do not average the positions since it moves with the
  lid. The measurement and the design warn about such a response.
- The programme signal phases are random, the EQ level can differ by a few
  tenths of a dB from the Octave tool design of the same measurement.

Notes for the distortion measurement:

- The sweep plays loud sine tones at the maximum volume, protect your
  hearing. It asks for a confirmation unless `--yes` is given, and
  Ctrl-C stops it, the SOF gains are then restored.
- Place the microphone close to the speaker, e.g. 10 cm, so that the
  bursts at -30 dBFS are well over the room noise, and keep the capture
  peak under -1 dBFS at full scale; a clipping microphone stops the
  frequency and is reported. The THD+N plot shows the noise floor as a
  level dependent flat line at the lowest levels.
- A smart amplifier with its own speaker protection or limiter can hide
  the speaker limits. The limits are then those of the amplifier. A
  limiter, an output that rises less than the level, is reported, and an
  output that drops, e.g. a protection that mutes after sustained full
  scale, stops the sweep and keeps the levels measured so far.
- The short bursts find the excursion and distortion limits, not the
  long term thermal limits, and sine tones are a starting point: verify
  the DRC setup with music.

---

## Requirements

Python 3.10 or newer with NumPy, SciPy and pycairo
(`python3-numpy python3-scipy python3-cairo` on Debian and Ubuntu), GTK 4.10
or later and PyGObject for the user interface (`python3-gi gir1.2-gtk-4.0`), and
`alsa-utils` and `sof-ctl` on the measured device.

---

## License

SPDX-License-Identifier: `BSD-3-Clause`
