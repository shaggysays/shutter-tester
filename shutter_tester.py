#!/usr/bin/env python3
"""
Acoustic shutter speed tester.

Listens on an audio input (ASIO supported on Windows), auto-triggers on the
shutter click, finds the individual mechanical clicks (first curtain / second
curtain / mirror), and reports the measured exposure vs. the nominal speed.

Install:
    pip install sounddevice soundfile numpy scipy

Usage:
    python shutter_tester.py --list                  # list audio devices
    python shutter_tester.py --device 12 --channel 0 # live testing
    python shutter_tester.py --file shot.wav --speed 1/60   # analyze a WAV

Every live shot is saved as a WAV (open it in Audacity to double-check) and
logged to shutter_log.csv.
"""
import os
os.environ.setdefault("SD_ENABLE_ASIO", "1")  # load sounddevice's ASIO-enabled PortAudio on Windows

import argparse
import csv
import datetime
import math
import queue
import sys
from pathlib import Path

import numpy as np
from scipy.ndimage import uniform_filter1d
from scipy.signal import butter, sosfiltfilt


# ---------------------------------------------------------------- helpers

def parse_speed(s):
    """'1/60' -> 0.01667, '2' or '2s' or '2"' -> 2.0"""
    s = s.strip().lower().rstrip('s"')
    if "/" in s:
        n, d = s.split("/")
        return float(n) / float(d)
    return float(s)


def fmt_speed(t):
    if t >= 0.5:
        return f'{t:.3g}s'
    return f"1/{1 / t:.0f}"


def fmt_ms(t):
    return f"{t * 1000:.2f} ms"


# ---------------------------------------------------------------- analysis

def find_clicks(x, fs, args):
    """Return list of (time_s, level_dBFS) for each distinct click onset."""
    x = np.asarray(x, dtype=np.float64)
    if x.ndim > 1:
        x = x[:, 0]

    # Remove rumble / handling noise; clicks are broadband and sharp.
    sos = butter(4, args.highpass, "highpass", fs=fs, output="sos")
    y = sosfiltfilt(sos, x)

    # Short-term RMS envelope (~0.5 ms).
    w = max(1, int(fs * 0.0005))
    e = np.sqrt(uniform_filter1d(y * y, w))

    # A new click = sudden jump in level (dB) over ~0.5 ms. A ringing tail
    # only decays, so the next click still stands out even while it rings.
    d = max(1, int(fs * 0.0005))
    le = 20 * np.log10(e + 1e-12)
    jump = np.zeros_like(le)
    jump[d:] = le[d:] - le[:-d]

    noise = np.median(e) + 1e-12
    abs_thr = max(noise * args.floor, e.max() * args.rel)
    cand = (e > abs_thr) & (jump > args.jump)

    starts = np.flatnonzero(cand & ~np.concatenate([[False], cand[:-1]]))
    holdoff = int(fs * args.holdoff / 1000)
    peak_win = int(fs * 0.002)

    clicks = []
    last = -10 ** 12
    for s in starts:
        if s - last < holdoff:
            continue
        last = s
        pk = np.abs(y[s:s + peak_win]).max()
        clicks.append((s / fs, 20 * math.log10(pk + 1e-12)))
    return clicks


def pick_pair(clicks, nominal):
    """Pick the pair of *neighbouring* clicks whose gap best matches the nominal
    speed (on an SLR: mirror up, curtain 1, curtain 2, mirror down -> the
    exposure is the neighbouring curtain pair). Without a nominal, use the
    longest neighbouring gap."""
    if len(clicks) < 2:
        return None
    if len(clicks) == 2:
        return 0, 1
    if len(clicks) == 4:          # classic SLR pattern: use the middle pair
        return 1, 2
    gaps = [clicks[k + 1][0] - clicks[k][0] for k in range(len(clicks) - 1)]
    if nominal is None:
        k = int(np.argmax(gaps))
    else:
        k = min(range(len(gaps)), key=lambda k: abs(math.log2(gaps[k] / nominal)))
    return k, k + 1


