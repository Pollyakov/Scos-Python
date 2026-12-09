# SCOS — User Guide for Operators

How to run a blood-flow measurement with the SCOS app, step by step. Written for the person
at the rig. No programming knowledge is needed.

Installing the app is described in [`README.md`](../README.md). This guide starts with the app
already installed and the SCOS icon on the desktop.

**Contents:** 1 Before you start · 2 Start the app · 3 The window · 4 Prepare the picture ·
5 Settings · 6 Run a measurement · 7 After the measurement · 8 Windows the app may show,
and what to do · 9 Good habits · 10 Practising without the rig

---

## 1. Before you start

**Laser safety, always:**
1. The subject must wear **laser-safety goggles** for the **whole measurement**.
2. Remove the probe **only after checking that the laser is off**: the **red indicator light**
   on the laser is **not lit**.
3. Remove the probe **only by pulling the rubber strap backwards**.

The app reminds you of these rules, but it does not replace the lab's safety training.

**Check before you start:**
- The Basler camera is connected to the PC by its cable.
- If you use **External Trigger**, the Arduino is connected by USB, and its trigger wire goes
  from Arduino **Pin 7** to the camera's **Line2**.
- The disk has space. This matters most with **Save Frames**, which needs about **5.7 GB per
  minute** at full image size.
- Decide on a **Recording name** (for example `subject03_rest`). You will type it **before**
  the room goes dark.

---

## 2. Start the app

1. **Double-click the SCOS icon** on the desktop.
2. A "Starting SCOS…" sign appears. Loading can take up to half a minute.
3. The **Laser safety** window opens. Read it, then click **I confirm**. (**Exit**, and also
   pressing Enter or Escape, closes the app.)

   ![The Laser safety window: three rules, and the buttons I confirm and Exit](images/user_guide/laser_safety.png)

4. The main window opens.

Only one copy of SCOS can run at a time. If you see "SCOS Is Already Running", look for its
window on the taskbar.

If **External Trigger** was ticked when the app was last closed, the app now sends the
Arduino program again. This takes about 10 seconds. The status bar at the bottom says
"Arduino: trigger pulses active" when it is done.

---

## 3. The window

![The main window during a measurement: the small camera picture top left, the rBFi graph below it, the settings, Stop SCOS, Save Frames, Status and Info on the right](images/user_guide/main_measuring.png)

*The main window during a measurement, at the rig PC's screen size. The pictures in this
guide were made by replaying a lab recording, so the camera settings in them (Mono10, 5 ms,
24 dB, 40 Hz) are that recording's, not the lab's normal values.*

| Area | What it is for |
|---|---|
| **Left: the camera picture** | The live image. Below it are the buttons **Auto ROI**, **Draw ROI**, **Clear ROI**, **Auto Contrast** and **Cut Image** |
| **Right, top: Camera** | Format, Exposure (ms), Gain (dB), Frame Rate (Hz), Trigger Delay (µs), External Trigger |
| **Start Video** | Turns the live picture on and off |
| **SCOS box** | Recording name, Dark Frames, Bright Frames, Window Size, Processing workers, Measuring duration, Norm. type |
| **Start SCOS** (green) | Starts the session. While a session runs, it becomes **Stop SCOS** (red) |
| **Save Frames** (in a yellow frame) | Also saves every raw frame |
| **Status** | The current step in large letters, and its progress below |
| **Info** | Frame rate, processing time, **Dropped** frames, image size, ROI, ⟨I⟩ (mean intensity), κ² and 1/κ² |
| **Graph** | rBFi over time, live |
| **Status bar** (bottom edge) | Messages: the session folder, warnings, the end of the session |

**The steps shown in the Status box:**

| Status | Meaning |
|---|---|
| IDLE | The camera is off |
| PREVIEW | The live picture is on; nothing is measured |
| DARK CAL | Dark calibration (laser off) |
| BRIGHT CAL | Bright calibration (laser on, subject in place) |
| MEASURING INIT | The measurement has started; the app is collecting the first seconds for the normalization |
| MEASURING | rBFi is measured and drawn |
| FINISHED | The session is saved |
| ERROR | Something stopped the run; a window or the status bar says what |

---

## 4. Prepare the picture

1. Click **Start Video**. The live picture appears and the status becomes **PREVIEW**.
2. If the picture is too dark or too bright on the screen, click **Auto Contrast**. This
   changes only the display, not the data.
