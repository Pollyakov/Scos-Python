# What the SCOS app does beyond the MATLAB script

## 1. Added by the app, beyond the protocol

### 1.1 Checks that protect the measurement
- **Stale frames are thrown away.** Frames the camera captured before the operator clicked
  OK on a laser prompt are not used in a calibration. Without this check, the bright
  calibration could be built from frames taken with the laser still off. It does **not**
  help when OK is clicked before the laser is switched on — the next check does.
- **Light check in the bright calibration.** Only frames lit by the laser are counted: the
  dark frames at its start are skipped (lit = at least half the light of the live picture
  before the run). At the rig on 2 Dec 2026, OK was clicked before the laser was on; the
  first 56 of 600 bright frames were dark and made κ² about 32 % too high. If no light
  arrives within 30 s, the run stops.
- **Light check in the dark calibration.** If the laser is still on, or light flickers in,
  the run stops at once with a red window. If a small steady leak gets in (for example around
  the probe), an amber window asks the operator; **Stop** is the default. If the operator goes
  on, the leak is written into the files. This rule came from Vika's answer of 28 Oct 2026.
- **Laser-off check at the end.** After "Please turn off the laser" the app checks that the
  picture really went dark (a drop of at least 90 %). If it did not, a large red window says
  so.
- **A run that cannot give BFi stops.** If the corrected κ² is zero or negative in every frame
  of the first seconds, the run stops. The message names the likely cause, a dark calibration
  taken with light on the sensor. Before this check, the app showed an empty graph and wrote
  a file of empty values.
- **Lost frames are counted.** There are two kinds: frames the camera sent that never reached
  the PC, and frames the PC could not keep up with. The **Dropped** counter in the Info box
  is grey at 0 and turns into a red block when any frame is lost. Both counts are saved with
  the results.
- **Frame rate check.** If frames arrive at a different rate from the Frame Rate field (more
  than 5 % apart, measured over 3 s), a "Frame Rate Mismatch" window lists the likely causes.
  A typical cause is an old program still on the Arduino.
- **Arduino program sent at launch.** When External Trigger was left ticked, the app sends the
  program to the Arduino again when it starts. Start SCOS waits until the trigger pulses
  arrive.
- **Frame rate put back after the dark calibration.** If the frame rate cannot be restored,
  the run stops rather than measure at the wrong rate.
- **Cut Image crops on the camera itself.** The camera then sends only the ROI with a margin,
  which means less data and fewer lost frames. From the dark calibration to the end the crop
  and the ROI are **locked**, so both calibrations and the measurement use the same pixels.
  Measured: κ² over the same ROI is identical with and without the crop.
- **ROI checks.** Start SCOS is refused when no ROI circle is drawn ("No ROI Set"): the whole
  image would be measured, most of it gets no laser light, and the result would be noise.
  A circle outside the image, or too small for the window size, is refused too. Before these
  checks, the app ran both calibrations and then measured nothing useful.
- **Disk space.** With Save Frames ticked, Start SCOS first checks that the disk has room for
  the whole recording — also when the output folder was deleted meanwhile (then the drive is
  measured). The measurement stops cleanly if less than 2 GB is left.
- **The PC stays awake during a run.** From Start SCOS to the end the app asks Windows not to
  sleep or switch the screen off. At the rig on 2 Dec 2026 a laptop on battery went to sleep
  in the middle of a measurement and no frames came for 84 s.
- **Missing frames are reported.** If no frame arrives for 3 s during a calibration or the
  measurement, a window says so; when frames come back it says for how long they were
  missing.

### 1.2 Laser safety
- A safety warning at every start (real camera only) that must be confirmed. It says: goggles
  for the whole measurement; remove the probe only after checking that the laser's red light
  is off; remove it only by pulling the rubber strap backwards.
- At the end a window says when the probe may come off: green if the laser-off check passed,
  amber if the check could not run, red if it failed. A red window also opens when the run is
  stopped during the bright calibration, because the laser is then still on.
- In every safety window the safe button is the default, so Enter or Escape never confirms
  anything risky.

### 1.3 A record of how each result was made
Every results file also stores:
- the camera's model and serial number;
- where G came from;
- the camera's black level, as the camera reported it;
- which clock stamped the frames;
- the lost and dropped frame counts;
- the crop (position and size on the sensor);
- the light-check result;
- the code version (git commit).

A copy of the app's log goes into every session folder.