# Full-stop speeds as marked on shutter dials.
MARKED = ["30", "15", "8", "4", "2", "1", "1/2", "1/4", "1/8", "1/15", "1/30", "1/60",
          "1/125", "1/250", "1/500", "1/1000", "1/2000", "1/4000", "1/8000"]


def nearest_marked(t):
    """Closest marked speed to a measured time: (label, seconds, error in stops)."""
    label = min(MARKED, key=lambda m: abs(math.log2(t / parse_speed(m))))
    return label, parse_speed(label), math.log2(t / parse_speed(label))


def evaluate(clicks, pair, nominal, span=None):
    """Measured time, error in stops and verdict for a chosen pair of clicks,
    or for two hand-placed times (span=(t1, t2), in seconds) if given.
    Always includes 'guess': the closest marked speed to what was measured."""
    res = dict(clicks=clicks, pair=None if span else pair, span=None, nominal=nominal,
               measured=None, guess=None, stops=None, verdict=None, direction=None, notes=[])
    if span is not None:
        res["span"] = (min(span), max(span))
        measured = abs(span[1] - span[0])
    elif pair is None:
        res["notes"].append("Need at least 2 clicks. Move the mic closer, or lower floor / jump.")
        return res
    else:
        measured = abs(clicks[pair[1]][0] - clicks[pair[0]][0])
    res["measured"] = measured
    if measured > 0:
        res["guess"] = nearest_marked(measured)
    if span is None and len(clicks) not in (2, 4):
        how = "the longest gap" if nominal is None else "the gap closest to the speed you set"
        res["notes"].append(f"{len(clicks)} clicks found, so the pair is a guess ({how}). "
                            "Check the gaps in the clicks list.")
    if nominal and measured > 0:
        stops = math.log2(measured / nominal)
        a = abs(stops)
        res["stops"] = stops
        res["verdict"] = "OK" if a <= 1 / 3 else "MARGINAL" if a <= 2 / 3 else "OFF"
        res["direction"] = "slow (overexposes)" if stops > 0 else "fast (underexposes)"
        if a > 1:
            res["notes"].append("Big error - the right click may be missing. Check the WAV.")
        if nominal < 1 / 250:
            res["notes"].append("Above ~1/250 the clicks overlap; treat acoustic results as rough.")
    return res


def analyze(x, fs, nominal, args):
    clicks = find_clicks(x, fs, args)
    return evaluate(clicks, pick_pair(clicks, nominal), nominal)


def report(x, fs, nominal, args):
    res = analyze(x, fs, nominal, args)
    clicks = res["clicks"]
    print(f"\n  Clicks found: {len(clicks)}")
    t0 = clicks[0][0] if clicks else 0
    for k, (t, db) in enumerate(clicks):
        gap = ""
        if k + 1 < len(clicks):
            g = clicks[k + 1][0] - t
            gap = f"   gap to next {fmt_ms(g):>11} (~{nearest_marked(g)[0]})"
        print(f"    #{k + 1}: +{fmt_ms(t - t0):>11}   peak {db:6.1f} dBFS{gap}")

    if res["pair"] is None:
        print("  ! " + res["notes"][0])
        return None

    i, j = res["pair"]
    measured = res["measured"]
    print(f"\n  Using clicks #{i + 1} -> #{j + 1}")
    print(f"  Measured: {fmt_ms(measured)}  ({fmt_speed(measured)})")
    if res["guess"]:
        g = res["guess"]
        print(f"  Closest marked speed: {g[0]}  ({g[2]:+.2f} stops from it)")
    if res["stops"] is not None:
        print(f"  Nominal:  {fmt_ms(nominal)}  ({fmt_speed(nominal)})")
        print(f"  Error:    {res['stops']:+.2f} stops, {res['direction']}  ->  {res['verdict']}")
    for n in res["notes"]:
        print(f"  ! {n}")
    return measured, res["stops"]