3. Set the **ROI**, the circle where blood flow is measured:
   - **Auto ROI** places a circle on the brightest area by itself.
   - **Draw ROI** places a red circle in the middle. Drag it onto the lit area, and drag its
     edge to change its size.
   - **Clear ROI** removes the circle.
4. *(Optional, recommended)* Click **Cut Image**. The camera then sends only the area around
   the circle. This means less data, fewer lost frames, and a faster dark calibration. The
   button changes to **Full Image**, which goes back to the whole sensor. While the image is
   cut, the circle cannot be moved: click **Full Image** first if you need to move it.

Start SCOS needs a circle. Without one it refuses with "No ROI Set": the whole image would be
measured, and most of it gets no laser light, so the result would be noise. The circle only
chooses the pixels used for the calculation; to keep and save whole frames, set the circle and
don't click **Cut Image**. The circle must also lie on the image and must not be tiny. If it
does not, Start SCOS refuses with "ROI Outside the Image".

**To see the picture larger**, drag the thin divider between the picture's buttons and the
graph downwards. Drag it back up before the measurement, so the graph has room.

![PREVIEW with the camera picture enlarged and the red ROI circle on the lit area](images/user_guide/main_preview.png)

*PREVIEW, with the divider dragged down. The red circle is the ROI; the small square on its
edge is the handle for changing its size.*

---

## 5. Settings

The app remembers your last settings when you close it. Check them anyway before each
session. **Save Frames** is the exception: it is always off when the app starts.

**Camera box.** The lab's normal values are:

| Field | Normal value | Note |
|---|---|---|
| Format | Mono12 | |
| Exposure (ms) | 8 | in **milliseconds** |
| Gain (dB) | 8 | The camera must be in the lab's gain table at this gain (see section 8, "Can't calculate SCOS") |
| Frame Rate (Hz) | 20 | |
| External Trigger | as your experiment needs | When ticked, the Arduino sets the pace. Ticking it sends the Arduino program, which takes about 10 s |

**SCOS box:**

| Field | Default | What it means |
|---|---|---|
| Recording name | empty | The start of the session folder's name. The date and time are always added. Empty → `scos_<date>_<time>` |
| Dark Frames | 600 | Frames in the dark calibration |
| Bright Frames | 600 | Frames in the bright calibration |
| Window Size | 7 | Size of the small square (7 × 7 pixels) in which speckle contrast is calculated. Keep 7 unless told otherwise |
| Processing workers | 3 | How many parallel threads calculate. Keep 3 |
| Measuring duration (min) | ∞ (0) | 0 / ∞ = until you click Stop SCOS. Otherwise the measurement stops by itself after this time. Maximum 240 min (4 h) |
| Norm. type | Number of seconds, 5 s | How rBFi is normalized: by the first 5 s of the measurement ("Number of seconds"), or by the lower level of the pulse ("Pulsation lower level"). If you set the duration to 1 minute or less, the app asks whether to switch to "Pulsation lower level"; the protocol recommends it |

**Save Frames.** Tick it to keep every raw frame, for example for checking in MATLAB. "Frames
will be saved" then shows beside it. The frames take a lot of space: about **5.7 GB per
minute** (about 340 GB per hour) at full image size, much less with Cut Image. The app checks
the free space before it starts.

From **Start SCOS** until the session ends, all settings, the ROI and Cut/Full Image are
**locked** (greyed out). This is on purpose: the calibrations and the measurement must use
the same settings.

---

## 6. Run a measurement

**Before you click Start SCOS:** the subject is in place with goggles on, the probe is on,
the live picture shows the lit area, the ROI is set, and the Recording name is typed.

### Step 1 — Start SCOS
Click **Start SCOS**. The windows below open **in this order**, so that everything that needs
the keyboard comes before the room goes dark:

1. *(Only if needed)* **"Estimated G[DU/e]"**: the camera is in the gain table, but not at
   this gain. Read it and click OK. The app uses an estimated value.
2. **"Choose folder to save this session's results"**: pick the folder where sessions are
   kept. The app creates the session folder `<Recording name>_<date>_<time>` inside it.

### Step 2 — Dark calibration
3. **"Calibration — Step 1 of 2: Dark Frames"**: *Please turn off the laser.*
   Switch the laser **off**, check that its red light is not lit, then click **OK**.

   ![The dark-frames prompt: Please turn off the laser, with OK and Cancel](images/user_guide/prompt_dark.png)