### 1.4 Tools for working without the lab
- **Playback:** the app can replay a recorded folder (MATLAB layout, including sessions saved
  by Save Frames) as if a camera were sending it. With this, the whole app was developed and
  tested at a desk.
- **Rehearsal:** a whole session runs with no person at the computer, every window is answered
  automatically, and the output files are checked. Deliberately broken versions of the app
  prove that these checks catch errors.
- **Session checkers:** `tools/check_session.py` checks a finished session, and
  `tools/check_saved_frames.py` checks a Save Frames folder before it goes to MATLAB.
- About 930 automatic tests, including the comparison with MATLAB, run before every change
  is saved.

### 1.5 Daily use
- One-step installation (`setup.bat`), a desktop icon, and a "Starting SCOS…" sign while the
  app loads.
- Only one copy can run at a time.
- If the app crashes, it shows a message and the details stay in `app.log`.
- The last-used settings are remembered between launches. Save Frames is the exception: it
  is off at every start on purpose.
- The window fits the rig PC's screen.
- There are no keyboard shortcuts. An old one could restart the camera during a run.

### 1.6 Windows the app shows

The app has **36 windows** of its own, plus 3 warnings in the status bar. Each one is a
situation the app recognises and handles: a safety step, a mistake caught before it spoils
data, or a fault reported instead of hidden. The MATLAB script runs after the recording, so it
needs none of them. What the operator should do in each window is in the User Guide, part 8.

**Laser safety**

| Window | What it is for |
|---|---|
| Laser safety | The safety rules at every start (goggles; remove the probe only with the laser off, by the strap); must be confirmed |
| Measurement Ended | Tells the operator to switch the laser off before anything else |
| Laser Is Off — Remove the Probe (green) | The picture went dark, so the laser is off: the probe may come off |
| Laser May Still Be On (red) | The picture did not go dark after "turn off the laser" |
| Laser-Off Check Could Not Run (amber) | The app could not check, so the operator must look at the laser's red light |
| Do Not Remove the Probe Yet (red) | The operator chose to go on while the laser may still be on |
| Calibration Stopped — Laser Still On (red) | The run was stopped during the bright calibration, when the laser is on |

**Calibration, in the protocol's order**

| Window | What it is for |
|---|---|
| Calibration — Step 1 of 2: Dark Frames | Laser off, then the dark calibration |
| Calibration — Step 2 of 2: Bright Frames | Laser on, subject in place, then the bright calibration |
| Dark Calibration Stopped — Light on the Camera (red) | The laser, or flickering light, during the dark calibration: the run stops |
| Light Leak During the Dark Calibration (amber) | A small steady leak: the operator decides, and the choice is written into the files |
| Bright Calibration Stopped — No Laser Light (red) | No lit frame within 30 s of OK at "turn on the laser": the run stops |
| Frame Rate Not Restored | After the dark calibration at maximum rate, the set rate could not be put back: the run stops rather than measure at the wrong rate |
| Dark Calibration Error, Bright Calibration Error | A calibration could not be finished |
| Short Recording Detected | A recording of 1 minute or less: offers "Pulsation lower level", as the protocol recommends |

**Mistakes caught before the measurement starts**

