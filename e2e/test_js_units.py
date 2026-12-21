"""Unit tests for the frontend's pure logic — no npm.

The page already loads the ES modules, so each test dynamically ``import()``s a
module in the browser and asserts on its exported pure functions. This gives
real unit coverage of `geometry`, `isHorizontalLine`, and the `textScale` clamp
without adding a Node/JS test toolchain.
"""

from __future__ import annotations


def test_geometry_clamp(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const g = await import('/static/tlc/js/geometry.js');
            return [g.clamp(-3, 0, 10), g.clamp(99, 0, 10), g.clamp(4, 0, 10)];
        }"""
    )
    assert result == [0, 10, 4]


def test_is_horizontal_line_by_type(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const a = await import('/static/tlc/js/annotations.js');
            return {
                min: a.isHorizontalLine({ type: 'min' }),
                max: a.isHorizontalLine({ type: 'max' }),
                horizontal: a.isHorizontalLine({ type: 'horizontal' }),
                vertical: a.isHorizontalLine({ type: 'vertical' }),
            };
        }"""
    )
    assert result == {"min": True, "max": True, "horizontal": True, "vertical": False}


def test_text_scale_reads_and_clamps(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const ui = await import('/static/tlc/js/ui.js');
            const el = document.getElementById('text-scale');
            const read = (v) => { el.value = v; return ui.textScale(); };
            return { def: read('100'), hi: read('9999'), lo: read('1'), bad: read('abc') };
        }"""
    )
    # 100% -> 1.0; clamped to [0.1, 5.0]; non-numeric -> 1.0
    assert result == {"def": 1.0, "hi": 5.0, "lo": 0.1, "bad": 1.0}


def test_candidates_on_one_spot_keep_the_more_confident(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const r = await import('/static/tlc/js/results.js');
            const box = (x, y, conf, w, h) => ({ x, y, conf, w, h });
            const a = box(100, 100, 0.4, 40, 40);
            const twin = box(104, 115, 0.9, 80, 80);  // centres inside each other's box
            const next = box(100, 145, 0.6, 40, 40);  // a box further on: another spot
            const pick = (cands, spots) => r.newCandidates(cands, spots).map((c) => c.conf);
            return {
                same: r.sameSpot(a, twin),
                neighbour: r.sameSpot(a, next),
                handPlaced: r.sameSpot(a, { x: 115, y: 85 }),
                notInBox: r.sameSpot(a, { x: 121, y: 100 }),
                noBoxes: r.sameSpot({ x: 1, y: 2 }, { x: 1, y: 2.5 }),
                run: pick([a, twin, next], []),
                again: pick([a, twin, next], [{ x: 104, y: 115 }, { x: 100, y: 145 }]),
            };
        }"""
    )
    assert result == {
        "same": True,
        "neighbour": False,
        "handPlaced": True,
        "notInBox": False,
        "noBoxes": False,
        "run": [0.9, 0.6],
        "again": [],
    }


