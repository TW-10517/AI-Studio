# PROMPT — "3D office" multi-character animated scene

Build a single-page, in-browser 3D "office" visualization that shows a small team of stylized characters sitting at desks, walking between them, raising their hands, speaking, and handing off tangible deliverables to each other. The scene is **driven entirely by external events** (I will wire these up myself) — your job is to build the scene, the characters, the camera system, the state machine, the 2D overlays, and the look & feel.

**Ship as a single self-contained HTML file** (CSS + JS inline, no build step, no bundler). This must be a drop-in that another front-end can absorb.

---

## 1. Stack & file layout

- **Three.js r160** via a local `<importmap>`. No ES-module-level reassignments — the entire script must be `type="module"` and every function I call from outside the module (`officeEvent`, `setFocusProject`, etc.) must be declared as a plain function and later extended through a **side-hook pattern** (`window._hookName = …` called from inside the original function). Never do `officeEvent = function…` — in a module that throws silently and halts init.
- A single `<canvas id="stage">` holds the WebGL renderer. Two sibling `<div>`s stacked over the canvas hold the HTML overlays: `<div id="plates">` (nameplates) and `<div id="bubbles">` (speech bubbles). Both are `pointer-events: none; position: absolute; inset: 0; overflow: hidden`.
- All other UI chrome (camera buttons, caption, hint, question banner) lives in the same overlay stack, positioned absolutely over the canvas.

---

## 2. Color tokens (adapt to host app)

**Do not hard-code color literals in the scene materials. Use the recipient's existing design tokens.** Replace the placeholder names below with whatever the host app uses:

| Token name used below | Meaning | Where it's used |
|---|---|---|
| `--surface-0` | Deep background (near-black) | `scene.background`, office walls |
| `--surface-1` | Darker panel | Window frames, desk tops |
| `--surface-2` | Lighter panel | Floor planks, chair fabric |
| `--text` | Primary text on dark | Nameplate labels, bubble text |
| `--muted` | Dim text | Nameplate subtitles, hints |
| `--accent` | Primary brand | Active phase ring, selected plate border, "Live" chip |
| `--accent-2` | Secondary brand | Caption lead word, hover state |
| `--amber` | Attention | "Waiting for answer" monitor + speech bubble border + question banner |
| `--emerald` | Success | "Done" monitor overlay, finished phase check |
| `--rose` | Failure | Blocked monitor, failed phase |
| `role.<id>.color` | Per-character tint | Shirt lerp, nameplate dot, monitor header bar |

The scene uses **one unique hue per character** for their shirt (lerped 30% toward neutral grey so clothes still read as clothes) and their monitor's top header bar. The nameplate dot and the "Agent asks" bubble border inherit the same hue. Everything else uses the host-app surface/text tokens.

---

## 3. Scene — physical layout

Dimensions below are in Three.js units (1 unit ≈ 1 metre).

- **Room**: 30 × 18 floor plane with a subtle wood-grain procedural texture (canvas-generated, tiled). Three walls (back + two sides), each a tall plane, `surface-1` tint with a very light noise texture. Ceiling omitted — top-down camera needs a clear view.
- **Windows**: three plane meshes inset into the back wall at `y = 1.75, z = -8.995`, each 3.6 × 2.0. They sample two canvas-generated textures: **day** (warm sky gradient + building silhouettes) and **night** (deep navy + warm window lights). Swapping between them is the "Night" toggle.
- **Desks**: 9 desks laid out in two rows.
  - Back row (6 desks): `z = -5`, `x` positions `-10, -6, -2, 2, 6, 10`. Characters face the back wall so the camera sees their monitors.
  - Front row (3 desks): `z = 2.5`, `x` positions `-4, 0, 4`. Characters face forward.
  - Each desk is a box top (1.4 × 0.07 × 0.9) on two leg boxes, plus:
    - A monitor: a plane mesh (0.64 × 0.375) on a thin stand. The monitor surface is a **canvas texture** redrawn every frame (see §6).
    - A coffee mug: a short cylinder with the character's accent mug color.
    - An office chair: fabric seat box + back box + 5-pronged wheel base built from 5 rotated prisms around a central column.