# ---------------------------------------------------------------- audio I/O

def open_stream(sd, args, fs, callback):
    info = sd.query_devices(args.device, "input")
    api = sd.query_hostapis(info["hostapi"])["name"]
    kw = dict(device=args.device, samplerate=fs, dtype="float32", callback=callback)
    if "ASIO" in api:
        kw.update(channels=1, extra_settings=sd.AsioSettings(channel_selectors=[args.channel]))
        pick = lambda block: block[:, 0]
    else:
        kw.update(channels=args.channel + 1)
        pick = lambda block: block[:, args.channel]
    return sd.InputStream(**kw), pick, info["name"], api


PRE_TRIGGER = 0.3    # seconds of audio kept before the trigger
SETTLE = 0.15        # seconds ignored after the input opens (start-up pops)
CALIBRATE = 0.5      # seconds of room noise measured to set the trigger
MAX_TRIGGER_DB = -6  # the trigger is never set above this, so it can always be reached
STALL = 2.0          # seconds without any audio before giving up


class Cancelled(Exception):
    pass


def trigger_level(quiet, min_db):
    """Trigger threshold from room noise: (level, dBFS, warning or None).

    Uses the 99th percentile of the noise rather than its loudest moment, so a
    knock, a pop or an early shutter click during calibration can't push the
    trigger out of reach. It is also capped at MAX_TRIGGER_DB."""
    a = np.abs(quiet)
    noise = float(np.percentile(a, 99)) if a.size else 0.0
    trig = min(max(10 ** (min_db / 20), noise * 6), 10 ** (MAX_TRIGGER_DB / 20))
    warn = None
    if a.size and a.max() >= 0.98:
        warn = "The input hit full scale while measuring the room. If it triggers on noise, turn the gain down."
    elif noise * 6 > 10 ** (MAX_TRIGGER_DB / 20):
        warn = "The room or the input is very noisy; it may trigger early. Try less gain or a quieter spot."
    return trig, 20 * math.log10(trig), warn


CLIP = 0.98  # sample magnitude treated as clipped (full scale)


def monitor(sd, args, fs, stop, on_level):
    """Report the input's peak level (dBFS) per block until stop is set, without recording."""
    q = queue.Queue()
    stream, pick, _, _ = open_stream(sd, args, fs, lambda d, f, t, s: q.put(d.copy()))
    with stream:
        waited = 0.0
        while not stop.is_set():
            try:
                b = pick(q.get(timeout=0.1))
            except queue.Empty:
                waited += 0.1
                if waited >= STALL:
                    raise RuntimeError(f"No audio from the input for {STALL:.0f} s. It may be in use "
                                       f"by another program, or not support {fs} Hz.")
                continue
            waited = 0.0
            on_level(20 * math.log10(float(np.abs(b).max()) + 1e-12))


MIN_AFTER = 0.2  # always record at least this long after the trigger
HISTORY = 10.0  # finishing before the trigger fires keeps this much recent audio


def capture_limits(nominal, args):
    """(quiet, longest): a capture ends after `quiet` seconds without sound, or at
    `longest` seconds after the trigger. The quiet time must be longer than the
    silence inside the exposure itself (between the two curtains)."""
    if nominal is None:
        quiet = args.quiet
        return quiet, max(30.0, quiet * 3)
    return nominal * 1.3 + 0.25, nominal * 3 + 3.0


