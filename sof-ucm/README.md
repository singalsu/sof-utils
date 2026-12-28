# SOF UCM (`sof-ucm`)

**SOF UCM** is a GTK4 end-to-end audio pipeline visualizer and ALSA UCM2 profile editor/generator for Sound Open Firmware (SOF) systems — supporting both the **local machine** and **remote DUTs via SSH**.

---

## Features

- **Full Audio Stack Discovery (Local or Remote SSH)**:
  - Enumerates ALSA sound cards (`/proc/asound/cards`, `/sys/class/sound`, DMI) and PCM/Compress streams.
  - Auto-detects and parses the active binary topology (`.tplg`) including DSP pipelines, modules, pin formats, routes, and widget-owned kcontrols.
  - Reads all ALSA kcontrols (`amixer -c N contents`: volumes, switches, enums, bytes, TLV dB scales, jacks).
  - Reads live ASoC DAPM widgets, routes, bias levels, and DPCM FE→BE states from `/sys/kernel/debug/asoc` (with automatic synthesis fallback when debugfs is unprivileged).
- **GTK4 + `Gtk.Snapshot` + Cairo End-to-End Graph**:
  - Renders each pipeline from **ALSA PCM → Host Copier → DSP Modules/Mixers/Gains → DAI Copier → Codec DAPM → Hardware Endpoint** in the visual style of `sof-builder`.
  - Interactive vertical `VOL` faders, `SW` toggles, and `ENUM` popovers anchored beneath their owning DSP/Codec/Endpoint nodes.
- **ALSA UCM2 Visualization, Editing & Creation**:
  - Parses and evaluates UCM2 profiles (`Syntax 4..7`, `SectionUseCase`, `SectionVerb`, `SectionDevice`, `SectionModifier`, `BootSequence`, `If`/`Condition`, `Include`).
  - Highlights the exact PCM, DSP modules, kcontrols, and hardware endpoints claimed by checked UCM devices.
  - **New UCM Wizard**: Auto-generates a UCM2 profile by tracing PCM-to-endpoint paths in the live graph.
  - **Record → UCM**: Dragging sliders/toggles on the canvas records `cset` steps into the selected device's `EnableSequence`.
  - **Validate & Test (`alsaucm`)**: Stages edits in a temporary `ALSA_CONFIG_UCM2` directory and tests them live without overwriting system files.
- **SOF EQ IIR / EQ FIR / DRC / MBDRC / TDFB Blob Decoder & Plot**:
  - Decodes EQ IIR and EQ FIR configuration blobs like the SOF Octave tools `sof_eq_iir_blob_decode.m` and `sof_eq_fir_blob_decode.m`: header, per-channel `assign_response`, IIR biquads (Q2.30 coefficients, shift, Q2.14 gain, parallel branches as in the firmware) and FIR taps (Q1.15 with output shift).
  - Plots the magnitude response of each audio channel on a log frequency axis, with channels that share a response merged into one curve, bypassed channels shown at 0 dB, a selectable sample rate and a hover readout.
  - Decodes DRC blobs (`struct sof_drc_config`) and plots the static compression curve, output peak level versus input peak level in dBFS, with a 1:1 reference line and the threshold and knee end marked. The curve is computed from the pre-computed blob parameters like the firmware `volume_gain()`, so it includes the empirical makeup gain that `sof_drc_gen_coefs.m` folds into the master gain. The header text shows the tune parameters recovered from the blob (threshold, knee, ratio, post gain, makeup gain, attack, release zones, pre-delay); attack and release are shown at the selected sample rate because the blob stores them as frames for 48 kHz.
  - Decodes multiband DRC blobs (`struct sof_multiband_drc_config`: band count, emphasis and de-emphasis EQ, LR4 crossover filters and DRC parameters per band) and shows two plots. The first is the magnitude response of each crossover band, formed from the LR4 filters as in the firmware split functions, with the crossover frequencies marked, the emphasis and de-emphasis EQ responses when enabled and the sum of the bands. The second is the static compression curve of each band DRC with a 1:1 reference line; bands with the same DRC parameters are merged into one curve. The header text lists the crossover frequencies and the parameters of each band DRC. The crossover frequencies and the time constants are designed for one sample rate and follow the selected rate. A control or file name with `MBDRC` or `multiband_drc` selects the multiband DRC decoder, and an unnamed blob is recognized from its header.
  - Decodes TDFB beamformer blobs (`struct sof_tdfb_config`: FIR filters per steer angle, input channel / output channel / stream mix, steer angles, microphone locations) and plots polar beam patterns computed like `sof_bf_design.m` (point source at 5 m, 1, 2, 3 and 4 kHz). Output channels that use different filters get their own patterns: a **Show** selector offers all channels at one frequency or one channel at all frequencies, and the legend gives each curve's peak direction. A **Beam** selector picks the steer angle or beam off, which shows the firmware pass-through of one unfiltered microphone per channel (the firmware does not apply the beam-off filter set of the blob). With equal input and output channel counts the firmware copies input channel N to output channel N, otherwise it routes the microphones with the output channel mix; the blob does not store the stream input channel count, so the **Input channels** field takes it to be the microphones the filters use and lets you enter the real count. A plot of a live TDFB control follows its angle enum and beam switch controls; this needs the IPC4 (topology2) control names, no released firmware has TDFB with IPC3. The **Mic spacing (mm)** field shows the blob design spacing (the distance of the closest microphone pair); entering another value, e.g. the spacing of the device microphones, scales the microphone geometry to it to see the pattern of the blob on that device. Clearing the field returns to the blob value.
  - Sources: the **Decode & Plot Blob** button of a live EQ, DRC, MBDRC or TDFB bytes kcontrol (read with `sof-ctl`, which must be installed on the target), the **Plot** button of a UCM `cset-tlv` step with a literal blob path, and **Plot Blob…** for a local `.bin` or sof-ctl `.txt` file.
  - A plot of a live kcontrol follows the control: it is re-read every second (two seconds over SSH) and redrawn when a new blob is written, e.g. with `sof-ctl -s`. Polling is needed because bytes control writes do not raise ALSA control events. **Follow control** pauses it.

---

## Usage

```bash
# Inspect local machine:
./sof-ucm

# Inspect a specific local card or explicit .tplg:
./sof-ucm --card 2 --tplg /lib/firmware/intel/sof-ipc4-tplg/sof-hda-generic.tplg

# Inspect & configure a remote DUT via SSH:
./sof-ucm --ssh root@dut-host

# Headless offscreen PNG export:
./sof-ucm --card 2 --render-png pipeline.png
```

---

## License

SPDX-License-Identifier: `BSD-3-Clause`