| Window | What it is for |
|---|---|
| Can't calculate SCOS | The camera's gain G was never measured (not in the lab's gain table): no measurement |
| Estimated G[DU/e] | The camera is in the table, but at another gain: G is estimated and the operator must agree |
| No ROI Set | No circle drawn: the whole, mostly dark image would give noise |
| ROI Outside the Image | The circle is off the image, or too small for the window size |
| Not Enough Disk Space | Save Frames would not fit on the disk |
| Cannot Save Frames | The frames folder cannot be made, for example because of Windows' path-length limit |
| Cannot Create Session Folder | The output folder cannot be made |
| Arduino Not Ready | The trigger program is still on its way to the Arduino |

**Faults with the camera, the trigger or the calculation**

| Window | What it is for |
|---|---|
| Corrected κ² Is Negative | No blood-flow value can be calculated: the run stops and names the likely cause (light in the dark calibration) |
| Frame Rate Mismatch | Frames arrive at a different rate from the Frame Rate field (an old Arduino program, an exposure too long for the rate, a loose trigger wire) |
| No Frames from the Camera | No frame for 3 s during a calibration or the measurement (the PC went to sleep, a loose cable, no trigger pulses); says how long when frames return |
| No Frames — No Triggers Received | External Trigger is on, but no trigger pulses reach the camera |
| No Frames — Arduino Disconnected | The Arduino is no longer found |
| Arduino Upload | Sending the program to the Arduino failed |
| Camera Error, Camera Warning | The camera reported a problem, for example a lost connection |
| SCOS Error | The calculation reported an error |

**The app itself**

| Window | What it is for |
|---|---|
| SCOS Is Already Running | A second copy would fight over the camera |
| SCOS Stopped — Error | An unexpected error is shown, and its details are kept in `app.log`, instead of the app just vanishing |
| Synthetic Source — Estimated G | Practice mode without a camera: makes clear the numbers are not real |

**Warnings in the status bar** (no window)

| Warning | What it is for |
|---|---|
| SCOS overload — camera capture is being throttled | The PC cannot keep up with the camera, so fewer frames may be measured |
| Camera: N frame(s) lost | Frames did not reach the PC; the **Dropped** counter turns red |
| Measurement stopped: the disk is almost full — the session is saved | Less than 2 GB was left on the disk, so the app stopped the measurement and saved everything |

---

## 2. Additional to MATLAB, and in the protocol

These are steps of `docs/SCOS_protocol.md` that the MATLAB analysis script does not do, because
it works on a finished recording.

**Live measurement**
- κ² and BFi are calculated for every frame while the camera runs. Several processing threads
  share the work, so the window never freezes.
- The rBFi graph is drawn live and refreshed every second. The mouse wheel stretches the time
  axis to look at a few heartbeats; a double-click shows the whole recording again.
- Measuring duration with automatic stop: 0 means "until Stop SCOS", up to 240 minutes.
  Stop SCOS always works, also in the middle of a calibration.

**The session runs itself, in the protocol's order**
1. G is taken from the gain table. A camera that is not in the table is refused, and the
   message names the missing serial number and bit depth.
2. The output folder is created and named from the Recording name plus the date and time.
3. "Please turn off the laser" opens, then the **dark calibration** runs. The external
   trigger is switched off and the camera runs at its maximum frame rate. 600 frames take
   about 5 s with a cut image and 12 to 17 s with the full image (measured at the rig).
4. "Please turn on the laser. Keep the subject in the measurement area." opens, then the
   **bright calibration** runs.
5. The measurement starts by itself.

Everything that needs the keyboard happens before the room goes dark.

- The settings are greyed out from Start SCOS until the end, as the protocol says.
- A coloured status box shows the current step and its progress.
- If the recording is set to one minute or less, the app offers to switch to "Pulsation
  lower level", as the protocol says.

**Files, written automatically for every session** (no "Save Data" button)
- `rBFi_resultsAndParameters.h5`: time, rBFi, ⟨I⟩, raw and corrected κ², BFi, and all
  parameters. It is written **during** the run, so a crash at hour 3 does not lose hours 0–3.
- `Calibration.h5`: the dark and bright calibrations.
- `rBfi_fig.png`: rBFi above ⟨I⟩, with a box of the parameters.
- **Save Frames** (a tick box): every raw frame as a TIFF, in the folder layout and with the
  file names the MATLAB script reads **unchanged**. This includes the `…_dark` and `…_bright`
  folders and the real black level in the folder name. The files' dates are set to the
  capture times, because the script sorts frames by file date.

---

## 3. What the MATLAB script has and the app does not (yet)

| MATLAB script | App |
|---|---|
| FFT of κ², SNR and pulse rate in bpm, in a figure | not in the app; the saved files can be analysed in MATLAB |
| Raw κ² plotted beside corrected κ² | raw κ² is saved in the results file, not plotted |
| Several ROI channels (`masks{ch}`) | one ROI circle |
| Reads `.avi` and `.mat` recordings | reads TIFF folders and TIFF stacks (playback only) |
| Saves `.fig` figures that can be reopened | saves a `.png` figure |
| Warns after the analysis if some κ² are negative | stops the run at the start if **all** κ² are negative; single negative frames get no BFi (empty value) and are counted |

---

## Where to read more

- `docs/SCOS_protocol.md`: the protocol the app follows.
- `README.md`: installation and a short guide.
- `docs/User_Guide.md`: the operator's guide, step by step.

*The MATLAB side was checked against `SCOSvsTime_Ver2.m` on GitHub as of 24 Nov 2026 (last
changed 15 Nov 2026).*