- **"Aisle" line** in front of each row at `az = -3.3` (back) and `az = 4.4` (front). All walking happens along aisle y-axis before moving perpendicular to the destination desk — this keeps the pathing readable and avoids visual crossings.
- **Huddle area** at the far left (`x ≈ -13`): one presenter spot facing right + three audience spots facing left. Used when all characters stand up for a project-start kickoff.
- **Server rack area** at the far right (`x ≈ 11.2, z = 2.0`): a canvas-textured plane that draws stacked rack units with blinking LEDs. Three rack states — `idle` (random green/amber), `deploying` (teal shimmer), `live` (steady green). Deployment character walks here to "deploy".
- **Big screen** on the back wall center: a plane mesh (6.1 × 2.62) with a canvas texture, title **"AI FACTORY"** plus a 7-circle phase tracker.
- **Whiteboard** on a side wall: a plane texture that fills in an architecture diagram (5 labeled boxes + arrows) progressively over a short animation when the design phase runs. The fill-in uses a single `p` (0→1) parameter that reveals boxes and arrows by threshold.
- **Plants**: 3-4 potted plants as decoration — a short cylinder pot + a small cluster of icosahedron "leaves" in two greens, random-scaled.

---

## 4. Lighting

- `HemisphereLight(sky=warm-white, ground=warm-brown, 0.75 * PI)` for ambient fill.
- `AmbientLight(white, 0.12 * PI)` for a tiny floor lift.
- `DirectionalLight(warm-white, 1.25 * PI)` as the sun, positioned high behind the camera, `castShadow = true`, shadow map 2048².
- A second `DirectionalLight(cool-blue, 0.35 * PI)` as rim/fill from the opposite side.
- Four warm `PointLight`s hanging over the desks (`y = 2.9`, intensity 0), only turned on in **Night** mode.

**Day/Night swap** mutates: window texture, sun intensity (1.25 → 0.0), fill intensity (0.35 → 0), hemi intensity (0.75 → 0.1), the four point lights (0 → 2.5), and `scene.fog` (`FogExp2` at low density in night).

Renderer: `WebGLRenderer({ antialias: true })`, `outputColorSpace = SRGBColorSpace`, `toneMapping = ACESFilmicToneMapping`, `shadowMap.enabled = true`, `shadowMap.type = PCFSoftShadowMap`. DPR capped at `min(devicePixelRatio, 2)`.

---

## 5. Character model (stylized, low-poly, no imported mesh)

Each character is **built from primitives at runtime** — boxes, capsules, spheres, cylinders. Roughly 20-25 meshes grouped into a hierarchy so limbs can rotate:

```
root (Group — translated to walk the character around)
└─ body (Group — rotated to face a direction)
   ├─ hip box (pelvis)
   ├─ left leg: hip joint Group → thigh capsule → knee Group → shin capsule → shoe box
   ├─ right leg: mirror
   ├─ torso capsule (squashed to 1 × 1 × 0.68 — reads as a shirt)
   ├─ neck cylinder
   ├─ head Group: skull sphere (squashed), hair spherical cap, nose sphere
   └─ 2 arms: shoulder Group → upper-arm capsule → elbow Group → forearm capsule → hand sphere
```

Each character has `pose = [leftHipAngle, leftKneeAngle, rightHipAngle, rightKneeAngle]` and `headPose = [yaw, pitch]`. **One tick function** per frame reads these and sets joint rotations — no animation library.

**Shirt color** = the character's accent hue, lerped 30% toward neutral grey for believability. **Skin / hair / pants / mug** are per-character palette choices (keep 6-10 varied combinations so the team reads as diverse).

---

## 6. Monitor textures (per-character canvas)

Each character's monitor is a canvas texture, 256 × 150, redrawn every frame via `drawMonitor(a)`. State decides the layout:

- **`idle` / away**: dark panel, accent header bar, centered agent name + "Away from desk" / "Waiting for upstream".
- **`working` / `thinking`**: dark panel, accent header with `agent.label + " · thinking"`, then 9 rows of randomized colored "code line" rectangles (varying widths and colors from a 6-color palette, animated by `simT`), plus a blinking caret at the bottom-left.
- **`done`**: deep-green background, large green circle with a white tick (hand-drawn paths), caption "Done".
- **`waiting_user`**: amber header, giant "?" centered, caption "Waiting for your answer".
- **`blocked`**: rose header, giant "!", caption "Blocked".

Set `tex.needsUpdate = true` each redraw; use `THREE.SRGBColorSpace` on the canvas texture and `anisotropy = 4`.

---

## 7. Camera system

- `PerspectiveCamera(fov=38, aspect=16/9)`.
- Four presets, each with a target position and a `lookAt` target:
  - **Overview**: slightly elevated, back-right, framing all 9 desks. *(default)*
  - **Follow action**: follows whichever character most recently emitted an event, with easing.
  - **Top-down**: directly above center, orthogonal-looking (still perspective but high FOV squeeze).
  - **Night**: not a camera — a day/night lighting toggle on the same scene.