def test_canvas_labels_follow_the_saved_images_size_rule(page, servers):
    """Canvas text uses the saved image's rule (0.55 Hershey units x s, s from
    the shorter side), in canvas px, never below a readable minimum."""
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const c = await import('/static/tlc/js/canvas.js');
            const px = (w, h, sf) => Math.round(c.plateFontPx(w, h, sf) * 10) / 10;
            return { small: px(300, 300, 1), phone: px(3000, 4000, 8), big: px(6000, 6000, 2) };
        }"""
    )
    # 300 px: s = 1, 0.55 * 28 = 15.4 px; a phone photo on a 500 px canvas
    # (5.8 px) is held at the minimum; 6000 px shown at half size: 46.2 px.
    assert result == {"small": 15.4, "phone": 11, "big": 46.2}


def test_marker_rules_collapse_a_ring_that_is_unreadable_or_reaches_a_neighbour(page, servers):
    """Item 4's rule, alone: the ring needs >= 3 dot radii on screen (dot 3 px:
    9 px) and must not reach another spot's centre (image px)."""
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const m = await import('/static/tlc/js/markers.js');
            // Image px throughout, as the exported image (tlc/results.py).
            const rings = (spots, radius, shorter = 1000) =>
                m.markerLayout(spots, radius, shorter).map((l) => l.ring);
            const apart = [{ x: 0, y: 0 }, { x: 500, y: 0 }];
            const close = [{ x: 0, y: 0 }, { x: 50, y: 0 }, { x: 500, y: 0 }];
            return {
                small: rings(apart, 8.9),
                exact: rings(apart, 9),  // 3 dot radii of 3 px
                big: rings(apart, 35, 4000),  // the export's dot is 12 px there: 36 needed
                bigExact: rings(apart, 36, 4000),
                touching: rings(close, 50),  // reaches the neighbour's centre
                clear: rings(close, 49),
                dots: [m.exportDotRadius(500), m.exportDotRadius(1500), m.exportDotRadius(2500),
                       m.exportDotRadius(4000)],
                dot: m.DOT_RADIUS_PX,
                defaults: [m.defaultRadius(3000, 4000), m.defaultRadius(300, 300),
                           m.defaultRadius(20, 20)],
                range: m.radiusRange(3000, 4000),
                // [ring, dot] per spot: dots off, then dots off with the ring
                // collapsed, then rings off.
                parts: [
                    [{ ring: true }, { circles: true, dots: false }],
                    [{ ring: false }, { circles: true, dots: false }],
                    [{ ring: false }, { circles: false, dots: false }],
                    [{ ring: true }, { circles: false, dots: true }],
                    [{ ring: true }, { circles: true, dots: true }],
                ].map(([l, s]) => { const p = m.spotParts(l, s); return [p.ring, p.dot]; }),
            };
        }"""
    )
    assert result == {
        "small": [False, False],
        "exact": [True, True],
        "big": [False, False],
        "bigExact": [True, True],
        "parts": [[True, False], [False, True], [False, False], [False, True], [True, True]],
        "dots": [3, 4, 8, 12],  # as Python's round: 4.5 -> 4, 7.5 -> 8
        "touching": [False, False, True],
        "clear": [True, True, True],
        "dot": 3,
        "defaults": [90, 9, 2],
        "range": {"min": 15, "max": 300},
    }


def test_plate_field_lists_join_and_split_the_visualisation(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const f = await import('/static/tlc/js/plate-fields.js');
            const joined = f.joinVisualisation(
                ['UV light, 254 nm', 'potassium permanganate'], ' my stain ');
            return {
                joined,
                none: f.joinVisualisation([], ''),
                split: f.splitVisualisation(joined),
                splitFree: f.splitVisualisation('ninhydrin; a; b'),
                empty: f.splitVisualisation(''),
                missing: f.missingFields(
                    { mobilePhase: 'x', stationaryPhase: ' ', visualisation: '' }),
                fixed: [f.MOBILE_PHASES.length, f.STATIONARY_PHASES.length,
                        f.VISUALISATIONS.length],
            };
        }"""
    )
    assert result == {
        "joined": "UV light, 254 nm; potassium permanganate; my stain",
        "none": "",
        "split": {"values": ["UV light, 254 nm", "potassium permanganate"], "free": "my stain"},
        "splitFree": {"values": ["ninhydrin"], "free": "a; b"},
        "empty": {"values": [], "free": ""},
        "missing": ["stationary phase", "visualisation"],
        "fixed": [3, 3, 10],
    }


