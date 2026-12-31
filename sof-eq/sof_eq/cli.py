# SPDX-License-Identifier: BSD-3-Clause
"""Command line interface of sof-eq."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional

from . import __version__
from .levy_sm import LevySmOptions


def _add_measure_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--ssh", metavar="USER@HOST", help="measure a device over SSH")
    p.add_argument("--speaker", metavar="hw:C,D", help="speaker PCM (default: detect)")
    p.add_argument("--mic", metavar="hw:C,D", help="microphone PCM (default: detect)")
    p.add_argument("--speaker-channels", type=int, default=2, metavar="N",
                   help="speaker channels, each is measured in turn (default: 2)")
    p.add_argument("--mic-channels", type=int, metavar="N",
                   help="microphone channels (default: probe)")
    p.add_argument("--rec-fmt", metavar="FMT", help="capture format (default: probe)")
    p.add_argument("--cal", metavar="FILE", help="microphone calibration file")
    p.add_argument("--prep", action="store_true",
                   help="set the SOF EQs of the speaker and microphone cards to pass-through and "
                        "the DRC, MBDRC and TDFB switches off before measuring (not restored)")
    p.add_argument("--dir", default="sof_eq_data", help="data directory (default: sof_eq_data)")
    p.add_argument("--id", dest="meas_id", help="measurement id (default: DMI vendor, product "
                   "and microphone)")
    p.add_argument("--no-plots", action="store_true", help="do not write PNG plots")


def _add_design_args(p: argparse.ArgumentParser) -> None:
    # The options without an argparse default get the settings of a
    # loaded design data file or the default in _resolve_design_args()
    p.add_argument("--endpoint",
                   help="endpoint, e.g. speaker or headphone (default: speaker)")
    p.add_argument("--out", default="ucm2_blobs_sof",
                   help="output directory for the UCM2 blobs tree (default: ucm2_blobs_sof)")
    p.add_argument("--n-bq", type=int,
                   help="number of fitted IIR biquads, plus the HP2, 0 for the HP2 only "
                        "(default: 3)")
    p.add_argument("--crest", type=float, metavar="X",
                   help="crest factor (peak / RMS) of the programme signal that sets the EQ "
                        "level, 2 as in the SOF Octave tool is a strict worst case "
                        "(default: 3)")
    p.add_argument("--fir-length", type=int, metavar="N",
                   help="FIR taps, odd and at least 15, 0 for a pass-through FIR "
                        "(default: 63)")
    p.add_argument("--highpass", type=float, metavar="HZ",
                   help="fixed IIR high-pass and target high-pass frequency (default: two "
                        "octaves under the bass -3 dB point of the smoothed measurement, "
                        "80 without it)")
    p.add_argument("--fit-from", type=float, metavar="HZ",
                   help="start of the IIR fit band (default: an octave under the bass -3 dB "
                        "point of the smoothed measurement)")
    p.add_argument("--max-boost", type=float, metavar="DB",
                   help="most EQ boost over the mid band level, a larger boost lowers the "
                        "EQ level and the loudness more (default: "
                        f"{LevySmOptions.max_boost:g})")
    p.add_argument("--lowpass", type=float, metavar="HZ",
                   help="target low-pass frequency, higher for a flat target up to higher "
                        "frequencies (default: 10000, lowered for a speaker that falls "
                        "fast in the treble so the target asks for at most the max boost)")
    p.add_argument("--headroom", type=float, metavar="DB",
                   help="EQ output peak of the IEC 60268-1 programme signal under full scale "
                        "(default: 1)")
    p.add_argument("--correct-from", type=float, metavar="HZ",
                   help="no EQ correction below HZ, the target is held at its level there")
    p.add_argument("--correct-up-to", type=float, metavar="HZ",
                   help="no EQ correction above HZ, the target is held at its level there "
                        "(default: no limit, 2000 for a measurement that rises in the "
                        "treble as with a microphone in the laptop lid)")
    p.add_argument("--tarball", action="store_true",
                   help="write into --out a tar.gz of the blobs and the product config to "
                        "extract into --blob-root, merged with the product config installed "
                        "on the device, instead of a UCM2 tree")
    p.add_argument("--blob-root", default="/usr/share/alsa/ucm2/blobs/sof",
                   help="blob directory used in the UCM product configuration")


def _add_thd_args(p: argparse.ArgumentParser) -> None:
    from . import thd
    p.add_argument("--ssh", metavar="USER@HOST", help="measure a device over SSH")
    p.add_argument("--speaker", metavar="hw:C,D", help="speaker PCM (default: detect)")
    p.add_argument("--mic", metavar="hw:C,D", help="microphone PCM (default: detect)")
    p.add_argument("--speaker-channels", type=int, default=2, metavar="N",
                   help="speaker PCM channels (default: 2)")
    p.add_argument("--play-channel", type=int, metavar="N",
                   help="play only on channel N (default: all channels)")
    p.add_argument("--mic-channels", type=int, metavar="N",
                   help="microphone channels (default: probe)")
    p.add_argument("--rec-fmt", metavar="FMT", help="capture format (default: probe)")
    p.add_argument("--endpoint", default="speaker",
                   help="endpoint of the SOF gain controls (default: speaker)")
    p.add_argument("--no-prep", action="store_true",
                   help="keep the SOF playback EQ and DRC processing, by default the EQs "
                        "of the speaker card are set to pass-through and the DRC switches "
                        "off (not restored)")
    p.add_argument("--no-volume", action="store_true",
                   help="keep the SOF gains, by default they are set to the maximum during "
                        "the measurement and restored after it")
    p.add_argument("--f-min", type=float, default=thd.DEFAULT_F_MIN, metavar="HZ",
                   help=f"lowest frequency (default: {thd.DEFAULT_F_MIN:g})")
    p.add_argument("--f-max", type=float, default=thd.DEFAULT_F_MAX, metavar="HZ",
                   help=f"highest frequency (default: {thd.DEFAULT_F_MAX:g})")
    p.add_argument("--octave", action="store_true",
                   help="octave band frequencies instead of 1/3 octave")
    p.add_argument("--freqs", metavar="HZ,HZ,...", help="comma separated frequencies, "
                   "overrides --f-min, --f-max and --octave")
    p.add_argument("--levels", default=thd.DEFAULT_LEVELS, metavar="START:STOP:STEP",
                   help=f"sine peak levels in dBFS, a range or a comma separated list "
                        f"(default: {thd.DEFAULT_LEVELS})")
    p.add_argument("--threshold", type=float, default=thd.DEFAULT_THRESHOLD_PCT, metavar="PCT",
                   help=f"distortion threshold in percent (default: "
                        f"{thd.DEFAULT_THRESHOLD_PCT:g})")
    p.add_argument("--metric", choices=("thdn", "thd"), default="thdn",
                   help="distortion measure compared to the threshold (default: thdn)")
    p.add_argument("--no-confirm", action="store_true",
                   help="stop a frequency at the first burst over the threshold, by default "
                        "it is played again at the same level to rule out a noise transient")
    p.add_argument("--dir", default="sof_eq_data", help="data directory (default: sof_eq_data)")
    p.add_argument("--id", dest="meas_id", help="measurement id (default: DMI vendor, product "
                   "and microphone)")
    p.add_argument("--no-plots", action="store_true", help="do not write PNG plots")
    p.add_argument("--dry-run", action="store_true", help="show the devices and the sweep "
                   "and exit")
    p.add_argument("--yes", action="store_true", help="start without asking")
    p.add_argument("--simulate", action="store_true",
                   help="measure a simulated speaker, no devices are used")


def _add_drc_args(p: argparse.ArgumentParser) -> None:
    from . import drc_design as dd
    p.add_argument("--bands", type=int, choices=range(1, dd.MAX_BANDS + 1), metavar="N",
                   help="number of bands, 1 is a single band DRC (default: recommend)")
    # The options without an argparse default get the settings of a loaded
    # DRC design data file or the default in cmd_drc()
    p.add_argument("--margin", type=float, metavar="DB",
                   help=f"output margin under the distortion limits (default: "
                        f"{dd.DEFAULT_MARGIN_DB:g})")
    p.add_argument("--volume", choices=("auto",) + dd.VOLUME_KINDS, default="auto",
                   help="speaker volume control, sets the boost and the max reduction "
                        "defaults: hw, a codec or amplifier gain after the DRC, light "
                        "compression; sw, the PipeWire software volume or a DSP gain before "
                        "the DRC, more boost and compression at full scale; auto, from the "
                        f"measurement, else {dd.DEFAULT_VOLUME} (default: auto)")
    p.add_argument("--boost", type=float, default=None, metavar="DB",
                   help="gain of the signals under the thresholds over their level without "
                        "the EQ, the same in all bands, the EQ level loss is added to it "
                        f"(default: hw {dd.VOLUME_PRESETS['hw'][0]:g}, "
                        f"sw {dd.VOLUME_PRESETS['sw'][0]:g})")
    p.add_argument("--knee", type=float, metavar="DB",
                   help=f"DRC knee width (default: {dd.DEFAULT_KNEE_DB:g})")
    p.add_argument("--ratio", type=float,
                   help=f"DRC compression ratio over the knee (default: {dd.DEFAULT_RATIO:g})")
    p.add_argument("--eq-iir", metavar="FILE", help="EQ IIR blob in front of the DRC (default: "
                   "the sof-eq design of the device in --out)")
    p.add_argument("--eq-fir", metavar="FILE", help="EQ FIR blob in front of the DRC (default: "
                   "the sof-eq design of the device in --out)")
    p.add_argument("--no-notch", action="store_true",
                   help="no notches for narrow dips of the limits, by default a dip "
                        f"{dd.NOTCH_MIN_DB:g} dB under both neighbors gets a notch after the "
                        "bands of a multiband DRC")
    p.add_argument("--ignore-db", type=float, metavar="DB",
                   help="ignore the lowest and highest frequencies whose response is DB or "
                        f"more under 1 kHz, 0 keeps all (default: {dd.DEFAULT_IGNORE_DB:g})")
    p.add_argument("--speaker-resp", nargs="+", metavar="FILE",
                   help="speaker response measurements of the EQ design, mls-<id>.txt: the "
                        "boost gets the EQ loudness loss heard through the speaker instead of "
                        "the programme level loss")
    p.add_argument("--no-eq", action="store_true",
                   help="design without the EQ, the boost is then over the DRC input level")
    p.add_argument("--input", choices=dd.INPUT_MODELS,
                   help="DRC input of the design: the programme signal through the EQ at "
                        "full scale, or a full scale sine at each frequency, the strict worst "
                        f"case (default: {dd.DEFAULT_INPUT})")
    p.add_argument("--max-reduction", type=float, default=None, metavar="DB",
                   help="the most gain reduction of a band at full scale, the boost is lowered "
                        "to keep it, heavy compression pumps audibly, 0 for no limit "
                        f"(default: hw {dd.VOLUME_PRESETS['hw'][1]:g}, "
                        f"sw {dd.VOLUME_PRESETS['sw'][1]:g})")
    p.add_argument("--band-tol", type=float, metavar="DB",
                   help="recommend the fewest bands whose mean unused output range is within "
                        f"DB of the best (default: {dd.DEFAULT_BAND_TOL_DB:g})")


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    ap = argparse.ArgumentParser(
        prog="sof-eq",
        description="SOF speaker EQ measurement and ALSA UCM2 EQ blob generator. Without a "
                    "command the GUI is started if a display is available.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    p = sub.add_parser("measure", help="measure the speaker response with an MLS signal")
    _add_measure_args(p)
    p.add_argument("--dry-run", action="store_true", help="show the devices and exit")

    p = sub.add_parser("design", help="design the EQ from measurement files")
    p.add_argument("--vendor", help="DMI sys_vendor, e.g. ACME (default: from the "
                   "measurement files)")
    p.add_argument("--product", help="DMI product_name, e.g. LAPTOP-1 (default: from the "
                   "measurement files)")
    p.add_argument("meas", nargs="+", help="[freq, resp...] measurement text files, or an "
                   "EQ design data file whose settings are used unless given as options")
    _add_design_args(p)
    p.add_argument("--ssh", metavar="USER@HOST", help="the device whose installed product "
                   "config is merged into the --tarball (default: this machine)")
    p.add_argument("--plots", metavar="DIR", help="write PNG plots of the design into DIR")

    p = sub.add_parser("run", help="measure and design the EQ for the device")
    _add_measure_args(p)
    _add_design_args(p)
    p.add_argument("--vendor", help="DMI sys_vendor (default: read from the device)")
    p.add_argument("--product", help="DMI product_name (default: read from the device)")

    p = sub.add_parser("thd", help="measure the speaker distortion limits with a stepped "
                       "sine level and frequency sweep",
                       description="Play sine bursts at 1/3 octave frequencies with rising "
                                   "levels and find the highest level of each frequency with "
                                   "the distortion under the threshold. A frequency is not "
                                   "played any more after it exceeds the threshold.")
    _add_thd_args(p)
    p = sub.add_parser("drc", help="propose DRC and multiband DRC settings from distortion "
                       "limits measured with thd",
                       description="Design a single band DRC and multiband DRCs with 2 - 4 "
                                   "bands whose output at full scale input stays under the "
                                   "measured distortion limits, and recommend the number of "
                                   "bands.")
    p.add_argument("meas", help="thd-<id>.csv file written by the thd command, or a DRC design "
                   "data file whose settings and EQ are used unless given as options")
    _add_drc_args(p)
    p.add_argument("--plots", metavar="DIR", help="write PNG plots of the designs into DIR")
    p.add_argument("--id", dest="meas_id", help="name in the plots and files (default: from "
                   "the measurement file name)")
    p.add_argument("--vendor", help="DMI sys_vendor (default: from the measurement file)")
    p.add_argument("--product", help="DMI product_name (default: from the measurement file)")
    p.add_argument("--endpoint", help="endpoint (default: speaker)")
    p.add_argument("--out", default="ucm2_blobs_sof",
                   help="output directory for the UCM2 blobs tree (default: ucm2_blobs_sof)")
    p.add_argument("--blob-root", default="/usr/share/alsa/ucm2/blobs/sof",
                   help="blob directory used in the UCM product configuration")
    p.add_argument("--no-blobs", action="store_true", help="do not write the blobs")
    p.add_argument("--tarball", action="store_true",
                   help="write into --out a tar.gz of the blobs and the product config to "
                        "extract into --blob-root, merged with the product config installed "
                        "on the device and with the EQ tarball in --out, instead of a UCM2 "
                        "tree")
    p.add_argument("--apply", action="store_true",
                   help="write the blob into the DRC or MBDRC control of the speaker card "
                        "and switch it on, e.g. to listen to it")
    p.add_argument("--ssh", metavar="USER@HOST", help="the device for --apply and whose "
                   "installed product config is merged into the --tarball (default: this "
                   "machine)")
    p.add_argument("--card", type=int, metavar="N",
                   help="the card for --apply (default: the card of the detected speaker)")

    p = sub.add_parser("selftest", help="check the MLS analysis with a simulated response")

    p = sub.add_parser("gui", help="start the GTK4 user interface")
    p.add_argument("--ssh", metavar="USER@HOST", help="measure a device over SSH")
    p.add_argument("--dir", default="sof_eq_data", help="data directory (default: sof_eq_data)")
    p.add_argument("--no-detect", action="store_true", help="do not detect the devices at start")
    p.add_argument("meas", nargs="*", help="measurement text files to load")
    return ap


def _plot(spec, path: str) -> None:
    from .plot import save_png
    save_png(spec, path)
    print(f"Wrote {path}")


@dataclass
class _Devices:
    target: object
    speaker: str
    mic: str
    rec_format: str
    mic_channels: int
    vendor: str
    product: str
    meas_id: str


def _detect_devices(args, unique_id: Callable[[str, str], str]) -> Optional[_Devices]:
    """Detect the speaker and microphone, print them and return them, None
    on failure. ``unique_id(dir, base)`` makes the default measurement id."""
    from . import devices
    from .target import Target

    target = Target(args.ssh)
    det = devices.detect(target, args.speaker, args.mic,
                         probe=args.rec_fmt is None or args.mic_channels is None)
    spk, mic, spk_hw, mic_hw = det.speaker, det.mic, det.speaker_hw, det.mic_hw
    if not spk_hw or not mic_hw:
        print("Could not identify the speaker and microphone PCMs, use --speaker and --mic",
              file=sys.stderr)
        return None
    vendor, product = det.vendor, det.product
    rec_fmt = args.rec_fmt or det.rec_format
    if not rec_fmt:
        print(f"The microphone {mic_hw} offers none of the capture formats "
              f"{', '.join(devices.CAPTURE_FORMATS)}, use --rec-fmt", file=sys.stderr)
        return None
    nch = args.mic_channels or det.mic_channels or 1
    meas_id = args.meas_id
    if not meas_id:
        parts = [devices.sanitize_id(s) for s in (vendor, product) if devices.sanitize_id(s)]
        meas_id = "_".join(parts + [devices.mic_tag(mic, mic_hw)]) or "unknown"
        meas_id = unique_id(args.dir, meas_id)
    print(f"Target       : {target.name}")
    print(f"DMI          : {vendor or '<unknown>'} / {product or '<unknown>'}")
    print(f"Speaker      : {spk_hw}  ({spk.card_name + ', ' + spk.reason if spk else 'override'})")
    print(f"Microphone   : {mic_hw}  ({mic.card_name + ', ' + mic.reason if mic else 'override'})")
    print(f"Rec format   : {rec_fmt}, {nch} channels")
    if hasattr(args, "cal"):
        print(f"Mic cal file : {args.cal or '<none>'}")
    print(f"Id           : {meas_id}")
    if mic is not None and devices.is_webcam(mic.card_name):
        print("Warning: the microphone looks like a webcam, consider --mic hw:C,D")
    if mic is None or not devices.is_measurement_mic(mic.card_name + " " + mic.card_id):
        print("Note: no calibrated measurement microphone (UMM-6/UMIK/MiniDSP) detected")
    return _Devices(target, spk_hw, mic_hw, rec_fmt, nch, vendor, product, meas_id)


def cmd_measure(args, design_after: bool = False) -> Optional[str]:
    """Run the measurement, return the response text file path, an empty
    string after a successful --dry-run and None on failure."""
    from . import measure, prep

    dev = _detect_devices(args, measure.unique_id)
    if dev is None:
        return None
    target, spk_hw, mic_hw = dev.target, dev.speaker, dev.mic
    rec_fmt, nch, meas_id = dev.rec_format, dev.mic_channels, dev.meas_id
    vendor, product = dev.vendor, dev.product
    if getattr(args, "dry_run", False):
        return ""
    if args.prep:
        try:
            if not prep.prep_devices(target, [spk_hw, mic_hw]):
                print(f"Cannot get the card numbers of {spk_hw} and {mic_hw}", file=sys.stderr)
                return None
        except prep.PrepError as e:
            print(f"{e}, the measurement would include the DSP processing", file=sys.stderr)
            return None
    cfg = measure.MeasureConfig(speaker=spk_hw, mic=mic_hw,
                                speaker_channels=args.speaker_channels, mic_channels=nch,
                                rec_format=rec_fmt, calibration=args.cal)
    result = measure.measure(target, cfg)
    dmi_vendor = getattr(args, "vendor", None) or vendor
    dmi_product = getattr(args, "product", None) or product
    for fn in measure.save_result(result, args.dir, meas_id, vendor=dmi_vendor or "",
                                  product=dmi_product or ""):
        print(f"Wrote {fn}")
    if not args.no_plots:
        from .plot import measurement_spec
        _plot(measurement_spec(result.response, f"Measured frequency response: {meas_id}"),
              os.path.join(args.dir, f"mls-{meas_id}.png"))
    from .generate import describe_built_in_mic, load_measurement
    warning = describe_built_in_mic(load_measurement(os.path.join(args.dir, f"mls-{meas_id}.txt"),
                                                     verbose=False))
    if warning:
        print(warning)
    if design_after:
        args.vendor = args.vendor or vendor
        args.product = args.product or product
    return os.path.join(args.dir, f"mls-{meas_id}.txt")


def _dmi_from_measurements(args, meas: List[str]) -> bool:
    """Fill the missing --vendor and --product from the DMI names of the
    measurement files, see measure.measurement_dmi(). The files must agree.
    False with an error message if the names are not known."""
    from .measure import DEFAULT_OUT_ROOT, measurement_dmi

    found = {}
    for fn in meas:
        vendor, product, src = measurement_dmi(fn, [(args.vendor or "", args.product or "")],
                                               dirs=(args.out, DEFAULT_OUT_ROOT))
        if vendor:
            found.setdefault((vendor, product), []).append((fn, src))
    if len(found) > 1:
        names = "; ".join(f"{v} / {p} ({os.path.basename(f[0][0])})"
                          for (v, p), f in found.items())
        print(f"The measurements are of different devices: {names}, use --vendor and "
              "--product", file=sys.stderr)
        return False
    if not found:
        print("DMI vendor and product are needed, the measurement files do not have them, "
              "use --vendor and --product", file=sys.stderr)
        return False
    (vendor, product), files = next(iter(found.items()))
    if (args.vendor and args.vendor != vendor) or (args.product and args.product != product):
        print(f"The measurements are of {vendor} / {product}, use both --vendor and "
              "--product to override", file=sys.stderr)
        return False
    args.vendor, args.product = vendor, product
    how = "file name" if all(src == "name" for _f, src in files) else "measurement file"
    print(f"DMI          : {vendor} / {product} (from the {how})")
    return True


# The design options with an argparse default of None: the args attribute,
# the setting name of the design data file and the default
DESIGN_DEFAULTS = [
    ("endpoint", "endpoint", "speaker"),
    ("n_bq", "fitted_biquads", LevySmOptions.n_bq),
    ("crest", "crest_factor", 3.0),
    ("fir_length", "fir_length", 63),
    ("max_boost", "max_boost_db", LevySmOptions.max_boost),
    ("headroom", "headroom_db", 1.0),
]
# The options that are automatic without a setting: the args attribute and
# the setting name
DESIGN_AUTO = [
    ("highpass", "highpass_hz"),
    ("fit_from", "fit_from_hz"),
    ("lowpass", "lowpass_hz"),
    ("correct_from", "correct_from_hz"),
    ("correct_up_to", "correct_up_to_hz"),
]


def _resolve_design_args(args, meas: List[str]) -> Optional[dict]:
    """Fill the design options not given with the settings of a single
    loaded EQ design data file, and the options with a default with it.
    Returns the settings used, or None with an error message if the files
    cannot be read."""
    from .design_data import measurement_settings

    try:
        stored, path = measurement_settings(meas)
    except (OSError, ValueError) as e:
        print(f"Cannot read the measurements: {e}", file=sys.stderr)
        return None
    if stored:
        print(f"Settings     : from {path}, options given replace them")
    elif path:
        print(f"Note: the design settings of {path} are not used with several "
              "measurements")
    for attr, name, default in DESIGN_DEFAULTS:
        if getattr(args, attr) is None:
            setattr(args, attr, stored.get(name, default))
    for attr, name in DESIGN_AUTO:
        if getattr(args, attr) is None and stored.get(name) is not None:
            setattr(args, attr, stored[name])
    return stored


def cmd_design(args, meas: List[str], plot_dir: Optional[str]) -> int:
    """Design the EQ and write the blobs."""
    from .generate import FirOptions, generate
    from .ucm_conf import install_hint

    stored = _resolve_design_args(args, meas)
    if stored is None:
        return 2
    if not args.vendor or not args.product:
        if not _dmi_from_measurements(args, meas):
            return 2
    fit_from, highpass = args.fit_from, args.highpass
    if fit_from is None or highpass is None:
        from .generate import auto_bass, load_measurement
        try:
            bass = auto_bass(load_measurement(meas, verbose=False))
        except (OSError, ValueError) as e:
            print(f"Cannot read the measurements: {e}", file=sys.stderr)
            return 2
        if bass.corner is None:
            print("Bass -3 dB   : not in the measured band")
        else:
            print(f"Bass -3 dB   : {bass.corner:.0f} Hz")
        if fit_from is None:
            fit_from = bass.fit_from
            print(f"IIR fit from : {fit_from:g} Hz")
        if highpass is None:
            highpass = bass.highpass
            print(f"High-pass    : {highpass:g} Hz")
    if not 0 < fit_from < 8000:
        print("The IIR fit start must be between 0 and 8000 Hz", file=sys.stderr)
        return 2
    if not 0 < highpass < 24000:
        print("The high-pass must be between 0 and 24000 Hz", file=sys.stderr)
        return 2
    if args.max_boost < 0:
        print("The maximum boost must not be negative", file=sys.stderr)
        return 2
    correct_up_to = args.correct_up_to
    # "none" in the design data file is no limit, not automatic
    if correct_up_to is None and "correct_up_to_hz" not in stored:
        from .generate import auto_correct_up_to, describe_built_in_mic, load_measurement
        try:
            m = load_measurement(meas, verbose=False)
        except (OSError, ValueError) as e:
            print(f"Cannot read the measurements: {e}", file=sys.stderr)
            return 2
        correct_up_to = auto_correct_up_to(m)
        if correct_up_to is not None:
            print(describe_built_in_mic(m))
            print(f"Correct up to: {correct_up_to:g} Hz")
    lowpass = args.lowpass
    if lowpass is None:
        from .generate import auto_lowpass, load_measurement
        try:
            lowpass = auto_lowpass(load_measurement(meas, verbose=False), highpass,
                                   args.max_boost)
        except (OSError, ValueError) as e:
            print(f"Cannot read the measurements: {e}", file=sys.stderr)
            return 2
        print(f"Target LP    : {lowpass:g} Hz")
    if not 0 < lowpass < 24000:
        print("The target low-pass must be between 0 and 24000 Hz", file=sys.stderr)
        return 2
    # No options for these, the settings of a design data file or the
    # defaults
    opt = LevySmOptions(n_bq=args.n_bq, highpass=highpass, lowpass=lowpass,
                        fmin=fit_from, fmax=stored.get("fit_to_hz", LevySmOptions.fmax),
                        max_boost=args.max_boost,
                        f_correct_lo=args.correct_from, f_correct_hi=correct_up_to)
    if args.fir_length != 0 and (args.fir_length < 15 or args.fir_length % 2 == 0):
        print("The FIR length must be odd and at least 15, or 0 for no FIR", file=sys.stderr)
        return 2
    if args.n_bq < 0:
        print("The number of fitted biquads must not be negative", file=sys.stderr)
        return 2
    fir = FirOptions(length=args.fir_length, fmin=stored.get("fir_from_hz", FirOptions.fmin),
                     fmax=stored.get("fir_to_hz", FirOptions.fmax),
                     beta=stored.get("fir_kaiser_beta", FirOptions.beta))
    if args.tarball:
        return _design_tarball(args, meas, plot_dir, opt, fir)
    res = generate(args.vendor, args.product, args.endpoint, meas, out_root=args.out, opt=opt,
                   blob_root=args.blob_root, headroom_db=args.headroom, fir_opt=fir,
                   crest=args.crest)
    if plot_dir:
        from .plot import design_specs
        os.makedirs(plot_dir, exist_ok=True)
        for stem, spec in design_specs(res.eq):
            _plot(spec, os.path.join(plot_dir, f"eq-{res.base}-{stem}.png"))
    print()
    for line in install_hint(args.out, args.blob_root, args.vendor, args.product, args.endpoint):
        print(line)
    return 0 if res.clip.margin_db >= 0 else 1


def _design_tarball(args, meas: List[str], plot_dir: Optional[str],
                    opt: LevySmOptions, fir) -> int:
    """Design the EQ and export it as a UCM2 tarball, as Export UCM of the
    user interface."""
    from .generate import (clip_summary, design_blobs, export_ucm_tarball, load_measurement,
                           loudness_summary)
    from .target import Target
    from .ucm_conf import tarball_install_hint, validate_dmi_field, validate_endpoint

    # Check the names before the design, they become paths of the tarball
    validate_dmi_field("sys_vendor", args.vendor)
    validate_dmi_field("product_name", args.product)
    validate_endpoint(args.endpoint)
    res = design_blobs(load_measurement(meas), opt, fir, headroom_db=args.headroom,
                       crest=args.crest)
    files = export_ucm_tarball(res, args.vendor, args.product, args.endpoint, args.out,
                               Target(args.ssh), blob_root=args.blob_root, plot_dir=plot_dir)
    for fn in files:
        print(f"Wrote {fn}")
    print(clip_summary(res.clip))
    for line in loudness_summary(res):
        print(line)
    print()
    for line in tarball_install_hint(files[0], args.blob_root):
        print(line)
    return 0 if res.clip.margin_db >= 0 else 1


def cmd_thd(args) -> int:
    """Run the distortion sweep."""
    from . import prep, thd

    if args.freqs:
        freqs = sorted(float(v) for v in args.freqs.split(",") if v.strip())
    else:
        freqs = thd.band_freqs(args.f_min, args.f_max, 1 if args.octave else 3)
    if not freqs or min(freqs) < thd.F_BAND[0] or max(freqs) > thd.F_BAND[1] / 2:
        print(f"Frequencies must be in {thd.F_BAND[0]:g} - {thd.F_BAND[1] / 2:g} Hz",
              file=sys.stderr)
        return 2
    levels = thd.parse_levels(args.levels)
    if args.threshold <= 0 or args.threshold >= 100:
        print("The threshold must be between 0 and 100 %", file=sys.stderr)
        return 2
    if args.play_channel is not None and not 1 <= args.play_channel <= args.speaker_channels:
        print(f"--play-channel must be 1 - {args.speaker_channels}", file=sys.stderr)
        return 2
    if args.simulate:
        from .target import Target
        dev = _Devices(Target(), "", "", "S16_LE", 1, "", "",
                       args.meas_id or thd.unique_id(args.dir, "simulated"))
        print("Target       : simulated speaker")
    else:
        dev = _detect_devices(args, thd.unique_id)
        if dev is None:
            return 1
    print(f"Frequencies  : {len(freqs)}, {freqs[0]:g} - {freqs[-1]:g} Hz")
    print(f"Levels       : {', '.join(f'{v:g}' for v in levels)} dBFS")
    print(f"Threshold    : {thd.metric_name(args.metric)} {args.threshold:g} % "
          f"({thd.pct_to_db(args.threshold):.1f} dB)")
    print(f"Duration     : at most {thd.sweep_time_s(len(freqs), len(levels)):.0f} s of "
          f"test signal")
    if args.dry_run:
        return 0
    if not args.simulate and not args.yes and sys.stdin.isatty():
        print(f"\nThe speaker plays sine bursts up to {levels[-1]:+g} dBFS"
              f"{'' if args.no_volume else ' at the maximum volume'}. Protect your hearing.")
        try:
            input("Press Enter to start, Ctrl-C to cancel: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
    cfg = thd.ThdConfig(speaker=dev.speaker, mic=dev.mic,
                        speaker_channels=args.speaker_channels, play_channel=args.play_channel,
                        mic_channels=dev.mic_channels, rec_format=dev.rec_format,
                        freqs=freqs, levels_db=levels, threshold_pct=args.threshold,
                        metric=args.metric, simulate=args.simulate,
                        confirm=not args.no_confirm)
    if args.simulate:
        res = thd.measure_thd(dev.target, cfg)
        res.vendor, res.product = "", ""
    else:
        try:
            res = thd.measure_device(dev.target, cfg, args.endpoint, not args.no_prep,
                                     not args.no_volume)
        except prep.PrepError as e:
            print(f"{e}, the measurement would include the DSP processing, use --no-prep "
                  "to measure anyway", file=sys.stderr)
            return 1
    if not args.simulate:
        res.vendor, res.product = dev.vendor or "", dev.product or ""
    print()
    for line in thd.report(res):
        print(line)
    for w in res.warnings:
        print(f"Warning: {w}")
    files = thd.save_result(res, args.dir, dev.meas_id)
    for fn in files:
        print(f"Wrote {fn}")
    if not args.no_plots:
        from .plot import thd_specs
        for stem, spec in thd_specs(res, dev.meas_id):
            _plot(spec, os.path.join(args.dir, f"thd-{dev.meas_id}-{stem}.png"))
    from . import drc_design as dd
    volume = res.volume if res.volume in dd.VOLUME_KINDS else dd.DEFAULT_VOLUME
    boost, max_red = dd.VOLUME_PRESETS[volume]
    opt = dd.DesignOptions(boost_db=boost, max_reduction_db=max_red)
    if res.vendor and res.product:
        from . import drc_eq
        from .ucm_conf import blob_base_name
        try:
            paths = drc_eq.eq_blob_paths("ucm2_blobs_sof",
                                         blob_base_name(res.vendor, res.product,
                                                        args.endpoint))
        except ValueError:
            paths = []
        if paths:
            eq = drc_eq.load_eq(paths)
            print(f"\nEQ: {', '.join(paths)}, programme level loss {eq.loss_db:.1f} dB")
            _use_eq(opt, eq)
    try:
        prop = dd.propose(res, opt)
    except ValueError as e:
        print(f"No DRC proposal: {e}")
        return 0
    print()
    for line in dd.report(prop):
        print(line)
    print(f"\nAdjust the proposal with: sof-eq drc {files[0]} --plots {args.dir}")
    return 0


def cmd_drc(args) -> int:
    """Propose the DRC settings from a distortion measurement."""
    from . import drc_design as dd
    from . import thd
    from .drc_data import read_drc_settings

    res = thd.read_csv(args.meas)
    stored, stored_eq = read_drc_settings(args.meas)
    if stored:
        print(f"Settings     : from {args.meas}, options given replace them")
    meas_id = args.meas_id or _thd_id(args.meas)
    if args.volume != "auto":
        volume, src = args.volume, "--volume"
    elif res.volume in dd.VOLUME_KINDS:
        volume, src = res.volume, "from the measurement"
    else:
        volume, src = dd.DEFAULT_VOLUME, "not in the measurement, the default"
    boost, max_red = dd.VOLUME_PRESETS[volume]
    if args.volume == "auto":
        # The volume control of the design data is in its measurement, an
        # other one given takes its defaults
        boost = stored.get("boost_db", boost)
        max_red = stored.get("max_reduction_db", max_red)
    boost = boost if args.boost is None else args.boost
    max_red = max_red if args.max_reduction is None else args.max_reduction

    def pick(value, name, default):
        return value if value is not None else stored.get(name, default)

    args.endpoint = pick(args.endpoint, "endpoint", "speaker")
    if args.bands is None:
        args.bands = stored.get("bands")
    opt = dd.DesignOptions(margin_db=pick(args.margin, "margin_db", dd.DEFAULT_MARGIN_DB),
                           knee=pick(args.knee, "knee_db", dd.DEFAULT_KNEE_DB),
                           ratio=pick(args.ratio, "ratio", dd.DEFAULT_RATIO),
                           boost_db=boost,
                           band_tol_db=pick(args.band_tol, "band_tol_db",
                                            dd.DEFAULT_BAND_TOL_DB),
                           notch=False if args.no_notch else stored.get("notch", True),
                           ignore_db=pick(args.ignore_db, "ignore_db", dd.DEFAULT_IGNORE_DB),
                           input_model=pick(args.input, "input", dd.DEFAULT_INPUT),
                           max_reduction_db=max_red, volume=volume)
    args.margin, args.knee, args.ratio = opt.margin_db, opt.knee, opt.ratio
    print(f"Volume control: {thd.VOLUME_NAMES[volume]} ({src}), boost {boost:+g} dB, "
          f"max reduction {max_red:g} dB")
    if args.ratio < 1 or args.knee < 0 or args.margin < 0 or boost < 0:
        print("The ratio must be at least 1 and the knee, margin and boost not negative",
              file=sys.stderr)
        return 2
    vendor = args.vendor or res.vendor
    product = args.product or res.product
    if not args.no_eq:
        if stored and not (args.eq_iir or args.eq_fir):
            # The EQ of the design data, its "none" is no EQ
            eq = _stored_eq(args, stored, stored_eq)
        else:
            eq = _find_eq(args, vendor, product)
        if eq is not None:
            _use_eq(opt, eq)
    prop = dd.propose(res, opt, args.bands)
    print(f"Distortion limits of {meas_id}, {thd.metric_name(res.metric)} "
          f"{res.threshold_pct:g} %, margin {args.margin:g} dB:")
    for line in dd.report(prop):
        print(line)
    if args.plots:
        from .plot import drc_specs
        os.makedirs(args.plots, exist_ok=True)
        for stem, spec in drc_specs(prop, meas_id):
            _plot(spec, os.path.join(args.plots, f"drc-{meas_id}-{stem}.png"))
    if prop.recommended is None:
        return 1
    from . import drc_blob
    if not args.no_blobs:
        if not vendor or not product:
            print("\nThe blobs are not written, the DMI vendor and product are not known, "
                  "use --vendor and --product")
        else:
            print()
            if args.tarball:
                from .target import Target
                from .ucm_conf import tarball_install_hint
                files = drc_blob.export_ucm_tarball(prop, vendor, product, args.endpoint,
                                                    args.out, Target(args.ssh), args.blob_root)
                hint = tarball_install_hint(files[0], args.blob_root)
            else:
                from .ucm_conf import install_hint
                files = drc_blob.write_outputs(prop, vendor, product, args.endpoint, args.out,
                                               args.blob_root)
                hint = install_hint(args.out, args.blob_root, vendor, product, args.endpoint,
                                    section="DRC")
            for fn in files:
                print(f"Wrote {fn}")
            print()
            for line in hint:
                print(line)
    if args.apply:
        from . import devices
        from .target import Target
        target = Target(args.ssh)
        card = args.card
        if card is None:
            spk = devices.pick_speaker(devices.list_pcms(target, "aplay"))
            if spk is None:
                print("Cannot detect the speaker card, use --card", file=sys.stderr)
                return 1
            card = spk.card
        print(f"\nApply to card {card} of {target.name}:")
        drc_blob.apply_blobs(target, card, prop, args.endpoint)
    return 0


def _find_eq(args, vendor: str, product: str):
    """Load the EQ in front of the DRC: --eq-iir and --eq-fir, or the sof-eq
    design of the device in the output tree. Prints what is used. Returns
    a drc_eq.EqInfo or None."""
    from . import drc_eq
    from .ucm_conf import blob_base_name

    paths = [p for p in (args.eq_iir, args.eq_fir) if p]
    if not paths and vendor and product:
        try:
            base = blob_base_name(vendor, product, args.endpoint)
        except ValueError:
            base = ""
        paths = list(drc_eq.eq_blob_paths(args.out, base)) if base else []
    if not paths:
        print("EQ: none found, the boost is over the DRC input level (use --eq-iir and "
              "--eq-fir to give the EQ)")
        return None
    if args.eq_iir or args.eq_fir:
        eq = drc_eq.load_eq_files(args.eq_iir, args.eq_fir)
    else:
        eq = drc_eq.load_eq(paths)
    print(f"EQ: {', '.join(paths)}")
    if args.speaker_resp:
        from .generate import load_measurement
        meas = load_measurement(args.speaker_resp, verbose=False)
        drc_eq.with_speaker(eq, meas.f, meas.m_db)
        print(f"    speaker response: {', '.join(args.speaker_resp)}")
    print(f"    {eq.loss_kind} loss {eq.loss_db:.1f} dB, added to the boost")
    return eq


def _stored_eq(args, stored: dict, stored_eq):
    """The EQ of a DRC design data file, its magnitude response and loss,
    with the loudness loss through --speaker-resp if given. Prints what is
    used. Returns a drc_eq.EqInfo or None."""
    from . import drc_eq

    if stored.get("eq_loss_db") is None or stored_eq is None:
        print("EQ: none in the design data, the boost is over the DRC input level")
        return None
    eq = drc_eq.eq_from_response(stored_eq[0], stored_eq[1], stored["eq_loss_db"],
                                 "the response in the design data")
    eq.loss_kind = "design data"
    print(f"EQ: {eq.paths[0]}")
    if args.speaker_resp:
        from .generate import load_measurement
        meas = load_measurement(args.speaker_resp, verbose=False)
        drc_eq.with_speaker(eq, meas.f, meas.m_db)
        print(f"    speaker response: {', '.join(args.speaker_resp)}")
    print(f"    {eq.loss_kind} loss {eq.loss_db:.1f} dB, added to the boost")
    return eq


def _use_eq(opt, eq) -> None:
    from .drc_eq import use_eq
    use_eq(opt, eq)


def _thd_id(path: str) -> str:
    """The measurement id of a thd-<id>.csv file name."""
    base = os.path.basename(path)
    base = base[:-4] if base.endswith(".csv") else base
    return base[4:] if base.startswith("thd-") else base


def cmd_selftest() -> int:
    """Run the MLS self test."""
    from . import measure, mls
    from .target import Target

    cfg = measure.MeasureConfig(speaker="", mic="", selftest=True)
    res = measure.measure(Target(), cfg)
    e_db = mls.selftest_error_db(res.response)
    ok = e_db < -30
    print(f"{'Passed' if ok else 'Failed'} self test. Response RMS error is {e_db:4.1f} dB.")
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point."""
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        if args.cmd == "measure":
            return 0 if cmd_measure(args) is not None else 1
        if args.cmd == "design":
            return cmd_design(args, args.meas, args.plots)
        if args.cmd == "run":
            txt = cmd_measure(args, design_after=True)
            if not txt:
                return 1
            return cmd_design(args, [txt], None if args.no_plots else args.dir)
        if args.cmd == "thd":
            return cmd_thd(args)
        if args.cmd == "drc":
            return cmd_drc(args)
        if args.cmd == "selftest":
            return cmd_selftest()
        if args.cmd == "gui":
            try:
                from .gui import run_gui
            except (ImportError, ValueError) as e:
                print(f"sof-eq: the GUI needs PyGObject and GTK 4: {e}", file=sys.stderr)
                return 1
            return run_gui(args.ssh, args.dir, args.meas, not args.no_detect)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"sof-eq: error: {e}", file=sys.stderr)
        return 1
    # Without a command start the GUI if there is a display, otherwise
    # show the help, e.g. in an SSH session or a console
    try:
        from . import gui
    except (ImportError, ValueError):
        gui = None
    if gui is not None and gui.display_available():
        return gui.run_gui()
    ap.print_help()
    return 0