- All transitions are **critically-damped spring interpolation** on both position and lookAt (one-pole smoothing with configurable `tau ≈ 0.6 s`). Never snap — always ease.
- `OrbitControls` from the three addons, enabled only when the user drags, disabled while a scripted camera move is in progress. `enableZoom: true`, `enablePan: false`, `minDistance: 6`, `maxDistance: 40`.
- A row of pill buttons in the **top-right corner inside** the canvas container:
  ```html
  <div class="cam">
    <button data-cam="overview" class="on">Overview</button>
    <button data-cam="follow">Follow</button>
    <button data-cam="top">Top-down</button>
    <button data-time>Night</button>
  </div>
  ```
  CSS crucial detail: the container has `height: auto; align-items: center; display: flex; flex-direction: row;` and buttons are `height: auto; align-self: center; flex: 0 0 auto`. **Do not inherit `align-items: stretch`** — otherwise buttons stretch into tall vertical strips across the canvas.

---

## 8. Core state machine per character

```
a.state ∈ { 'idle', 'working', 'thinking', 'done', 'waiting_user', 'blocked' }
a.atSeat : bool    // sitting vs standing
a.needsAnswer : bool
a.lookAt : Vector3 | null   // null = look forward
```

**Idle motion** (every frame, always):
- Breathing: `body.position.y += sin(simT * 1.1 + seed) * 0.005`.
- Subtle head sway: `head.rotation.y = sin(simT * 0.4 + seed) * 0.05`.
- Hands twitch while typing: elbow angle oscillates ±0.1 rad at 3 Hz when `state === 'working'`.
- Mug raises to the lips every ~12 s (state-independent): animate the arm up, pause 1 s, return.

**Sitting → standing**:
- Raise body.position.y from `0.15` (seated on chair fabric) to `0` (floor level) over 0.4 s.
- Legs straighten (hip 0, knee 0).
- `atSeat = false`.

**Walking (to a target x, z along the aisle rule)**:
1. Compute path: `current → aisle y-of-current-row → aisle y-of-target-row → target.`
2. Face direction = atan2(dz, dx). Rotate `body` to that yaw over 0.2 s.
3. Translate root along path at ~2.6 units/s. Legs animate in opposition: `hipAngle = sin(walkPhase) * 0.6`, `kneeAngle = max(0, -cos(walkPhase)) * 0.9`. `walkPhase += Δt * speed * 2π / stride`.
4. At arrival, face destination, stop leg motion (lerp back to 0).

**Sitting**: inverse of stand; body drops 0.15, hips bend to -0.9 rad, knees to -1.1 rad, `atSeat = true`.

**Raise-hand (when `needsAnswer`)**: lerp right shoulder to `-1.4` rad (arm up), head tilts up `headPose[1] = 0.2`.

**Look-at**: if `a.lookAt` is set, smoothly rotate head toward it (per-frame yaw/pitch toward the vector from head → target, clamped to ±45°).

---

## 9. Handoff animation (the hero moment)

When a handoff event fires (`from_agent`, `to_agent`, `deliverable_label`):

1. `from` character stands up at their desk, walks to a "pickup" spot at their desk edge.
2. A **document mesh** is spawned — a flat white plane (0.62 × 1.85 at scale 0.3) with a canvas texture on it labelled with `deliverable_label`. Parent it to the `from` character's hand (right forearm).
3. `from` walks aisle → target aisle → `to`'s desk. As they walk, their hand holds the doc level with their chest.
4. On arrival, they face `to`. The `to` character stands up to meet them at the desk edge.
5. The doc re-parents to `to`'s hand (snap, or a 0.2 s tween of world-space position).
6. `to` sits back down, `from` walks back to their own desk and sits. The doc goes onto `to`'s desk (fade out after 0.6 s).

Between steps, use a small **wait(seconds)** awaitable: `simT`-based promise that resolves when `simT` advances past a target. All sequences are `async` so multiple characters can act in parallel safely, with a `runId` counter — incrementing it cancels any in-flight sequences (used when the user switches projects).

---

## 10. HTML overlays (2D on top of 3D)

**Nameplates** (one per character). Each frame:
1. For each character, project their head's world position into normalized device coords: `vec.project(camera)`, then convert to CSS px within the canvas rect.
2. Position a `<div class="plate" data-agent="…">` at `(x, y - 48px)`, `transform: translate(-50%, -100%)`.
3. Hide plates off-camera (any component outside `[-1, 1]`).
4. Plate HTML:
   ```html
   <div class="plate">
     <span class="swatch" style="color: {role.color}; background: {role.color}"></span>
     <span class="nm">Requirements</span>
     <span class="state">WORKING</span>  <!-- only shown on .active -->
   </div>
   ```