def test_annotation_file_carries_plate_markers_optimisation_and_estimates(page, servers):
    """The plate block, marker settings and optimisation survive a round trip;
    estimates too; a file without them (written before they existed) still
    opens; one made on a rotated photo is refused."""
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const { state } = await import('/static/tlc/js/state.js');
            const f = await import('/static/tlc/js/annotation-file.js');
            state.lines = [
                { id: 1, type: 'min', y: 250, text: 'min', estimated: true },
                { id: 2, type: 'max', y: 50, text: 'max' },
            ];
            state.spots = [];
            state.mobilePhase = 'CH/EtOAc 4:1';
            state.stationaryPhase = 'silica gel 60 F254';
            state.visualisation = 'UV light, 254 nm; ninhydrin';
            state.markers = { radius: 12, circles: false, dots: false, numbers: true };
            state.optimisation = { skip: true, originalSha256: 'ab', originalName: 'p.jpg' };
            const data = JSON.parse(f.annotationsText());
            const roundTrip = { ...data };
            state.mobilePhase = state.stationaryPhase = state.visualisation = '';
            state.markers = { radius: 5, circles: true, dots: true, numbers: true };
            state.optimisation = null;
            f.applyAnnotations(f.validate(roundTrip).data);
            const restored = [state.mobilePhase, state.stationaryPhase, state.visualisation,
                              state.markers, state.optimisation.originalName,
                              state.lines.map((l) => [l.type, l.estimated])];
            // A file without the newer blocks: top-level phases, no markers.
            const old = { ...data };
            delete old.plate; delete old.markers; delete old.optimisation;
            old.mobilePhase = 'old mobile';
            old.lines = old.lines.map(({ estimated, ...rest }) => rest);
            f.applyAnnotations(f.validate(old).data);
            const oldState = [state.mobilePhase, state.visualisation, state.markers.radius,
                              state.lines.map((l) => l.estimated)];
            // A file whose markers block has no "dots" (made before it existed).
            state.markers = { radius: 5, circles: true, dots: false, numbers: true };
            const legacy = { ...data, markers: { radius: 7, circles: true, numbers: false } };
            f.applyAnnotations(f.validate(legacy).data);
            const legacyMarkers = { ...state.markers };
            const mk = { ...data.markers, dots: 'no' };
            const badDots = f.validate({ ...data, markers: mk }).error || null;
            return {
                legacyMarkers, badDots,
                version: data.version,
                keys: ['rotation', 'fineRotation', 'plateRegion', 'mobilePhase']
                    .map((k) => k in data),
                written: [data.plate, data.markers, data.optimisation.originalName,
                          data.lines.map((l) => !!l.estimated)],
                restored,
                old: oldState,
                badPlate: f.validate({ ...data, plate: { mobilePhase: 5 } }).error || null,
                badMarkers: f.validate({ ...data, markers: { radius: 'x' } }).error || null,
                rotated: f.validate({ ...data, rotation: 90, fineRotation: 0 }).error || null,
                fine: f.validate({ ...data, rotation: 0, fineRotation: 5 }).error || null,
                zero: f.validate({ ...data, rotation: 0, fineRotation: 0 }).error || null,
                cleaned: f.cleanText('  a\\n  b  ' + 'x'.repeat(200)).length,
            };
        }"""
    )
    assert result == {
        "legacyMarkers": {"radius": 7, "circles": True, "dots": True, "numbers": False},
        "badDots": "The annotation file has invalid marker settings.",
        "version": 1,
        "keys": [False, False, False, False],
        "written": [
            {
                "mobilePhase": "CH/EtOAc 4:1",
                "stationaryPhase": "silica gel 60 F254",
                "visualisation": "UV light, 254 nm; ninhydrin",
            },
            {"radius": 12, "circles": False, "dots": False, "numbers": True},
            "p.jpg",
            [True, False],
        ],
        "restored": [
            "CH/EtOAc 4:1",
            "silica gel 60 F254",
            "UV light, 254 nm; ninhydrin",
            {"radius": 12, "circles": False, "dots": False, "numbers": True},
            "p.jpg",
            [["min", True], ["max", False]],
        ],
        "old": ["old mobile", "", 12, [False, False]],
        "badPlate": "The annotation file has an invalid plate description.",
        "badMarkers": "The annotation file has invalid marker settings.",
        "rotated": (
            "This annotation file was made on a rotated photo and cannot be opened in this version."
        ),
        "fine": (
            "This annotation file was made on a rotated photo and cannot be opened in this version."
        ),
        "zero": None,  # rotation 0 / fineRotation 0 (an older file) opens
        "cleaned": 100,
    }


def test_old_files_open_with_one_label_and_new_ones_keep_position(page, servers):
    """An older file's text and type become one label (the text, else the type);
    only the new fields are written; offsets and hidden labels round-trip and
    are checked."""
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const { state } = await import('/static/tlc/js/state.js');
            const f = await import('/static/tlc/js/annotation-file.js');
            const l = await import('/static/tlc/js/labels.js');
            const file = (lines) => ({
                format: f.FORMAT, version: f.VERSION, lines, spots: [],
            });
            const old = file([
                { type: 'min', y: 250 }, { type: 'max', y: 50 },
                { type: 'vertical', x: 10, text: 'R1', kind: 'product 1' },
                { type: 'vertical', x: 20, text: '', kind: 'reagent' },
                { type: 'horizontal', y: 100, text: '  two\\n words ', kind: '' },
                { type: 'horizontal', y: 110 },
            ]);
            f.applyAnnotations(f.validate(old).data);
            const migrated = state.lines.slice(2).map((x) => [x.label, 'text' in x, 'kind' in x]);

            state.lines = [
                { id: 1, type: 'min', y: 250 }, { id: 2, type: 'max', y: 50 },
                { id: 3, type: 'vertical', x: 10, label: 'A', labelOffset: { dx: 12.345, dy: -7 },
                  labelHidden: true },
                { id: 4, type: 'horizontal', y: 100, label: 'B' },
            ];
            const written = JSON.parse(f.annotationsText()).lines.slice(2);
            f.applyAnnotations(f.validate(JSON.parse(f.annotationsText())).data);
            const back = state.lines.slice(2)
                .map((x) => [x.label, x.labelOffset || null, !!x.labelHidden]);

            const withLine = (extra) => {
                const data = file([{ type: 'vertical', x: 1, label: 'A', ...extra }]);
                return f.validate(data).error || null;
            };
            return {
                migrated, written, back,
                badOffset: withLine({ labelOffset: { dx: 'a', dy: 1 } }),
                badHidden: withLine({ labelHidden: 'yes' }),
                fine: withLine({ labelOffset: { dx: 1, dy: 2 }, labelHidden: false }),
                none: [l.lineLabel({}), l.lineLabel({ label: 'x', text: 'y' })],
            };
        }"""
    )
    assert result["migrated"] == [
        ["R1", False, False],
        ["reagent", False, False],
        ["two words", False, False],
        ["", False, False],
    ]
    assert result["written"] == [
        {
            "type": "vertical",
            "x": 10,
            "label": "A",
            "labelOffset": {"dx": 12.35, "dy": -7},
            "labelHidden": True,
        },
        {"type": "horizontal", "y": 100, "label": "B"},
    ]
    assert result["back"] == [["A", {"dx": 12.35, "dy": -7}, True], ["B", None, False]]
    assert (
        result["badOffset"]
        == result["badHidden"]
        == "The annotation file has an invalid label position."
    )
    assert result["fine"] is None
    assert result["none"] == ["", "x"]


def test_close_lane_labels_are_staggered_by_width(page, servers):
    page.goto(servers["new"] + "/")
    result = page.evaluate(
        """async () => {
            const l = await import('/static/tlc/js/labels.js');
            const box = (left, width) => ({ left, width });
            const rows = (...items) => l.staggerRows(items, 5);
            return {
                apart: rows(box(10, 30), box(100, 30)),
                crowded: rows(box(10, 60), box(30, 60), box(50, 20)),
                // order of the input does not matter, only position
                shuffled: rows(box(50, 20), box(10, 60), box(30, 60)),
                reuse: rows(box(0, 20), box(10, 20), box(40, 10)),
                shown: [
                    l.labelShown({ label: 'a' }),
                    l.labelShown({ label: 'a', labelHidden: true }),
                    l.labelShown({ label: '' }),
                ],
            };
        }"""
    )
    assert result["apart"] == [0, 0]
    assert result["crowded"] == [0, 1, 2]
    assert result["shuffled"] == [2, 0, 1]
    assert result["reuse"] == [0, 1, 0]  # the first row is free again by x=40
    assert result["shown"] == [True, False, False]