4. The status shows **DARK CAL** and counts "Dark cal: N / 600". The camera runs at its
   fastest rate here, so this is quick:
   - with **Cut Image**: about **5 seconds** for 600 frames;
   - with the **full image**: about **12 seconds** for 600 frames.
   
   The exact time depends on the size of the cut and on the PC.

   ![DARK CAL in the Status box, counting the dark frames; the camera picture is black](images/user_guide/main_dark_cal.png)

   *During the dark calibration the picture is black and the settings are greyed out.*

If the app sees light during the dark calibration, it shows one of these windows:
- red **"Dark Calibration Stopped — Light on the Camera"**: the laser is probably still on,
  or light flickers in. The run has stopped and nothing was measured. Switch the laser off,
  check the probe, and click **Start SCOS** again.

  ![The red window THE CAMERA IS NOT DARK](images/user_guide/dark_not_dark.png)

- amber **"Light Leak During the Dark Calibration"**: a little steady light gets in, for
  example around the probe. **Stop** (the default) is the better choice: seat the probe
  tighter or dim the room light, then start again. **Continue** measures anyway, and the leak
  is written in the session's files.

  ![The amber window Some light reaches the camera, with Continue and Stop](images/user_guide/light_leak.png)

*(The numbers in these two pictures are examples.)*

### Step 3 — Bright calibration
5. **"Calibration — Step 2 of 2: Bright Frames"**: *Please turn on the laser. Keep the subject
   in the measurement area.* Switch the laser **on**, then click **OK**.

   ![The bright-frames prompt: Please turn on the laser. Keep the subject in the measurement area](images/user_guide/prompt_bright.png)

6. The status shows **BRIGHT CAL** and counts "Bright cal: N / 600". This runs at the set
   frame rate:
   - 600 frames at 20 Hz take **30 seconds**;
   - 60 frames take 3 seconds.
   
   In general: Bright Frames ÷ Frame Rate.

   The app counts only frames lit by the laser. If you click OK a moment before the laser is
   really on, the label shows **"Bright cal: waiting for the laser light — N dark frame(s)
   skipped"** and the count starts when the light arrives — nothing to do. If no light
   arrives within **30 seconds**, the run stops with the red window **"Bright Calibration
   Stopped — No Laser Light"**.

### Step 4 — The measurement
7. The measurement starts **by itself**. The status shows **MEASURING INIT** and
   "Normalizing — 2.0 / 5 s". The first seconds set the normalization. Before them, the app
   may wait up to about 5 more seconds while it checks the camera's clock.
8. Then the status becomes **MEASURING** (green). The graph shows rBFi, and the remaining
   time shows if you set a duration. Each heartbeat is one peak in the graph (see the
   picture in section 3).

**While it runs, watch:**
- **Dropped** in the Info box: grey `Dropped: 0` is good. A **red block** means frames were
  lost. The run goes on and the count is saved. Mention it when you hand over the data.
- The **status bar**, for warnings such as "SCOS overload" or "Camera: N frame(s) lost".
- **The graph:** turn the mouse wheel over it to stretch the time axis, and drag to slide
  it. **Double-click** shows the whole recording again. This changes only the display.
  Do **not** click the graph's **Reset** button during a run: it clears the curve on the
  screen. The data in the file is not affected, but you lose the live view of what came
  before.

### Step 5 — Stop
9. Click **Stop SCOS**, or wait until the measuring duration ends.
10. **"Measurement Ended"**: *Measurement has ended. Please turn off the laser.* Switch the
    laser **off**, then click **OK**.
11. The app checks that the picture went dark, saves everything, and then shows when the
    probe may come off:

| Window | Colour | What to do |
|---|---|---|
| **"Laser Is Off — Remove the Probe"** | green | Check that the laser's red light is not lit, then remove the probe by pulling the rubber strap backwards |
| **"Laser-Off Check Could Not Run"** | amber | The app could not check. Check the red light yourself, then remove the probe by the strap |
| **"Laser May Still Be On"** | red | The picture did not get dark. Switch the laser off and click **Check again**. **Continue anyway** saves the data without a passed check; only use it if you are sure |
| **"Do Not Remove the Probe Yet"** | red | Comes after "Continue anyway". Do not remove the probe until the laser's red light is off |

![The green window Laser is off — you may remove the probe](images/user_guide/probe_removal_ok.png)

*The green window: all is well.*

![The red window LASER MAY STILL BE ON, with Continue anyway and Check again](images/user_guide/laser_may_still_be_on.png)