def capture(sd, args, fs, nominal, stop=None, finish=None, on_armed=None, on_level=None,
            on_triggered=None):
    """Wait for a click above the trigger level, record until the shutter has gone
    quiet, return the audio (PRE_TRIGGER seconds before the trigger + the rest).

    stop:         optional threading.Event; setting it raises Cancelled (audio discarded).
    finish:       optional threading.Event; setting it ends the recording now, keeping it.
                  Set before the trigger fires, it returns the last HISTORY seconds.
    on_armed:     called with (trigger level dBFS, warning or None) once armed.
    on_level:     called with each block's peak level (dBFS).
    on_triggered: called with the quiet time (s) that will end the recording.
    Raises RuntimeError if the input stops delivering audio.
    """
    q = queue.Queue()
    stream, pick, _, _ = open_stream(sd, args, fs, lambda d, f, t, s: q.put(d.copy()))
    pre_n = int(fs * PRE_TRIGGER)
    quiet_s, longest_s = capture_limits(nominal, args)

    def get():
        waited = 0.0
        while True:
            if stop is not None and stop.is_set():
                raise Cancelled()
            try:
                b = pick(q.get(timeout=0.1))
            except queue.Empty:
                waited += 0.1
                if waited >= STALL:
                    raise RuntimeError(
                        f"No audio from the input for {STALL:.0f} s. It may be in use by another "
                        f"program, or not support {fs} Hz. Try another sample rate.")
                continue
            if on_level is not None:
                on_level(20 * math.log10(float(np.abs(b).max()) + 1e-12))
            return b

    with stream:
        # Let the input settle, then measure the quiet room to set the trigger.
        quiet, got = [], 0
        while got < fs * (SETTLE + CALIBRATE):
            b = get()
            quiet.append(b)
            got += len(b)
        quiet = np.concatenate(quiet)[int(fs * SETTLE):]
        trig, trig_db, warn = trigger_level(quiet, args.trigger)
        if on_armed is not None:
            on_armed(trig_db, warn)
        else:
            print(f"  Armed (trigger {trig_db:.1f} dBFS) - fire the shutter.")
            if warn:
                print(f"  ! {warn}")

        pre = np.zeros(pre_n, dtype=np.float32)  # zero-padded so the trigger is always at PRE_TRIGGER
        hist, hist_n, keep_n = [], 0, int(fs * HISTORY)  # rolling audio for a manual finish
        while True:
            if finish is not None and finish.is_set():
                # Finished before the trigger fired (shot too quiet to trigger):
                # keep the last HISTORY seconds so the shot isn't lost.
                return np.concatenate(hist)[-keep_n:] if hist else pre
            b = get()
            hit = np.flatnonzero(np.abs(b) > trig)
            if hit.size:
                buf = [np.concatenate([pre, b[:hit[0]]])[-pre_n:], b[hit[0]:]]
                break
            pre = np.concatenate([pre, b])[-pre_n:]
            hist.append(b)
            hist_n += len(b)
            while hist_n - len(hist[0]) >= keep_n:
                hist_n -= len(hist.pop(0))

        if on_triggered is not None:
            on_triggered(quiet_s)
        # Keep recording while there is sound. "Sound" = above half the trigger level,
        # so ringing tails count as activity; the clip ends after quiet_s of silence.
        active = trig / 2
        got = len(buf[1])
        loud = np.flatnonzero(np.abs(buf[1]) > active)
        last_loud = int(loud[-1]) if loud.size else 0
        quiet_n, min_n, max_n = int(fs * quiet_s), int(fs * MIN_AFTER), int(fs * longest_s)
        while got < max_n and not (got >= min_n and got - last_loud >= quiet_n):
            if finish is not None and finish.is_set():
                break
            b = get()
            loud = np.flatnonzero(np.abs(b) > active)
            if loud.size:
                last_loud = got + int(loud[-1])
            buf.append(b)
            got += len(b)

    return np.concatenate(buf)[: pre_n + max_n]


def default_args(**kw):
    """Detector / capture settings with the CLI defaults (for use as a library)."""
    import types
    d = dict(device=None, channel=0, rate=96000, trigger=-30.0, highpass=1000.0,
             jump=6.0, floor=8.0, rel=0.05, holdoff=1.0, quiet=1.5)
    d.update(kw)
    return types.SimpleNamespace(**d)


