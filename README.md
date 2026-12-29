# TLC RF Calculator

A web tool for measuring **retention factor (Rf)** values on photos of **thin
layer chromatography (TLC)** plates.

Load a photo of a plate, from your computer or straight from the Chemotion
electronic lab notebook (ELN). Two trained models propose the baseline, the
solvent front and the spots; you check and correct them in the browser. The
tool then computes the Rf of every spot, draws a numbered, annotated image,
and exports the results as CSV, or sends them back to the ELN.

```text
Rf = (distance from baseline to spot) / (distance from baseline to solvent front)
```

Rf runs from 0 (a spot on the baseline) to 1 (a spot at the solvent front).
Spots outside that range are left out.

## Using the tool

1. **Load a plate photo.** Choose **Upload local** (drag and drop, or pick a
   JPG, PNG or WebP of up to 25 MB; phone photos of 50 megapixels are fine), or
   **From ELN** when Chemotion opened the tool (without that, **From ELN**
   explains how to open the tool from the ELN).
2. **Optimise the image.** The photo opens in **Image Optimisation**. Drag the
   four numbered corners onto the corners of the plate; the thick edge
   (corner 1 to 2) becomes the top. Use the quarter-turn buttons if the plate is
   sideways or upside down. **Straighten perspective** corrects a plate that was
   photographed at an angle (when off, the image is only turned until the top
   edge is level and cropped). **Margin** (0 to 15 %) keeps some of the
   surroundings. The preview shows the result. **Proceed with TLC Analysis**
   makes the working image; **Skip image optimisation** uses the whole photo.
   Everything afterwards (lines, spots, Rf, exports) refers to the working
   image. **Back to image optimisation** (top band) returns to this screen and
   clears the annotations.
3. **Describe the plate (optional).** In the top band, give the **Mobile
   phase**, **Stationary phase** and **Visualisation** (suggestions to pick
   from, or free text; your recent entries are remembered in the browser).
   They are recorded with the result.
4. **Place the baseline and solvent front.** **Suggest Lines** proposes them;
   or click **Min Line** and click on the baseline (where the samples were
   applied), then **Max Line** and click on the solvent front. Drag either
   line to adjust it. Min is drawn in yellow, Max in magenta. If only one
   line is found, the other is an estimate: it is dashed and labelled
   *Min (estimate)* or *Max (estimate)* until you drag it into place. Lines run
   out into a margin around the image, where their edit and delete buttons sit.
5. **Mark the spots.** **Suggest Spots** searches between the two lines and
   proposes candidates; **Add Spots** places them by hand (a click on a line places a spot too; dragging the line moves it; spots must lie between Min and Max). Check for spots it
   missed (faint or touching spots in particular). Drag a spot to move it;
   double-click (double-tap on a touch screen) to delete it. Each spot is drawn
   as a ring with a dot at its centre and its number; the toolbar switches the
   rings, the centre dots and the numbers on or off and sets the ring size. A ring too small to
   read, or one that would reach another spot's centre, is drawn as the dot
   alone.
6. **(Optional) Label lanes and compounds.** **V-Line** marks a lane and
   **H-Line** a compound. Each has one label: type it or pick a
   suggestion (for example *starting material* or *product 1*). The ✎ beside a
   marker edits it later. Drag a label on the plate to move it (useful when
   neighbouring lane labels crowd each other), double-click it to edit it, and
   select it and press Delete (or its ×) to hide the text; the edit box shows
   it again. The line and its label stay in the table and CSV. A line labels a
   spot only if the spot's centre is at most one typical spot size from it, and
   closer to it than half the distance to the next line of the same kind (lines
   at the same position count as one). The spot size is the median width (for
   V-lines) or height (for H-lines) of the detected spots, or 4 % of the
   image's width or height when there are none. A spot no V-line labels has a
   blank lane; one no H-line labels shows "Unknown". So give every lane its own
   V-line, and put an H-line level with the spots it names.
7. **Read the results.** Rf is calculated automatically a moment after every
   change; the table shows a hint ("Place Min and Max", "Add spots") until
   there is something to calculate. Spots are numbered by lane from left to
   right, and from top to bottom (highest Rf first) within a lane; spots above
   one another count as one lane, also without a V-line. The same number stands
   next to each spot on the image. Click a row to highlight its spot.
8. **Export.** Download the **CSV**, the annotated **Image** or the
   **Annotations** file, or all three as one ZIP with **Download all**; for a
   plate from the ELN, **Send to ELN** uploads all three in one step (if the
   plate description is empty it first asks whether to send anyway). The files
   are named after the photo and the time of the result, e.g.
   `plate7_2026-11-16_14-32_rf.csv`, `..._annotated.png` and
   `..._annotations.json` (`tlc_plate_...` for an ELN image). **Copy Rf
   summary** copies the Rf values as one line in the style of Chemotion's TLC
   description, e.g. `TLC (CH/EtOAc 4:1); Rf (UV-Vis in nm, staining) =
   0.53 (SM)[h1], ...`, to paste into the ELN.