*The red window: the picture did not get dark. Click **Check again** after switching the
laser off.*

The status bar then says "Session finished → <folder>", and the status returns to **PREVIEW**.
You can start the next session.

**Stopping early.** **Stop SCOS** always works, even in the middle of a calibration:
- During the **dark calibration**: nothing is measured, and the folder is kept and renamed as
  a cancelled run.
- During the **bright calibration**: the laser is on, so the red window **"Calibration
  Stopped — Laser Still On"** opens. Switch the laser off before the probe comes off.
- During the measurement: everything up to that moment is saved as usual.

---

## 7. After the measurement

The session folder `<Recording name>_<date>_<time>` holds:

| File | What is in it |
|---|---|
| `rBFi_resultsAndParameters.h5` | Time, rBFi, mean intensity ⟨I⟩, κ² before and after correction, all settings, the camera, and lost-frame counts |
| `Calibration.h5` | The dark and bright calibrations |
| `rBfi_fig.png` | A picture: rBFi on top, ⟨I⟩ below, and a box with the settings. Open it to take a quick look at the session |
| `app.log` | Everything the app did during the session |
| `Frames\` | Only with Save Frames: every frame as a TIFF, in the layout Vika's MATLAB script reads |

**To check a session**, open Command Prompt in the `Scos-Python` folder and run:

```
venv\Scripts\python.exe tools\check_session.py "<session folder>"
```

**Before giving saved frames to Vika**, check them too:

```
venv\Scripts\python.exe tools\check_saved_frames.py "<session folder>"
```

Each line says OK or NOT OK.

---

## 8. Windows the app may show, and what to do

Listed by the window's title (shown in its top bar).

| Window title | What happened | What to do |
|---|---|---|
| **Laser safety** | Shown at every start | Read it, click **I confirm** |
| **SCOS Is Already Running** | A second copy was started | Use the window that is already open (taskbar) |
| **SCOS Stopped — Error** | The app met an unexpected error and closed | **Copy `app.log`** from the `Scos-Python` folder somewhere safe **before** starting again (the next start overwrites it). Send it to whoever looks after the app |
| **Can't calculate SCOS** | This camera (serial number and format) is not in the lab's gain table `CamerasMeasuredGain.csv` | You cannot measure with this camera until its gain has been measured and added to the table. The live picture still works |
| **Estimated G[DU/e]** | The camera is in the table, but not at this gain | Click OK to measure with an estimated G, or stop and use the table's gain (8 dB for the rig camera) |
| **Synthetic Source — Estimated G** | Practice mode with a synthetic file (section 10): there is no camera, so G is estimated | Click OK. The numbers are for learning the buttons only |
| **SCOS Error** | The calculation reported an error | Read the message, stop the run, keep `app.log` |
| **Arduino Not Ready** | The Arduino program is still being sent | Wait about 10 s until the status bar says "Arduino: trigger pulses active", then click Start SCOS again |
| **Arduino Upload** | Sending the program to the Arduino failed | Check the Arduino's USB cable, untick and tick External Trigger again |
| **No ROI Set** | Start SCOS was clicked with no circle | Click Auto ROI or Draw ROI, put the circle on the laser spot, then Start SCOS |
| **ROI Outside the Image** | The circle is off the image or too small | Move it onto the image or make it larger (or click Auto ROI), then Start SCOS |
| **Not Enough Disk Space** | Save Frames needs more space than is free | Free space, choose another disk, set a shorter duration, use Cut Image, or untick Save Frames |
| **Cannot Save Frames** | The frames folder could not be created (for example, the path is too long) | Choose a folder with a shorter path, or a shorter Recording name |
| **Cannot Create Session Folder** | The folder could not be made | Choose another location and start again |
| **Short Recording Detected** | You set the duration to 1 minute or less | **Yes** switches to "Pulsation lower level", which the protocol recommends for short recordings |
| **Calibration — Step 1 of 2: Dark Frames** | Start of the dark calibration | Laser **off**, then OK |
| **Calibration — Step 2 of 2: Bright Frames** | Start of the bright calibration | Laser **on**, subject in place, then OK |
| **Dark Calibration Stopped — Light on the Camera** (red) | Light during the dark calibration; the run stopped | Laser off (red light not lit), check the probe and the room light, Start SCOS again |
| **Light Leak During the Dark Calibration** (amber) | A little steady light gets in | **Stop** (default): fix the leak and start again. **Continue**: measure anyway; it is recorded |
| **Bright Calibration Stopped — No Laser Light** (red) | No frame was lit in the 30 s after OK at "Please turn on the laser"; the run stopped | Check that the laser is on and reaches the measurement area, then Start SCOS again |
| **Frame Rate Not Restored** | After the dark calibration the camera's frame rate could not be set back; the run stopped | Stop Video, start it again, check Frame Rate, Start SCOS again |
| **Dark Calibration Error** / **Bright Calibration Error** | A calibration could not be finished | Read the message. Start again; if it repeats, keep `app.log` |
| **Corrected κ² Is Negative** | No blood-flow value could be calculated in the first seconds; the run stopped | Most often the dark calibration had light in it. Make sure the laser is off for the dark step and start again |
| **Frame Rate Mismatch** | Frames arrive at another rate than the Frame Rate field | The window lists the likely causes. Most common: an old program on the Arduino (untick and tick External Trigger), an exposure too long for the frame rate, or a loose trigger wire. During a run the measurement goes on; stop it if the rate matters |
| **No Frames from the Camera** | During a calibration or the measurement no frame came for 3 s or more (it also says when frames came back, and for how long they were missing) | The run goes on by itself. Likely causes: the PC went to sleep (closing the lid does that), a loose camera cable, or — with External Trigger — no pulses from the Arduino. The results have no data for the missing time |
| **No Frames — No Triggers Received** | External Trigger is on, but the camera gets no pulses | Check the trigger wire (Arduino Pin 7 → camera Line2) |
| **No Frames — Arduino Disconnected** | The Arduino is no longer found | Check its USB cable, then tick External Trigger again |
| **Camera Error** / **Camera Warning** | The camera reported a problem | Read the message. "Camera connection lost": check the cable and click **Start Video** again |
| **Measurement Ended** | The measurement stopped | Laser **off**, then OK |
| **Laser May Still Be On** (red) | The picture did not get dark after "turn off the laser" | Laser off, **Check again** |
| **Laser Is Off — Remove the Probe** (green) | All is well | Check the red light, remove the probe by the strap |
| **Laser-Off Check Could Not Run** (amber) | The app could not check | Check the red light yourself, then remove the probe by the strap |
| **Do Not Remove the Probe Yet** (red) | You chose "Continue anyway" with the laser possibly on | Switch the laser off first |
| **Calibration Stopped — Laser Still On** (red) | You stopped during the bright calibration | Switch the laser off before the probe comes off |

**Messages in the status bar** (no window):
- "SCOS overload — … camera capture is being throttled": the PC cannot keep up. Fewer
  frames may be measured. Use Cut Image next time.
- "Camera: N frame(s) lost": frames did not reach the PC. **Dropped** turns red.
- "Measurement stopped: the disk is almost full — the session is saved": less than 2 GB was
  left, so the app stopped the measurement and saved everything.

---

## 9. Good habits

- Type the **Recording name before** Start SCOS. Afterwards the room is dark.
- Use **Cut Image** when you can. It means fewer lost frames and a faster dark calibration.
- **Tick Save Frames** before Start SCOS when the frames will be needed. It is off at every
  start, and it was forgotten twice at the rig.
- Make sure the laser is really **off** for the dark step. Its red light must not be lit.
- Switch the laser **on first**, then click OK at the bright step.
- A laptop: keep the **charger in** and do not close the lid during a run. The app keeps the
  PC awake from Start SCOS to the end, but a closed lid still puts it to sleep.
- **Do not click Continue** on a red or amber window unless you know why.
- After a session, look at `rBfi_fig.png` and at the **Dropped** count.
- If anything odd happens, keep that session's `app.log` (it is in the session folder) and
  write down the time.

---

## 10. Practising without the rig

You can learn the buttons at a PC without a camera. Open Command Prompt in the `Scos-Python`
folder and run:

```
venv\Scripts\python.exe tools\synth_tiff.py --out scratch\mock.tif --frames 300
venv\Scripts\python.exe main.py --mock-tiff scratch\mock.tif
```

To replay a real recording, or a session saved with Save Frames, run:

```
venv\Scripts\python.exe main.py --mock-folder "D:\path\to\recording_folder"
```

The app then behaves as with a camera, with these differences:
- there is no laser-safety window at the start;
- with `--mock-folder`, the dark calibration plays the recording's `_dark` folder;
- with `--mock-tiff`, the "Synthetic Source — Estimated G" window opens at Start SCOS, and the
  numbers have no biological meaning.
