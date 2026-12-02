---
name: ig-field-debrief
description: >
  Generate a "D.A.T.A. Field Debrief": a 6-page sci-fi/HUD-styled Instagram
  growth analysis PDF (vitals, top-post signal map, root-cause diagnosis, a
  six-directive fix protocol, and a 14-day flight plan). Use when the user says
  "run a debrief on @handle", "analyze this instagram", "field debrief",
  "IG recon", "break down [someone]'s instagram", or asks for a recurring
  self-audit of their own accounts. Produces a print-perfect PDF, page PNGs, and
  a warm DM draft (for someone else) or a gameplan note (for the user's own pages).
---

# IG Field Debrief

A repeatable pipeline that turns any public Instagram account into a polished,
spaceship-console "field debrief" PDF with a real, actionable growth plan.
The reference output is `assets/reference_sample.html`, a fictional account.
Open it to see the exact look, voice, and density to match.

## Where the files are

This skill lives in the skill folder it was installed to: `~/.claude/skills/ig-field-debrief`
(Windows: `%USERPROFILE%\.claude\skills\ig-field-debrief`). It holds `SKILL.md`,
`render.py`, `shot.py`, and `assets/reference_sample.html`. Run the render
commands from that folder.

## When to use
- **One-off recon:** "run a debrief on @somehandle", "analyze @x's instagram".
- **Recurring self-audit:** debrief the user's own accounts and produce a
  gameplan (see "Weekly mode" at the bottom).
- Friends, prospects, clients, or the user's own pages: same pipeline.

## Output location
Ask the user where reports should live. If they have no preference, use their
Documents folder:
- One-off for someone else: `<Documents>/<handle>_DATA_debrief/`
- Recurring self-audit: `<Documents>/IG_Debriefs/<YYYY-MM-DD>_<handle>/`

Each run produces: `debrief.html`, `DATA_Debrief_<handle>.pdf`, `page_1..6.png`,
and either `DM_to_<name>.md` (someone else) or `gameplan.md` (own account).

## Setup (one time)
Rendering needs the Playwright Python package and a Chrome or Edge install
(it uses the one already on the machine, no browser download):

```
pip install playwright
```

`render.py` and `shot.py` print one line saying exactly what is missing if
either is not found.

---

## STEP 1: Gather the data

Goal: enough signal to be specific and honest. Never invent numbers. If a
metric cannot be confirmed, label it as an estimate and say so.

### A. Someone else's public account
Use the least-friction source that works, in this order:
1. **`chrome-cdp`** (best fidelity): drive the user's real, logged-in Chrome to the
   profile, scroll the grid, open recent posts, read like and comment counts.
   Follow the `chrome-cdp` skill for setup. Instagram shows more to a logged-in
   viewer and flags fresh throwaway browsers fast.
2. **Clean Playwright** (`webapp-testing` skill) for public, unauthenticated views of
   the profile and recent posts. Expect a login wall after a few posts.
3. **Manual:** if the user pastes counts or a screenshot, work from that.

Pull at minimum:
- Profile: followers, following, total posts, bio, link-in-bio present (y/n).
- A sample of the **most-recent 25-40 posts**: a one-line description of each plus
  its likes and comments (public engagement = likes + comments). Note format
  (reel / photo / carousel) and apparent topic or pillar.

### B. The user's own account
- Ask whether they have prior analysis, a content strategy doc, or locked content
  rules. Read it first and build on it, never contradict it.
- **Owner insights** (views, saves, shares, follows-from-post, % non-follower
  reach) are the gold metrics for the user's own pages. Prioritize them over
  likes. Get them from the Instagram professional dashboard through `chrome-cdp`
  (the user must already be logged in), or from numbers they paste in. If the user
  has connected the Instagram Graph API in this install, it can return the same
  per-post insights.

### Compute these derived numbers
- Avg likes/post, avg comments/post over the sample.
- **Engagement rate** = (avg likes + avg comments) / followers x 100. Benchmark:
  healthy small accounts run 3-6%; flag <1% as critical.
- Posting cadence (posts/day or /week).
- Rank posts by engagement, then identify the **top performers** and the
  **dead-weight** dragging the average.
- Cluster posts into **content pillars** and grade each pillar A-F by how the
  audience actually rewards it.

---

## STEP 2: Run the analysis (the framework)

Every debrief answers the same five questions, in this order. This is the core
of the product, so keep it rigorous and specific to the account, never generic.

1. **VITALS:** the raw telemetry and what it means. Lead with the one number
   that reframes everything (e.g. "0.18% engagement = 9 of every 5,000 react").
   Separate "the audience exists" from "the audience is being activated".
2. **SIGNAL MAP:** what the audience *actually rewards*. Two ranked bar lists:
   top transmissions vs. dead-weight. Name the pattern out loud.
3. **DIAGNOSIS:** the root cause(s), not symptoms. Usually 1-2 core problems
   (e.g. pillar scatter + announcement-style hooks). Pair a STRENGTHS column
   with a LEAKS column. Be honest but generous.
4. **THE PROTOCOL:** exactly six directives to raise the signal. Each = a
   punchy imperative title + 2-3 sentences of how + a one-line "WHY".
5. **14-DAY FLIGHT PLAN:** a day-by-day test run plus the success KPIs to watch
   (saves, shares, watch%, non-follower reach, not vanity likes) and a final
   transmission that lands the encouragement.

Voice and stance:
- Confident, precise, "spaceship console" mission-debrief tone, but the advice
  underneath is real social-media strategy, not theatrics.
- Generous and on the creator's side. The recurring thesis: *"You are not short
  on talent or material. The only fix is aim."* Diagnose problems as fixable.
- Default content principles: first-person high-stakes hooks, build every post to
  earn a SAVE or SHARE, hook = a promise or stake, not scenery. If the user has
  their own content rules, those win.

---

## STEP 3: Build the HTML

1. Copy `assets/reference_sample.html` into the run's work folder as `debrief.html`.
2. Replace ALL content with the new account's real analysis. Keep the `<style>`
   block, the `.page` (794x1123) structure, the 6-page order, and every visual
   component (topbar, stat grid, bar rows, diag columns, directive cards,
   timeline, callouts, quotes, footer). Only the *content* changes.
   The reference is a fictional account: no sample name, handle, number, or
   quote may survive into a real report.
3. Section grammar (repeatable building blocks already in the reference):
   - `.stat` cards with `.tag ok|warn|crit` and `.v ok|warn|crit` for color.
   - `.brow` bar rows: `<div class="lab">...</div><div class="track"><div class="fill f-green|f-cyan|f-amber|f-red" style="width:NN%"></div></div><div class="val">N</div>`. Width is relative to the top item.
   - `.diag .col.good` / `.col.bad` for strengths vs leaks.
   - `.directive` cards numbered 01-06 with `.why` lines.
   - `.tl .ti` timeline items for the flight plan.
4. Update the cover target block (handle, operator, class, sector, scan date,
   sample depth, clearance) and every footer page label.
5. Keep it to **exactly 6 pages**. Density should match the reference: full but
   not overflowing a page.

## STEP 4: Render
From the skill folder:
```
python render.py "<work_dir>"                 # -> DATA_Debrief.pdf
python shot.py   "<work_dir>"                 # -> page_1..6.png
```
Rename the PDF to `DATA_Debrief_<handle>.pdf`. Show the page PNGs in chat so the
user can see them (markdown image syntax, absolute paths). The page fonts load
from Google Fonts, so the machine needs internet access while rendering.

## STEP 5: Deliver
- **Someone else (friend, prospect, client):** write `DM_to_<name>.md`: a warm,
  casual, first-person DM in the user's voice (short and long version),
  explaining the gift and the one or two headline findings. Instagram DMs do not
  take PDFs, so send the text, then the PDF by email or text, or as page
  screenshots.
- **The user's own account:** write `gameplan.md`: the same findings distilled
  into this week's concrete posting plan (what to post, which hooks, what to
  stop), tied to the user's content rules.

---

## Weekly mode (recurring self-audit)
When run on a schedule (for example from a standing order):
1. For each target handle, run STEPS 1-4 and save under
   `<Documents>/IG_Debriefs/<YYYY-MM-DD>_<handle>/`.
2. Compare against the **prior week's** debrief in `IG_Debriefs/`: call out what
   moved (followers, engagement rate, best/worst format) and whether last week's
   directives were followed and worked.
3. Write a combined `gameplan.md` for the week and post a short summary in chat:
   top win, top leak, and the 3 highest-leverage moves for the next 7 days.
4. Do not publish anything. This is analysis and planning only.
