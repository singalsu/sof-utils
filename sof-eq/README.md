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
- **EQ design**: a fixed 2nd order high-pass at 80 Hz (`--highpass HZ`,
  GUI: High-pass) and three IIR biquads
  fitted with the Levy equation error method and Steiglitz-McBride
  iterations on a frequency warped axis, then a 63 tap minimum phase FIR
  for the 400 Hz - 7 kHz residual (linear phase if the minimum phase design
  deviates more from the target). The target is band limited with the
  same high-pass and a low-pass at 10 kHz. Boosts are limited to 12 dB
  over the mid band level and narrow boosts to 3 dB over the 1 octave
  smoothed response, so that position dependent notches are not filled.
  With `--correct-from HZ` and `--correct-up-to HZ` (GUI: Correct) the EQ
  does not correct below and above those frequencies, the target is held
  at its level there, e.g. to leave the bass alone or when the microphone
  response is not reliable at high frequencies. The FIR band is limited to
  the same range. The IIR fit band alone does not do that, the fit follows
  the target with a lower weight from 100 Hz up to 12 kHz.
- **Level setting**: the IIR and FIR levels and the biquad scaling use the
  IEC 60268-1 simulated programme signal at 0 dBFS peak, the EQ output
  stays 1 dB under full scale by default (`--headroom DB`; GUI: Headroom,
  where the default is 0 dB). The programme signal is limited to a crest factor of
  2, so filtering, even only the high-pass, raises its peaks and most of
  the level reduction comes from that: with an 80 Hz high-pass alone the
  output RMS is about 13 dBFS instead of 7 dBFS under full scale. Real
  content seldom has such a low crest factor. The EQ mostly attenuates; a DRC after it is
  expected to restore the level. The quantized blobs are checked with an
  independent programme signal.
- **Outputs**: UCM2 `cset-tlv` binary blobs, `sof-ctl` text blobs for
  manual testing, a UCM2 product configuration that defines the blobs for
  both the HDA analog (`PostMixerAnalogPlayback<Endpoint>...`) and the
  SoundWire (`PostMixer<Endpoint>Playback...`) endpoints, and PNG plots.
  The EQ of each endpoint has its own section in the product
  configuration, exporting e.g. a speaker EQ keeps a headphone EQ in it.

- **GTK4 user interface** (`sof-eq gui`) in the sof-ucm style: target
  selection (local or SSH), device detection, measurement, the
  measurements to average, design options, plots with a hover readout,
  the design summary and the export of a UCM2 tarball. The designed EQ can be written to the
  speaker card for listening and switched back to pass-through, and the
  playback DRC switched on and off.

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
  a smart amplifier, are reported. The result is the highest level of
  each frequency under the threshold, interpolated between the last
  passed and the first failed level, written to `thd-<id>.csv` (every
  frequency and level with the harmonics), `thd-<id>-limits.csv` and
  plots of the distortion of each level, the limit and a heat map
  (`thd-<id>-map.png`) of the distortion of every frequency and level with
  the stopped and noisy points and the limit line; empty cells were not
  played.

- **DRC proposal** (`sof-eq drc thd-<id>.csv`, also printed after `thd`):
  designs a single band SOF DRC and multiband DRCs with 2, 3 and 4 bands
  whose output for a full scale sine stays under the distortion limits less
  a margin (`--margin`, 1 dB). The static curve, the knee and the automatic
  make-up gain are computed as in the SOF Octave tool `sof_drc_gen_coefs.m`
  and the crossover bands are the LR4 filters of the firmware, the band
  outputs are summed in magnitude. The post gain of each band is set so
  that the signals under the thresholds get the same gain in every band, 10
  dB by default (`--boost`), so quiet content keeps its tonal balance and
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
  with `--eq-iir` and `--eq-fir` (`--no-eq` ignores them). The programme
  signal level loss of the EQ is added to the boost, so `--boost` is the
  gain of quiet content over its level without the EQ and the DRC, e.g.
  +10 dB with a 7 dB EQ loss is a DRC gain of 17 dB. The full scale check
  uses the highest DRC input of each frequency, a full scale sine through
  the EQ, so a band needs less compression where the EQ cuts. The output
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
./sof-eq design --vendor ACME --product LAPTOP-1 --plots data data/mls-*.txt

# Measure a device over SSH:
./sof-eq run --ssh root@dut --prep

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

# Listen to the proposal on the device, then install the blobs:
./sof-eq drc sof_eq_data/thd-<id>.csv --apply --ssh root@dut
```

The `drc` command writes:

```
ucm2_blobs_sof/ipc4/drc/<endpoint>_<vendor>_<product>_drc.bin
ucm2_blobs_sof/ipc4/multiband_drc/<endpoint>_<vendor>_<product>_mbdrc.bin
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf
ucm2_blobs_sof/sof-ctl/{drc,multiband_drc}/<endpoint>_<vendor>_<product>_{drc,mbdrc}.txt
```

The vendor and product names are the DMI `sys_vendor` and `product_name`
values of the device (`/sys/devices/virtual/dmi/id/`), `run` reads them
from the measured device. The design writes:

```
ucm2_blobs_sof/ipc4/eq_iir/<endpoint>_<vendor>_<product>_iir.bin
ucm2_blobs_sof/ipc4/eq_fir/<endpoint>_<vendor>_<product>_fir.bin
ucm2_blobs_sof/product_configs/<SYS_VENDOR>/<PRODUCT_NAME>.conf
ucm2_blobs_sof/sof-ctl/eq_{iir,fir}/<endpoint>_<vendor>_<product>_{iir,fir}.txt
```

Install by copying `ipc4/` and the product config into the UCM2
`blobs/sof/` directory, usually `/usr/share/alsa/ucm2/blobs/sof/`, and
restart the audio server, e.g. `systemctl --user restart wireplumber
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
```

**Export UCM** in the user interface writes into the chosen folder a
tarball `<endpoint>_<vendor>_<product>_ucm2.tar.gz` with the blobs and
the product config relative to the `blobs/sof/` directory, the sof-ctl
text blobs and the plots. The UCM2 tree is built in a temporary
directory, and the product config installed on the target, if any, is
merged into it, so extracting the tarball on that target keeps the EQs
of the other endpoints:

```
sudo mkdir -p /usr/share/alsa/ucm2/blobs/sof
sudo tar -xzf speaker_<vendor>_<product>_ucm2.tar.gz -C /usr/share/alsa/ucm2/blobs/sof
```

Notes for the measurement:

- The speaker must be audible from the PCM. If UCM has muted the codec
  speaker, e.g. because an HDMI display took the default output, enable it
  first, e.g. `amixer -c 0 sset Speaker on`.
- Aim for a capture peak level between -30 and -1 dBFS, the measurement
  prints a warning outside it. Adjust the speaker volume control.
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
  the speaker limits. The limits are then those of the amplifier.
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