### Good to know

- **Suggested lines and spots are only suggestions.** The models can be
  wrong or miss a spot. Check them before relying on the Rf values.
- **Undo and redo** every edit with the toolbar arrows or **Ctrl+Z** /
  **Ctrl+Y** (**Ctrl+Shift+Z**).
- **Your work is kept.** The annotations of each image are saved in your
  browser as you go. If the page is reloaded, loading the same photo again
  offers to restore them, on the Image Optimisation screen: **Restore** makes
  the optimised image again as before, so the corners need not be set again.
  After **Skip image optimisation**, the offer comes after skipping again.
  **Reset** clears the annotations and that saved copy.
- **Annotations file.** The downloaded *Annotations* file (JSON) holds the
  lines, spots, labels, how the image was optimised, the marker settings and
  the plate description. To check a result later or continue it, load the
  original photo and press **Open annotations** (on the Image Optimisation
  screen or after it): the photo is optimised again as recorded in the file,
  and the annotations are placed on it. A file made with **Skip image
  optimisation** opens the same way. If you have the optimised image itself,
  load that instead; it is used as it is. A different image is refused, with
  the name of the expected photo.
- **What the CSV records.** Lines starting with `#` come first: the
  measurement, mobile and stationary phase, visualisation, app version, the
  photo's name and checksum, the working image's checksum, how it was
  optimised, whether Min and Max are `as set` or `estimated`, the two models
  and the time of calculation. Then one header row
  and one row per spot (spot, lane, compound, Rf,
  source, x and y in working-image pixels), and last a `# Rf summary:` line,
  with the mobile phase in place of "solvents" when given. The file contains no
  semicolons: Excel with German settings shows each line in column A, ready for
  "Text to Columns" (separator comma; under "Advanced", set the decimal
  separator to a point). Programs that skip
  `#` lines (for example pandas with `comment="#"`) read it as a table.
- **Labels on the image.** By default each spot carries its number. Tick
  **full labels** to add its Rf, compound and lane. Labels on the plate are
  sized from the photo, as on the saved image. **Text size** (10–500%)
  scales the text on the plate and on the saved image; changing it or **full
  labels** redraws the labels without a recalculation.
- **Contrast** (toolbar) changes only how the plate is shown. It does not
  change the image that is measured or detected, and it is not saved.
- **Help** (toolbar) has a short step-by-step reminder. Light and dark themes
  switch at the top right.

### Tips for good results

- Photograph the plate straight on, well lit, at high resolution.
- Put the corners on the plate in Image Optimisation, so the baseline is level
  and the background is gone before detecting.
- Check the proposed lines before suggesting spots: spots are searched only
  between them.

## For developers and deployers

A Django 5.2 app with a vanilla JavaScript front end, no database, and two
ONNX models for detection. See:

- **[docs/architecture.md](docs/architecture.md)**: design, module map,
  detection, security, memory use, testing, and deployment (Docker,
  environment variables).
- **[docs/eln-integration.md](docs/eln-integration.md)**: the Chemotion
  third-party-app contract and its deployment requirements.
- **[CHANGELOG.md](CHANGELOG.md)**: what changed in each version.

Quick start:

```bash
uv sync
DEBUG=True uv run python manage.py runserver   # then open http://localhost:8000/
```

A deployment needs only `ALLOWED_HOSTS` and, for the ELN, `ELN_ORIGIN`:

```bash
docker build -t tlc-rf-calculator .
docker run --rm -p 8050:8050 \
  -e ALLOWED_HOSTS="tlc.example.org" -e ELN_ORIGIN="https://eln.example.org" \
  tlc-rf-calculator
```

The version is at the top right of the page; hovering over it shows the build,
e.g. `Version 2.0.0, build 50eada0, built 2026-12-23 18:21 UTC`. Please give
this when reporting a problem. The build is read
from the git checkout; for a build without one, pass
`--build-arg BUILD_COMMIT=$(git rev-parse HEAD)`.

## Authors

Shilpa Bai Thotli, Nicole Jung, and contributors

Karlsruhe Institute of Technology (KIT), Germany.

## License

The code is under the MIT License, see [LICENSE](LICENSE).

The trained models in `tlc/ml_models/` (`spot_best.onnx`, `line_best.onnx`)
are not: they were trained and exported with Ultralytics YOLOv8 and are under
the GNU Affero General Public License v3.0 (AGPL-3.0), as declared in their
metadata. See [tlc/ml_models/LICENSE](tlc/ml_models/LICENSE). The AGPL-3.0
applies to them wherever they are used, including its conditions for running
them as a network service.