def live(args):
    import sounddevice as sd
    import soundfile as sf

    if args.device is None:
        sys.exit("Pick a device with --device (see --list).")
    fs = args.rate
    _, _, name, api = open_stream(sd, args, fs, None)
    print(f"Input: {name} [{api}], channel {args.channel}, {fs} Hz")

    outdir = Path(args.out)
    outdir.mkdir(exist_ok=True)
    log = Path("shutter_log.csv")
    new_log = not log.exists()

    last = None
    while True:
        s = input("\nSpeed (e.g. 1/60, 1, Enter = repeat last, ? = unknown, q = quit): ").strip()
        if s.lower() == "q":
            break
        if s == "":
            if last is None:
                continue
            s = last
        last = s
        try:
            nominal = None if s == "?" else parse_speed(s)
        except ValueError:
            print("  Couldn't read that speed.")
            continue

        x = capture(sd, args, fs, nominal,
                    on_triggered=lambda q: print(f"  Recording... stops after {q:.2f} s of quiet."))

        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        tag = "unknown" if nominal is None else s.replace("/", "-")
        wav = outdir / f"shot_{stamp}_{tag}.wav"
        sf.write(wav, x, fs)

        res = report(x, fs, nominal, args)
        print(f"  Saved {wav}")

        with log.open("a", newline="") as f:
            w = csv.writer(f)
            if new_log:
                w.writerow(["time", "nominal", "nominal_ms", "measured_ms", "error_stops", "wav"])
                new_log = False
            w.writerow([
                stamp, s,
                f"{nominal * 1000:.3f}" if nominal else "",
                f"{res[0] * 1000:.3f}" if res else "",
                f"{res[1]:+.3f}" if res and res[1] is not None else "",
                str(wav),
            ])


def analyze_file(args):
    import soundfile as sf
    x, fs = sf.read(args.file)
    if x.ndim > 1:
        x = x[:, args.channel]
    nominal = parse_speed(args.speed) if args.speed else None
    print(f"{args.file}: {len(x) / fs:.2f} s @ {fs} Hz")
    report(x, fs, nominal, args)


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(description="Acoustic camera shutter speed tester")
    p.add_argument("--list", action="store_true", help="list audio devices and exit")
    p.add_argument("--device", type=lambda v: int(v) if v.isdigit() else v, help="input device index or name")
    p.add_argument("--channel", type=int, default=0, help="input channel (0-based)")
    p.add_argument("--rate", type=int, default=96000, help="sample rate (default 96000)")
    p.add_argument("--file", help="analyze a WAV file instead of live input")
    p.add_argument("--speed", help="nominal speed for --file mode, e.g. 1/60")
    p.add_argument("--out", default="shots", help="folder for saved WAVs")
    p.add_argument("--trigger", type=float, default=-30, help="min trigger level, dBFS")
    # detector tuning
    p.add_argument("--highpass", type=float, default=1000, help="high-pass cutoff Hz")
    p.add_argument("--jump", type=float, default=6.0, help="min level jump (dB) to count as a new click")
    p.add_argument("--floor", type=float, default=8.0, help="min level as multiple of noise floor")
    p.add_argument("--rel", type=float, default=0.05, help="min level as fraction of loudest click")
    p.add_argument("--holdoff", type=float, default=1.0, help="min ms between clicks")
    p.add_argument("--quiet", type=float, default=1.5,
                   help="with an unknown speed (?), stop recording after this many seconds of quiet")
    args = p.parse_args()

    if args.list:
        import sounddevice as sd
        apis = sd.query_hostapis()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0:
                print(f"{i:3d}  [{apis[d['hostapi']]['name']}]  {d['name']}  ({d['max_input_channels']} in)")
        return

    if args.file:
        analyze_file(args)
    else:
        live(args)


if __name__ == "__main__":
    main()
