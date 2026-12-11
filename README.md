# Shutter Tester

Check a camera's shutter speeds with nothing but a microphone.

Shutter Tester listens to the shutter firing, finds each mechanical click (mirror up, first curtain, second curtain, mirror down) and measures the time between the curtain clicks. It then compares that time with the speed set on the camera and tells you how far off it is, in stops. It is useful for checking a film camera before you load it, after a service, or when buying one second-hand.

## Features

- **Auto-trigger.** Arm it, fire the shutter, and the shot is captured. It measures the room noise first, so it won't trigger on background sound. It keeps 0.3 s from before the trigger, and keeps recording until the shutter has gone quiet. With a speed set, it waits longer than the exposure itself; in `auto` mode it waits for **Auto: stop after quiet** (1.5 s by default; raise it for exposures longer than 1 s). Press **Finish** (or F) during a recording to stop it early and keep it. If the shot was too quiet to trigger, press Finish while armed to keep the last 10 s of audio and mark the shot by hand.
- **Waveform view.** Each detected click is marked, and the measured span is shaded green, amber or red.
- **Unknown speeds.** In `auto` mode it guesses the closest marked speed, which is handy for fixed-speed and point-and-shoot cameras. The clicks list shows the gap between each click and the next, and the speed that gap would mean.
- **Zoom and pan the waveform.** Scroll the wheel to zoom around the cursor; Ctrl+wheel changes the height; drag with the middle button to pan; **Fit** shows the whole recording again. When you zoom in, the real samples are drawn.
- **Listen to it.** **▶ Play view** (or Space) plays the part you're zoomed into, at 1× down to 1/32×, while a green playhead moves across the waveform. Slowed playback drops in pitch like a slowed-down tape, so each click becomes a separate thump. The volume is raised so quiet clicks can be heard.
- **Measure by hand.** If you can see the right points on the waveform, left-click the start and right-click the end, then drag either marker to fine-tune. **Clear markers** goes back to automatic detection.
- **Override the click pair.** If the detector picks the wrong pair of clicks, select the right two in the clicks list and it recalculates.
- **Detector tuning.** Adjust the detector and re-analyze the same shot without firing again.
- **History.** Every shot this session is listed, coloured by verdict. Each one is saved as a WAV, so you can check it in Audacity, and logged to a CSV.
- **Audio inputs.** Works with ASIO interfaces, as well as WASAPI, MME and WDM-KS inputs, at sample rates up to 192 kHz.
- **Open WAV.** Analyzes an existing recording.
- **Command line.** The same tester runs without the GUI.

## Download

Get `ShutterTester-<version>-win64.zip` from [Releases](../../releases). Unzip it anywhere you can write to, then run `ShutterTester.exe`. Python is not needed.

Settings, saved shots (`shots\`) and the log (`shutter_gui.log`) are kept next to the exe.

## How to test a camera

1. Put the microphone as close to the shutter as you can. For a film camera, open the back and point the mic at the curtains. A clip-on or contact mic works best.
2. Pick your input, channel and sample rate. 96 kHz or higher gives the best timing.
3. Press **Monitor input** and fire a few test shots. Set the **gain knob on your audio interface** so the peaks land in the green zone (−12 to −6 dBFS) and the **CLIP** light stays off. You set the gain on the interface, not in the app, because clipping happens inside the interface before the app receives the sound. Shots that clip are marked "clipped", because the distortion produces false clicks.
4. Set the camera's speed, type the same speed into **Speed** (for example `1/60`), and press **Arm** (or Enter). If you don't know the speed, as with a fixed-speed camera, leave **Speed** on `auto`. It then reports the closest marked speed, for example "≈ 1/125", instead of a verdict.
5. Fire the shutter. You get the measured time, the error in stops and a verdict:
   - **OK**: within 1/3 stop
   - **MARGINAL**: within 2/3 stop
   - **OFF**: more than 2/3 stop. *Slow* overexposes, *fast* underexposes.
6. Step to the next speed with ◀ ▶ and repeat. Tick **Re-arm after each shot** to fire several shots in a row at the same speed.

**On accuracy.** Above about 1/250 the curtain clicks overlap in a focal-plane shutter, so acoustic results at fast speeds are rough. For those speeds, an optical tester (light sensor) is the better tool.

## Troubleshooting

| Problem | Fix |
|---|---|
| A **"Select ASIO Driver"** window appears on first start | Some ASIO wrapper drivers ask this once for each new program. Pick your interface's driver. |
| "Invalid sample rate" | The driver doesn't support that rate (ASIO4ALL often only runs at 44.1 or 48 kHz). Choose another rate. |
| Too few clicks found | Move the mic closer. Or lower **Jump** or **Floor** and press **Re-analyze**. |
| Too many clicks (echoes, ringing) | Raise **Hold-off** or **Jump**, or select the right pair by hand. |
| The detector misses the real click | Place the start and end markers on the waveform yourself. |
| Something else | Check `shutter_gui.log` next to the exe. |

## Command line

```
python shutter_tester.py --list                         # list audio inputs
python shutter_tester.py --device 16 --channel 0        # live testing
python shutter_tester.py --file shot.wav --speed 1/60   # analyze a WAV
```

Run `python shutter_tester.py -h` to see the detector options.

## Run or build from source

Needs Python 3.10 or newer on Windows.

```
run_gui.bat     :: creates .venv, installs requirements, starts the GUI
build.bat       :: builds dist\ShutterTester-<version>-win64.zip with PyInstaller
```

On other platforms: `pip install -r requirements.txt`, then `python shutter_gui.py`.

## How it works

The signal is high-pass filtered to remove handling noise and rumble. The tool then follows a 0.5 ms RMS envelope of the sound. A new click is a sudden rise in level, not just a loud moment, so a second click still registers while the first is still ringing. With two clicks (a leaf shutter opening and closing), those two are used. With four clicks (SLR: mirror, curtain, curtain, mirror) the middle pair is used. In both cases the speed you set has no effect on which clicks are measured. With any other count, it uses the pair of neighbouring clicks whose gap is closest to the speed you set, or the longest gap in `auto` mode. The app warns you when that happens, so you can check the gaps and pick the pair yourself.

## License

[MIT](LICENSE): free to use, modify and share.