5. CSS: `max-width: 160px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;` to prevent overlap when desks are close.
6. The active character's plate gets `.active` class (accent border + glow + show state chip).

**Speech bubbles** (per character, at most ONE per character — dedupe by `agent-id` key, not per-question). When a new question comes in for an agent that already has a bubble, **update the existing bubble**, show `"Agent asks (N)"` with the latest question text. Removed when all questions for that agent are answered.

Bubble element:
```html
<div class="bubble">
  <b>Requirements asks (3)</b>
  Who is the primary user of this app?
</div>
```
Position above the agent's head (same projector as nameplates, offset -110% in Y). Inherits accent color for the border and the `b` label. **The bubbles container MUST have `overflow: hidden`** so a bubble projected off-canvas is clipped rather than drawn in the middle of the page.

Fade-in: 0.35 s ease-out scale 0.6 → 1.0.

---

## 11. Event-driven API

Everything the scene does is reactive. Expose a single entrypoint:

```js
window.officeEvent({
  type:         'phase.started' | 'phase.finished' | 'task.started' | 'task.finished' |
                'handoff' | 'questions.asked' | 'question.answered' |
                'project.started' | 'project.finished' | 'project.failed',
  agent:        'requirements_analyst' | … ,  // optional: the actor
  phase:        'requirements' | 'design' | … ,
  project_id:   string,                        // optional: which project this is about
  payload:      { … }                          // type-specific data
});
```

Handler switch:
- `project.started` → all characters walk to the huddle area, presenter waves, 2 s pause, everyone returns to their desks.
- `phase.started` → mark the phase's character(s) as `working`, zoom camera to them if "Follow" is active.
- `task.finished` → `done` monitor overlay for 1 s, then back to `idle`.
- `handoff` → run the handoff sequence in §9 using `from_agent`/`to_agent`/`deliverable` from payload.
- `questions.asked` → affected character sets `needsAnswer = true`, `lookAt = CAMERA_LOOK_TARGET` (so they turn to face the viewer), and a speech bubble is created/updated.
- `question.answered` → decrement that agent's bubble question count, remove when 0, clear `needsAnswer`.
- `project.finished` (success) → everyone stands and claps (quick arm wave loop), big screen shows ✓, rack turns `live`.
- `project.failed` → monitors flash rose, characters slump (small `body.rotation.x` forward).

**Catch-up mode**: track incoming event timestamps. If > 4 events arrive in 2.5 s, **set `catchupMode = true`** — handoff animations become 0.2 s snaps instead of 3 s walks, bubbles fade without the entrance animation, and camera jumps instead of easing. Return to normal when the stream is quiet for > 2 s.

**Project filter**: all callers pass a `project_id`. The scene should maintain a `focusProjectId` global. **Events whose `project_id` doesn't match the focus are ignored** by the scene (but still forwarded to any UI hook). This is critical if multiple projects run concurrently.

---

## 12. Frame loop

```js
let simT = 0;
function tick(t){
  const dt = Math.min(0.05, (t - lastT) / 1000);
  simT += dt;
  stepCameras(dt);           // critically-damped spring toward target
  for (const a of AGENTS){
    applyIdleMotion(a, dt);
    applyPoseLerp(a, dt);    // move actual joint rotations toward a.pose/headPose
    drawMonitor(a);          // redraw the canvas texture
  }
  drawScreen(); drawRack(); drawWB(wbP);
  projectNameplates(); projectBubbles();   // HTML overlay positions
  renderer.render(scene, camera);
  lastT = t;
  requestAnimationFrame(tick);
}
requestAnimationFrame(tick);
```

Keep the loop under ~4 ms of main-thread work on a modern mid-range laptop. All canvas textures together must not exceed ~16 MB VRAM.

---

## 13. Layout container & responsiveness

The scene lives inside a parent flex container (`.main-office`) that fills the remaining space after the host app's chrome. Minimum 560 × 320 CSS px; aspect ratio adapts to its container. Resize observer updates the renderer and the camera aspect.

Below 820px wide, flip to portrait: `aspect-ratio: 9/16`, hide inactive nameplates (keep only `.plate.active`), halve the font sizes of plates and bubbles.

If the host app provides a "focus mode" button, support toggling `body.classList.toggle('aux-collapsed')` / `'nav-collapsed'` — the scene must re-fire its resize handler afterward (setTimeout 50 ms then `window.dispatchEvent(new Event('resize'))`).

---

## 14. Chrome inside the canvas

Four small HTML elements overlaid at fixed corners:

1. **Caption** (top center) — `.caption`: pill, `background: rgba(surface-0, 0.72)`, `backdrop-filter: blur(10px)`, 12.5 px text. Shows a short status like "`Architect` is handing architecture to `Frontend Dev`". `z-index: 7` so it's never covered.
2. **Camera bar** (top right) — described in §7. `z-index: 6`.
3. **Hint** (bottom left) — `.hint`: tiny pill "drag to rotate · scroll to zoom". **Fades out after 6 s** (`opacity .6s ease; .hint.fade { opacity: 0; pointer-events: none; }`). `z-index: 5`.
4. **Question banner** (bottom center) — `.q-banner`: amber pill "Requirements has questions for you ·  3  · Answer →". Only visible when there are pending questions for the focused project. `z-index: 8`. Clicking it dispatches a `scene:open-questions` CustomEvent for the host app to handle.

---

## 15. Dark-theme look & feel (abstract)

- Font stack: **Inter**, fallback `-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, sans-serif`. Base size 12.5-13px in overlays.
- Border radius language: **999px** for pills (buttons, bubbles-when-small, status chips), **10-14px** for cards/panels, **8px** for inline buttons.
- Spacing scale: **4 / 8 / 12 / 16 / 24 px**. Stick to it.
- Elevation: every floating overlay gets `box-shadow: 0 10px 30px rgba(0,0,0,.4-.6)`, plus a 1px line border using `rgba(text, .08)`.
- Backdrop blur (`backdrop-filter: blur(6-14px)`) on every pill/panel that sits over the scene.
- WCAG AA contrast on all text over 3D content — never pure white on light surface tokens; always put text on a translucent dark pill.
- No emoji except the day/night icon and the ✓ / ! / ? status glyphs.

---

## 16. Build-order checklist

1. HTML scaffold with `<canvas>`, overlays, cam buttons, caption, hint, bubble container, plates container.
2. Three.js scene + camera + renderer + lights + fog.
3. Floor, walls, windows (both day/night textures).
4. One desk builder function, called 9 times. One chair builder.
5. One character builder. 9 characters, 9 color slots.
6. Big screen + whiteboard + server rack + plants.
7. Canvas-texture `drawMonitor`, `drawScreen`, `drawWB`, `drawRack` — all called from the tick.
8. Frame loop with camera spring, idle motion, pose lerp, texture updates, overlay projector.
9. Character state machine (`idle`, `working`, `done`, `waiting_user`, `blocked`, `thinking`) + monitor drawing per state.
10. Async sequence primitives: `wait(s)`, `walkTo(a, {x, z})`, `sit(a)`, `stand(a)`, `faceTarget(a, target)`.
11. Handoff sequence — composed from the primitives above.
12. Huddle sequence for project-start; rack-deploy sequence for devops.
13. Nameplate projector (every frame, dedupe-safe).
14. Bubble system (one bubble per agent, dedupe by agent id, clamp to container, auto-fade on removal).
15. Event dispatcher `officeEvent(ev)` with the switch from §11. Project filter. Catch-up mode.
16. Camera presets + OrbitControls integration; day/night toggle.
17. Overlay chrome CSS (caption, cam pill container, hint, banner) with the z-indexes and the `align-items: center` rule from §7.
18. Responsive breakpoint + focus-mode `resize` hook.

---

## 17. Acceptance criteria

- At 1440 × 900, all 9 desks are visible in the "Overview" camera with no clipping.
- Firing `officeEvent({type:'handoff', agent:'architect', payload:{from_agent:'architect', to_agent:'frontend_dev', deliverable:'spec'}})` makes the Architect stand, walk across the room with a paper in hand, deliver it to Frontend Dev, and sit back down — in roughly 4-6 s, or ~0.5 s in catch-up mode.
- Firing `questions.asked` with 3 questions for `requirements_analyst` shows **one** bubble labelled "Requirements asks (3)" above that character's head, and they turn to face the camera and raise a hand. Answering 2 questions updates the bubble to "(1)". Answering the last one removes the bubble and lowers the hand.
- Clicking "Top-down" smoothly transitions over ~1 s.
- Clicking "Night" swaps window textures, dims sun, lights the hanging lamps, over ~0.8 s.
- The camera pill bar at top-right stays as a short horizontal row — **never** stretched into vertical strips.
- Bubbles never appear outside the canvas.
- Two projects running concurrently and emitting events in parallel do not confuse the scene: it only animates the focused project's events.

---

**Deliverable**: one HTML file plus the Three.js r160 vendored files (`three.module.js` + `controls/OrbitControls.js`). No network calls. No build step.
