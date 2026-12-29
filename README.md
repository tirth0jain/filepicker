# FilePicker

A lightweight, non-intrusive Windows background utility that monitors a download
folder, detects completed files, displays a metadata popup, renames the file
according to a strict standard, and routes copies into structured directories.

Built with **Python 3.10+**, **customtkinter** (modern dark UI) and **watchdog**
(folder monitoring).

---

## Features

- **Folder watcher** — monitors `watch_directory` and ignores temporary files
  (`.crdownload`, `.part`, `.tmp`, `.download`, hidden files). Waits for the
  file size to stabilise and write locks to be released before triggering the
  popup. Simultaneous downloads are queued and handled one at a time.
- **Metadata popup** — a top-most modal dialog showing the target file banner,
  Company / Site dropdowns (with an inline *Add New Site* flow), Document Type,
  Material multi-select (with *Add Material*), Financial Year, Serial Number, a
  *Received Copy* checkbox, and a live filename preview. **At least one
  material must be selected before saving** — a delivery note always carries a
  material, and an empty selection would leave a dangling `-` in the filename.
- **File preview** — a **👁 Preview** button in the popup expands the window to
  the right and shows the file preview **embedded in the same window** (no
  separate window). Click **✕ Close Preview** to collapse it back:
  - **PDFs** (PyMuPDF) — page-by-page with Prev/Next, plus zoom controls
    (**+ / − / Fit Width** or **Ctrl + mouse wheel**). Pages are rendered at a
    low base DPI for fast text loading and PNG-compressed (a 2 MB raw page
    becomes ~14 KB), so even 50+ page documents stay light in memory. Zooming
    re-renders at a higher DPI so text stays crisp and readable.
  - **Images** (Pillow) — zoomable, PNG-compressed, scrollable.
  - **Excel** (openpyxl/xlrd) — shown as a table with a sheet selector.
- **Strict filename format** —
  `{Company}-{Doc Type}-{FY}-{Serial}-{Site Name}-{Material Shortcodes}.{ext}`
  e.g. `Acme-DC-26-27-0001-Site 1 - Mumbai-A+C.pdf`.
  The Received/Submitted status is deliberately *not* in the filename — it is
  reflected only in the destination folder
  (`.../[Doc Type]/[Received or Submitted]/`).
- **Financial Year** — read from the **Delivery Note No.** the document
  prints (`RS/DC/25-26/123` → `25-26`) and shown in an editable *Financial
  Year* dropdown, so a note from the previous year is filed as `25-26`
  instead of whatever today's date would give. The Indian fiscal year
  (Apr 1–Mar 31) is only the default: Aug 2026 → `26-27`, Feb 2026 → `25-26`,
  and the menu always offers the two previous years and the next one.
- **Directory routing** — copies the file (once) into:
  `[root]/[Company]/[Client]/[Site]/[Doc Type]/[Received or Submitted]/[filename]`,
  plus an extra copy into `[root]/[Company]/All DC/[Received or Submitted]/` whenever the
  Doc Type is `DC`. Collisions are handled with a `_1`, `_2`, … suffix (never
  blindly overwritten).
- **Duplicate check** — before saving, FilePicker looks in the Doc Type folder
  for the exact filename **and** for another file with the same **serial
  number** (the Delivery Note No.), even under a different name, and asks:
  *Keep Both* / *Replace Old* / *Skip New File*.
- **Config persistence** — all companies, clients, sites, materials and doc
  types are read from and written back to `config.json` dynamically.
- **OCR auto-fill (optional)** — set `"enable_ocr": true` in `config.json` and
  every download is read the moment it lands (PDF or image, all files at once)
  with **DeepSeek V4.1 Flash** on **CommandCode** (thinking **off**, ~4 s a
  note), pre-filling **Company (Supplier) / Client (Buyer) / Site (Other
  References)** so you only have to verify and hit *Save & Organize*. Uses your
  **CommandCode** API key — see
  [OCR setup](#ocr-setup-commandcode--deepseek-v41-flash). The model is switched
  from the tray icon (right-click → **OCR model**), no config editing needed.
- **Logs pushed to the repo** — the compiled app uploads its logs to
  [`logs/FilePicker.log`](https://github.com/tirth0jain/filepicker/blob/main/logs/FilePicker.log)
  about a minute after startup and then **hourly**: one rolling file with the
  **last 3 days** of every copy's `FilePicker.log` + `FilePicker.trace.log`
  merged in time order (older lines pruned on every push, local logs
  not pruned). Shared installs are opt-in. No more copying logs off the
  scanner PC — see
  [Logs in the GitHub repo](#logs-in-the-github-repo--one-rolling-3-day-file).
- **Keyboard-first** — the popup takes the keyboard the moment it opens (no
  click needed), so its shortcuts work immediately: **Ctrl+S** Save & Organize,
  **Ctrl+Delete** Skip, **Ctrl+P** Preview, and **Alt + a material's 2-letter
  code** (Alt+AL = Aluminium) to toggle a material from any field. Shortcuts
  are **Caps Lock-proof**: Tk matches a key by its keysym, and Caps Lock turns
  Ctrl+S into keysym `S`, so every letter shortcut is bound in both spellings
  (and the Alt chord is case-folded) — Caps Lock on or off, the same keys
  work. Question
  dialogs (duplicate file, site of another client) show a letter on every
  option — press **Ctrl+Y / Ctrl+N / Ctrl+M / Ctrl+K** to answer instantly, or
  move the selection with the **arrow keys** and press **Enter**. In the *site
  of another client* dialog the **Move its sites here** option is the blue,
  Enter-selected one (merging the other client into this one is the usual
  answer); *Keep here* and *Cancel* stay neutral, and Escape cancels.
  The popup also verifies a moment after opening that it is really on screen
  and re-shows itself if Windows left it hidden (and re-centres it if it
  ended up off-screen), so a popup can never be silently missing while the
  queue waits for it. A background watchdog logs the UI thread's stack if the
  popup loop ever stalls or a popup stays hidden — see
  [One instance — and what happens when no popup appears](#one-instance--and-what-happens-when-no-popup-appears).

---

**Already filed? (duplicate check):** before a file is copied anywhere,
FilePicker looks in the Doc Type folder it is going to and asks if this
document is already there — in **two** ways:

* the **exact filename** it is about to write already exists;
* **another file carries the same serial number** (the Delivery Note No.), even
  under a different name — the same note scanned twice usually lands on a
  slightly different filename (another material picked, a different financial
  year, the other status folder), which a name check cannot see. The scan covers
  the whole Doc Type folder, so a document filed as *Received* is found when the
  same one arrives as *Submitted*; for a **DC** the company's `All DC` copy
  counts too, **but only when its filename names the same site** — `All DC` is
  shared by every client and serial numbers repeat across clients/sites, so a
  same-serial file there belonging to another site/client is a different
  delivery note, not a duplicate. Nothing else is searched — not another site,
  not another client, not another Doc Type.

The question then offers three answers:

| Answer | What happens |
|---|---|
| **Keep Both** (Ctrl+K) | the filed copy keeps its name, the new one is saved alongside it (`…_1` when the name is identical) — use it for extra pages/copies of the same note |
| **Replace Old** (Ctrl+Y) | the old file(s) with that serial are deleted and this one is saved in their place |
| **Skip New File** (Ctrl+N) | the filed copy stays, the new download is dropped from the watch folder |

Closing the dialog (or Escape, or Enter on the selected option — *Skip* is
selected first) means **Skip**, so a stray keypress never overwrites a filed
document. Set `"check_serial_duplicates": false` in `config.json` to file by
name only (the exact-filename check stays either way).

---

**How fast a popup appears:** the watcher waits until the new file has stopped
growing **and** is no longer locked, then opens the popup — that wait is
**1 second** by default (`"popup_delay_seconds"` in `config.json`, clamped to
0-10s; it was 3s before 0.6.42), and the UI checks its popup queue every 50ms,
so a finished scan is on screen about a second after the scanner stops writing.
The lock check is what protects a download that is still in progress: a browser
writing a file holds it open, so it never pops up early. Raise
`popup_delay_seconds` on a machine whose scanner writes in slow bursts, or set
it to `0` for the snappiest popups.

---

## Installation

Requires **Python 3.10+** and a Windows machine.

```bash
cd filepicker
pip install -r requirements.txt
```

## Configuration

Edit `config.json` (next to the app) to set your folders and options:

```json
{
  "watch_directory": "C:/Users/<Username>/Downloads",
  "root_directory": "D:/Company_Data",
  "doc_types": ["DC", "Tax Invoice", "Purchase Order", "MTC"],
  "materials": {
    "Aluminium": "A",
    "Carbon": "C",
    "Stainless Steel": "SS",
    "Mild Steel": "MS",
    "Galvanized Iron": "GI"
  },
  "companies": ["Acme Corp", "Beta Industries"],
  "clients": {
    "Alpha Infra": ["Site 1 - Mumbai", "Site 2 - Pune"],
    "Beta Projects": ["Plant Central"]
  }
}
```

New companies, clients, sites, materials and doc types added from the UI are
saved back to this file automatically. The first entry in `companies` is the
default shown in the popup's Company dropdown.

## One install on a server folder — a watch folder per person

Several people can run **one** FilePicker folder kept on a server share
(`\\SERVER\FilePicker`, or a mapped drive such as `Z:\FilePicker`): everybody
double-clicks the same `FilePicker.exe`, shares one catalog, and still gets
their **own** watch folder — so the popup opens on the person who dropped the
file and on nobody else.

### Setting it up

1. **Copy the whole FilePicker folder to the share** — `FilePicker.exe` plus
   everything next to it, `config.json`, `github_token.txt`, and each person's
   own `commandcode_token.txt` (the key file is never put in the shared
   `config.json`).
2. **Tell FilePicker it is a shared install** — in that `config.json`:

   ```json
   { "shared_install": true }
   ```

   (Running the exe straight off a network path is detected automatically;
   set the flag explicitly for a share Windows does not report as remote.)
3. **Optional — assign the folders from the config** so nobody is asked:

   ```json
   {
     "watch_directories": {
       "manish": "Z:/Manish-D/1 SCANNER/…/tally-dc-source",
       "nitin@PC-02": "Z:/Nitin-D/1 SCANNER/…/tally-dc-source"
     }
   }
   ```

   Keys may be the Windows account (`manish`), `account@pc` or `PC-02\manish`.
4. **Each person just runs `FilePicker.exe` from the share.** The first launch
   asks *"Where do YOUR files land?"* and remembers the answer **for that
   Windows account only** — in `%LOCALAPPDATA%\FilePicker\settings.json` on
   their own PC, never in the shared file. Later changes: tray →
   **Change watch folder…** (the tray also always shows `Watching: <folder>`).

### What is shared and what is per person

| Shared (`config.json` on the server) | Per person (`%LOCALAPPDATA%\FilePicker\settings.json`) |
|---|---|
| clients, sites, mappings, materials, doc types, companies | watch folder, sorted root folder |
| the default watch folder for anyone without their own | popup delay, OCR on/off + model + endpoint |
| the optional `watch_directories` assignment | auto-start at login (a per-PC Windows entry) |

### Why the popup only opens for the person who dropped the file

* Each copy watches **its own folder**, and the watcher does not descend into
  subfolders — a colleague's folder is never even looked at.
* Every copy publishes its folder into `<share>/users/<account>@<pc>.json`
  (one file per person, so nothing needs locking). A copy still sitting on a
  wider folder — the shared default, a parent — skips a file that landed inside
  a colleague's own folder and says so in its log: *their* popup handles it.
* Two copies on the **same** folder are detected and reported (both would pop
  up for every file there) — the fix is one `Change watch folder…` click.

### Catalog edits, sync and updates

* Catalog edits are written to the shared `config.json`, so the next popup on
  every machine has them; no GitHub round trip is involved
  (`enable_live_config` / `enable_github_push` are off by default on a shared
  install — the file on the server *is* the live config. To turn GitHub sync
  back on for one person, put `"enable_live_config": true` in *their*
  `%LOCALAPPDATA%\FilePicker\settings.json`.)
* Two people saving at the same moment cannot lose each other's work: the write
  takes a short lock next to `config.json` and **union-merges** the catalog
  (nothing is lost; deletions still delete through `removed_clients`). A client
  somebody **removed** stays removed even on a machine that has not seen the
  removal yet — a copy that still has it cannot re-publish it, while a
  deliberate re-add (adding it again in the popup) always wins and is recorded
  in `re_added_clients`. A client mapping can never point at a client that is
  no longer in the catalog.
* A shared install **never updates itself** — replacing the exe everybody is
  running from is the admin's job. Tray → *Check for updates* reports what is
  available; install it by replacing the files in the share when nobody is
  running FilePicker.
* Logs go to each person's own `%LOCALAPPDATA%\FilePicker\FilePicker.log`
  instead of one interleaved file on the share. Each copy can also upload its
  log to the repo's rolling `logs/FilePicker.log` (see
  [Logs in the GitHub repo](#logs-in-the-github-repo--one-rolling-3-day-file));
  the upload is safe to run from many PCs because the pushes are merged, not
  overwritten. Log pushing is **off on shared installs unless explicitly
  enabled** (`"push_logs_to_github": true` in the shared `config.json` or a
  per-person override in `%LOCALAPPDATA%\FilePicker\settings.json`), so a
  token in the server folder never enrols every colleague's logs by itself.
  The trace file goes to the same per-person folder on a shared install.

Everybody needs read **and write** access to the share: `config.json` is
written whenever somebody adds a site, client or mapping.

## OCR setup (CommandCode + DeepSeek V4.1 Flash)

When enabled, every new download opens the popup already pre-filled with the
supplier / buyer / site read from the document — no manual typing.

1. **Get the key** — a CommandCode API key (`cmd login`, or the key from your
   CommandCode dashboard). It is *not* a GitHub token.
2. **Give it to FilePicker** — put the key in a text file **next to
   `FilePicker.exe`**. All of these work, and so do the contents: the key bare,
   `key = <key>`, `api_key: <key>`, or the whole JSON blob from another tool's
   auth store:

   `commandcode_token.txt` · `commandcode_api_key.txt` · `api_key.txt`

   …or set the environment variable `FILEPICKER_COMMANDCODE_TOKEN` (or
   `COMMANDCODE_API_KEY`). On a developer machine the key in
   `~/.commandcode/auth.json` is picked up automatically. Swapping keys later
   means replacing that file — nothing is hard-coded.
3. **Turn the feature on** in `config.json`:

   ```json
   {
     "enable_ocr": true,
     "ocr_provider": "commandcode",
     "ocr_model": "deepseek/deepseek-v4.1-flash",
     "ocr_thinking": "off"
   }
   ```

   `ocr_provider` picks the gateway (and therefore which key file is read);
   `ocr_api_base` is derived from it, so the two can never disagree.

**Switch models from the tray.** Right-click the FilePicker icon →
**OCR model** → pick one. The tick shows the model in force, the title shows it
too, and the choice is saved for this person only (never pushed to the shared
config). The next download is read with the new model — no restart. Picking a
model on another provider switches the key file with it. What is on offer:

| Provider | Models |
| --- | --- |
| CommandCode (default) | DeepSeek V4.1 Flash · V4 Pro · V4 Flash Vision (exp) |
| Claude Code (signed in) | Claude Haiku |
| OpenCode Go | DeepSeek V4.1 Flash · V4 Flash · V4 Pro |

`ocr_thinking` is the speed knob (`"off"` is the default and the fastest —
see [Speed](#ocr-setup-commandcode--deepseek-v41-flash) below;
`"low"`/`"high"`/`"max"` force graded thinking, `"default"` sends nothing).
"Off" means what the *model itself* can do: DeepSeek takes
`reasoning_effort: "off"` and answers in ~4 s. GLM-5.3 Flash **cannot turn
thinking off at all** (the API refuses `off` for it): its floor is `"low"` and
the same note took ~38 s, so it is not offered — a model that cannot stop
thinking is a slow trap, not an option. It is **local-only**, like `ocr_model`, `ocr_provider` and
`ocr_api_base`: never synced from GitHub, never pushed back. `enable_ocr` is a
**local-only** flag too, because OCR needs this machine's own key.

The old OpenCode setup still works: a `config.json` that pins
`"ocr_model": "deepseek-v4.1-flash"` (or `"ocr_provider": "opencode"`) keeps
reading through OpenCode Go with `opencode_token.txt`. A value that is only an
*old default* of the app (e.g. `deepseek-v4-flash-vision-exp`) is upgraded to
the current model automatically.

The **first** file — the one whose popup opens first — is read on its own, so
the popup you are looking at gets the whole gateway and fills in fastest. The
rest of the batch is sent together the moment that read finishes (or after
20 s if it is slow), so they are still read **simultaneously** (up to 8
vision calls at once) while you work through the queue. A popup whose file
has not been sent yet reads it immediately, so the file on screen never
waits. While a read is in flight the popup shows
`OCR: reading document… (N files read together)`.

**Catalog edits are instant.** Adding a site or a client (or a 🗺 mapping)
writes to `config.json` and is pushed to GitHub straight away, and every popup
on screen — including the ones that open next in a 10-file batch — picks it up
immediately: the new site is searchable in the dropdown, selectable in the
field and offered as a target in the 🗺 Map dialog of the very popup that added
it, and a mapping made in one popup is already applied to the next file's
fields (whose OCR was read before the mapping existed). A site can only be
added once a Client is chosen — without one it would land under an empty
client name and never be found again.

**What the model reads, and what the app matches:** the model is asked to
**copy the printed values** — nothing else. The catalog is deliberately *not*
part of the prompt (it used to list every known site and client and order the
model to "output the Known Site name exactly as listed", which turned reading
one printed line into a fuzzy pick from a long list of near-duplicate names:
a note whose *Other References* said `Lodha Kharadi T-2` could come back as a
different real site, `Lodha Sital Baug`). The app resolves names itself, with
rules that are deterministic and testable: case, spacing and punctuation,
articles, one-letter variants, one extra word (a brand prefix), and a trailing
tower/wing/phase designator — `sital baug` → `Lodha Sital Baug`,
`Lodha Kharadi T-2` → `Lodha Kharadi`, `Larsen and Toubro` → `Larsen & Toubro`.
The designator is recognised in **every** spelling vendors and OCR use,
including the one where the dash comes first — `Lodha Wood-T6`,
`Lodha Wood T6`, `Lodha Wood T-6`, `Lodha Wood-T-6` are all `Lodha Wood`
(that spelling used to keep its T6), and inside brackets — `L & T (T-10)` and
`L & T (T-A)` are `L & T`. Designators are also **chained**: a tower plus a
unit type is one designator, so `Lodha Nibm-T6 Pent House` (and `Penthouse`,
`Lodha Nibm - T6 - Pent House`) is `Lodha Nibm`, not a site called
"Lodha Nibm-T6 Pent". While a bare trailing letter is still part of the
name (`Site A` is never `Site B`), `Parc-V` stays `Parc-V` and a bracket
holding a real name is left alone (`Acme Ozobe(Bellavista)`, `L & T (Retail)`).
**Floor / level words are designators too** — `(40th Floor)`, `Floor 40`,
`Level 33,34 & 37`, `33rd & 34th Floor` are dropped, so `Monte South T-A
(40th Floor)` resolves to the existing catalog site `Monte South -T-A` instead
of creating a new site (the tower itself stays part of the name).
A bracketed tower is only dropped when the value as printed matches nothing:
`Raheja Solaris (Tower-A)` and `Raheja Solaris (Tower-B)` are two different
sites, so a Tower-B note keeps its B. When several catalog sites are near-same
the **closest** one wins — fewest extra words first, then an identical name
over one that only matches because numbers are ignored, then fewest one-letter
differences — so `Lodha Wood` resolves to `LODHA - WOOD-kandivali` (the same
words) and not to `Lodha Woods Club House` (one letter *and* one word away),
whatever order the catalog happens to be in, and a catalog holding both
`Client 1` and `Client 2` answers `Client 2` with `Client 2`.
A name that matches nothing stays exactly as printed so you can review it (and
optionally *Add* it) before saving. The Serial Number is read from the
**Delivery Note No.** field (e.g. `RS/DC/26-27/6` → `6`) and, when OCR can't
read it, is back-filled from the file name (`RS-DC-26-27-6.pdf` → `6`); the
**Financial Year** comes from the same value (`RS/DC/25-26/123` → `25-26`,
falling back to the file name and then to today's year). The key never lands
in `config.json`, so it can't leak to the public repo.

A **facility** written inside a project counts as a unit designator, exactly
like a tower or a penthouse: `Lodha Palava -Fire Station` is the site `Lodha
Palava`, and a catalog entry an older build saved with that tail
(`Lodha Palava -Fire Station`, `Lodha Nibm -T6 Pent`) is resolved to its clean
name instead of pulling the value back to the long spelling. Only that
facility tail behaves this way — a site you have been filing under for years
(`Kalpataru Vivant Tower`, `Lodha Woods Club House`) keeps its name and its
folder.

**A new document at an old file name is read again.** The OCR cache is keyed by
the file *and its content identity* (size + modified time), not by the path
alone. That matters because a scanner (or a download) re-uses the same name —
`dc.pdf`, say — once the app has moved the previous file away, and a cache
keyed by path alone handed the new document the **previous** file's read: the
popup filled itself with the last file's company, client, site and materials,
with no API call at all. Now the same untouched file is still served from
cache (no wasted reads during a batch) while a new file at that path is read
afresh.

**Nothing you typed is ever overwritten — and `↻ Retry OCR` really retries.**
The popup remembers which values *it* filled. A new read replaces those (so a
wrong site or material can actually be corrected), while anything you typed,
picked or toggled by hand is left alone — the status line says which
(`OCR: done in 2.9s — kept your site`). A retry also reads **with thinking
on** rather than repeating the identical fast call, because "the first answer
was wrong" is exactly when a more careful look is wanted. If a retry fails, the
values the rejected read had filled are cleared instead of staying behind
looking like your data. The log traces each read to the field it produced:

```
[ocr] RS-DC-26-27-6.pdf: company='Ruby Steel' client='Cowtown Infotech Services Limited' site='Lodha Kharadi T-2' serial='6' goods='Aluminium Section'
[filepicker] OCR applied for RS-DC-26-27-6.pdf: site 'Lodha Kharadi T-2' -> 'Lodha Kharadi'; materials ['Aluminium']
```

**Speed (`ocr_thinking`):** a read is dominated by how long the model
*thinks* before answering — not by the upload, the image or the prompt.
Thinking mode is **on by default** on these APIs (effort `high`), and
`reasoning_effort` only *grades* it down: a delivery note that needs five
fields copied out was spending thousands of reasoning tokens on a chain of
thought first, which is where the 10-60 seconds per file went (and why reads
were so variable). OCR is transcription, not reasoning, so every read now asks
for thinking to be **off** — using the cheapest level the model actually
defines, because "off" is not portable:

1. `"reasoning_effort": "off"` — what CommandCode accepts for DeepSeek, and it
   really works: measured **1 completion token, 0 reasoning tokens, 2.1 s** for
   a trivial prompt and **3.9 s** for a full delivery note (145 tok/s);
2. `"reasoning_effort": "none"` + `{"thinking": {"type": "disabled"}}` —
   OpenCode Go's spelling of the same thing (verified live by another client,
   [opencode#27555](https://github.com/anomalyco/opencode/issues/27555));
3. `"reasoning_effort": "low"` — the fallback for DeepSeek should `off` ever be
   refused (GLM-5.3 Flash cannot stop thinking at all: the API rejects `off`
   with "only models that can turn thinking off accept it", so it was dropped);
4. nothing at all — the model's own default (the slow one).

CommandCode's accepted set is `off | low | medium | high | xhigh | max`; a
`"none"` is a **400** there (it is OpenCode's spelling), and the catalog
records each model's set so the ladder never sends a value it knows the model
rejects.

**Running on a Go plan (no Provider-API credits).** The Provider API refuses
Go-plan keys outright — *"Go plans use the Provider API with credits. Add
credits or upgrade to GOAT."* — and no thinking setting fixes a plan limit.
FilePicker recognises that refusal, switches that machine to the **CLI
transport** (`/alpha/generate`, the route the official CommandCode CLI uses)
and stays there; nothing to configure. Measured with a Go-plan key: a real
delivery note read in 4.2 s, 307 tok/s, the ~7.2k-token CLI envelope served
from cache. `OCR_CC_TRANSPORT=cli|provider|auto` forces a transport if you
ever need to pin one.

**Using a Claude subscription instead (signed-in Claude Code).** FilePicker
can also read through the Claude Code CLI itself — **no API key and no key
file**: install Claude Code, run `claude` once and sign in (the browser flow,
once per PC), then pick **Claude Haiku (Claude Code)** in the tray. The
rendered page is attached to a single `claude -p` call on your subscription.
On Windows the CLI runs with `CREATE_NO_WINDOW` so no console window is
created for it — a Ctrl+C / console close can no longer kill a read with exit
129 (which used to appear right after skipping a popup).
If the CLI is missing or logged out, the log says exactly that ("claude CLI
not found…" / "claude CLI is not signed in — run `claude` once and sign in").
Switching to it — and back to CommandCode — is one tray click, per person.

Both setup steps are scripted: run **`install_claude_code.bat`** (Windows) or
**`install_claude_code.sh`** (macOS/Linux) from the app folder. It installs
Claude Code if missing, walks the sign-in — the password is typed only on
Anthropic's page in the browser; the script asks for the account email for
reference and never sees the password — and finishes with a one-line Haiku
test read so you know the subscription path works before switching the tray.

The app walks that ladder, and — crucially — does **not** trust a `200 OK`: if
the reply still contains reasoning tokens, that rung is dropped for the rest of
the run. Any failure of a rung that carries a thinking field (4xx, 5xx, even a
connection error) drops it and tries the next one, so the ladder always ends
with exactly the request the app sent before thinking control existed: an
endpoint that refuses a field costs one extra round trip, never a broken or a
slow read. Which rung a read ended up using is in its log line
(`mode=…`). A thinking-free read that cannot produce the table is
re-read **once with thinking on** instead of returning nothing, so speed never
costs accuracy. Set `"ocr_thinking"` in `config.json` to `"low"`/`"high"`/
`"max"` to force graded thinking, or to `"default"` to send no thinking field
at all (the old `ocr_reasoning_effort` key still works). `↻ Retry OCR` always
reads with thinking on (`"low"`, or your configured level when that is
already graded), so a hard document can be re-read carefully without making
every automatic read slow. Each read logs every
stage — total, render, image size, attempts, mode, tokens and how many of them
were reasoning:

```
[ocr] RS-DC-26-27-6.pdf: read in 4.2s, render 0.2s, image 0.11MB, mode=reasoning_effort=low, 110 tokens, 117 tok/s
```

`tok/s` is the measured decode rate (first streamed token → last). It is not
the number to optimise: with thinking off, the wall clock is mostly **prefill**
— a page rendered at 1600 px is ~2 400 image tokens and that is ~3 s of
reading before the first token, whatever the decode rate. What made the old
CLI transport slow was prefill too: it injects ~7 400 tokens of scaffolding
into every call (4.6-22 s for a one-line prompt, against 2.8-3.0 s on the
Provider API), which is why OCR uses `/provider/v1/chat/completions`.

The popup shows the seconds too, counting up live while it waits
(`OCR: reading document… 12s`) and reporting the total when the fields land
(`OCR: fields filled in 3.1s — check before saving`). A read is also bounded:
45s per attempt, 100s for the whole read including retries, `Retry-After` is
honoured (capped at 15s), and an attempt that already took 20s+ is never
retried — so a stalled gateway can no longer hold a popup for minutes.

**Materials from the goods table:** the OCR transcribes the bold item
headings of the "Description of Goods" table, and **each heading selects at
most ONE material** — the most specific match in that line. A line reading
`SS Spigot` therefore selects the *fitting* (the mapped word, longer and more
specific) and **not** Stainless Steel as well; comma-, newline-, semicolon-,
pipe- or bullet-separated headings each contribute their own single material.
A new read replaces the materials the *previous* read selected (that is how a
retry fixes a wrong list); materials you picked or unticked yourself are kept,
and one you unticked is never put back. **Save is blocked until at least one
material is ticked** (a note with no match waits for you to pick one; the
filename's material code is never left empty).

## One instance — and what happens when no popup appears

FilePicker is a hidden tray app with no window of its own, so double-clicking
`FilePicker.exe` again is a natural reaction when a popup is not visible. Since
**0.6.57**:

* **Only one copy runs per Windows user.** A second launch does not start a
  second folder watcher, OCR pool or popup queue. Instead it leaves a **wake
  request** and exits: the live copy brings its open popup back to the front
  (de-minimise, lift, topmost, take the keyboard), or logs what is queued and
  shows a tray balloon saying it is already running. Both launches are in the
  log (`another FilePicker is already running (pid=…, heartbeat …)` /
  `wake request … bringing the popup to the front`).
* **A wedged copy is replaced automatically.** The live copy's UI thread
  refreshes a heartbeat in `%LOCALAPPDATA%\FilePicker\instance.lock` every
  second (also while a popup is open). If the heartbeat is stale (8 s of missing beats; ~10 s after the UI
  thread actually stopped) — the UI thread is blocked and is never going to
  show a popup — the next launch **takes over** and the stuck old process exits
  itself (`took over from an unresponsive FilePicker`). A second launch within 8 s of a healthy copy is
  treated as "show me the popup", not as a takeover.
* **Launching a newer build replaces the running older one.** The lock records
  the owner's version. Start 0.6.57 while an older 0.6.5x copy still runs and
  the new copy takes over (the old one hands over any pending popup file and
  exits) instead of being told "already running" and exiting itself. Same- or
  newer-version copies are still woken rather than duplicated. (Copies older
  than 0.6.55 do not use the lock at all — end those once in Task Manager.)
* **A takeover does not strand the file.** The stuck copy's monitor thread
  records the pending popup file(s) in `instance.handoff` just before it
  exits, and the new copy queues them on startup (`resuming 1 file(s) handed
  over by the previous copy: mkm.pdf`) — the file is still in the watch
  folder, and a fresh watcher only reacts to *new* events, so without this it
  would sit there unshown until the next scan. (Files you deliberately
  *skipped* earlier are not handed over — only the popup queue and the popup
  under construction are.)
* **A file already in the watch folder when FilePicker starts is picked up.**
  The watcher only reacts to NEW events, so a scan that landed while the app
  was closed / restarting / updating (or that a wedged copy read but could
  never show — the 2026-12-28 `mkm.pdf` stayed in the folder) used to sit
  there with no popup forever. 1.5 s after the watcher starts, FilePicker looks
  for files modified in the last **24 h** and queues them (skipping ones still
  being written, ones already queued, and files you Skipped — those are
  remembered by size+mtime in `%LOCALAPPDATA%\FilePicker\skipped.json`, so a
  restart does not re-pop them, while a NEW document written at the same
  re-used name does pop up). The log says
  `found N recent file(s) in the watch folder not yet handled — opening popup(s): …`.
* **`FilePicker.trace.log` is written independently of `FilePicker.log`.** It
  shares no lock or handler with the main log and gets its own lines for the
  popup lifecycle (`popup N start`, `constructed`, `show() waiting/returned`,
  `mapped`, `release`), the UI heartbeat, the startup scan, wake requests, a
  popup **status** line (visible / state / foreground / geometry) 8 s after a
  popup opens, and every `WATCHDOG` event. If `FilePicker.log` is ever cut
  short, locked by an editor or blocked, `FilePicker.trace.log` next to the exe
  still shows what the UI thread did. The log header names the trace file.
* **No file I/O on the popup/UI thread.** The single-instance heartbeat and
  wake-file poll run on a dedicated thread (which only refreshes the heartbeat
  while the UI thread is actually ticking); the startup scan runs in its own
  worker thread too. A slow `%LOCALAPPDATA%`, antivirus scan or disconnected
  network watch folder can no longer freeze the popup loop.
* **A broken log can no longer break the popup.** `print()` never raises to the
  caller (a locked/full log file used to make the "popup N for …" print raise
  and abort the popup before its window was created). A popup whose constructor
  or `show()` fails is put back in the queue and retried (up to 3 times) instead
  of being dropped silently.
* **Shown popups report their real OS state, and hidden ones get rescued.** 8 s
  after a popup opens the watchdog logs `popup status: … visible=… state=…
  foreground=… geometry=…` (and every 20 s after that). If a popup is still
  hidden it is rescued at the Win32 level (`ShowWindow` + topmost +
  `SwitchToThisWindow` + foreground + taskbar flash), the tray shows a balloon,
  and a popup minimised before the user ever saw it is restored (the in-banner
  "—" button still minimises it on purpose). A visible-but-not-foreground popup
  asks for the keyboard once more on the first check.
* **A stalled poll chain with files waiting is reported.** If files are in the
  queue, no popup is active, and the 50 ms poll has not ticked for >4 s, the
  watchdog logs `WATCHDOG: N file(s) waiting but the popup loop has not
  ticked for …` with the main-thread stack.
* **The tray starts off the UI thread**, so pystray/Windows-shell work (or a
  slow antivirus scan of it) can never delay `root.mainloop()` and with it
  every popup. The log says `main loop starting — popup loop armed`, then
  `popup loop running (main loop started)` on the first poll, and
  `tray icon ready in … ms`.
* **A background watchdog names a stuck UI thread.** If the UI thread stops
  ticking, if the main loop never reaches its first poll, if
  `FilePickerPopup.__init__` takes more than 8 s, or if a popup stays hidden
  after the visibility watchdog could not repair it, the log prints a
  `WATCHDOG:` line **with the main thread's stack** — so a "the log has OCR
  lines but no popup line" report now points at the blocking call instead of
  ending at the OCR result.
* Each popup logs its lifecycle (`file ready: … — queued for popup`,
  `popup N for …`, `popup build: window/form ready/preview ready/focus
  claimed`, `popup ready`, `popup mapped: … visible=… state=… geometry=…`,
  `popup N closed`). A preview failure (an odd PDF, a missing renderer, a slow
  network file) is logged and the popup still opens — the form stays usable
  without the preview pane.
* The visibility check now runs from **350 ms** after opening (five attempts),
  keeps checking for a few seconds even after a visible check, repairs a window
  that Windows calls visible while it sits entirely off-screen (a DPI/placement
  accident — the whole virtual desktop is used, so a popup on a second monitor
  is not moved), and treats a **DWM-cloaked** window (Windows reports windows on
  another *virtual desktop* as visible while the user cannot see them) as not
  visible, so the log says so instead of silently counting it as fine.
* **An OCR read can no longer be dropped by a cache race.** The popup's
  ``get()``/``finished()`` checks are separate locked reads; a result landing
  between them used to arrive as "finished with no result", so the popup said
  *OCR: could not read document* with every field empty even though the read
  had succeeded (it made an existing real-popup test intermittent). The result
  is now re-fetched in that window and applied.

To run a second copy deliberately for testing (two folders/configs on one
machine), point `FILEPICKER_INSTANCE_LOCK` and `FILEPICKER_INSTANCE_WAKE` at
different files for it.

**What to do if no popup appears:** click `FilePicker.exe` again. Within a
second the live copy re-raises its popup (or shows a tray balloon if nothing is
queued); if the live copy's UI thread is wedged, wait ~10 s and click again
and the new launch takes over and resumes any pending popup file. Either way, send
`FilePicker.log` from the last start — the new lines say exactly what happened
(and a `WATCHDOG:` line, if any, names the blocking call with its stack).
If `FilePicker.log` ends early or looks cut off, send **`FilePicker.trace.log`**
from the same folder instead — it is written independently and records the
popup's actual `visible / state / foreground / geometry` and any watchdog
stack.
Since **0.6.59** you usually do not have to send either file: the compiled app
uploads both (last 3 days, merged) to
**`logs/FilePicker.log`** in the repository within about a minute of starting,
then hourly — see
[Logs in the GitHub repo](#logs-in-the-github-repo--one-rolling-3-day-file).
After updating/restarting, any recent file still sitting in the watch folder is
offered again automatically (the startup scan above).
If the log shows `popup mapped: … visible=False` / `state='normal'` on a
Windows *virtual desktop* setup, the popup was opened on another desktop
(Windows cloaks it as "not visible"): switch back to that desktop (Win+Ctrl+←)
or launch FilePicker from the desktop you work on.
When installing a new version into a new folder, quit the old copy first
(tray → Quit, or end `FilePicker.exe`/`python.exe` in Task Manager): the
single-instance guard will otherwise let the old copy handle the launch (a
wake request) and the new copy exits.

## Logs in the GitHub repo — one rolling 3-day file

Since **0.6.59** FilePicker pushes its logs to the repository itself, so a
"no popup" report no longer needs files copied off the scanner PC. (0.6.58
added the feature, but its compiled-build check missed Nuitka's phantom
`python.exe` and never armed the push in the exe — fixed in 0.6.59.)

* **One file:** [`logs/FilePicker.log`](https://github.com/tirth0jain/filepicker/blob/main/logs/FilePicker.log)
  (raw: <https://raw.githubusercontent.com/tirth0jain/filepicker/main/logs/FilePicker.log>).
* **When:** once about **1 minute after startup**, then **every hour**.
* **What:** this copy's `FilePicker.log` **and** `FilePicker.trace.log`,
  merged in time order (main log lines look like `… INFO [filepicker] …`,
  trace lines like `… [MainThread] …`). A header at the top says when it was
  last synced and links the raw file.
* **Rolling 3 days:** every push drops lines older than 72 hours, so the file
  is always the last three days and nothing has to be deleted by hand. The
  **local** `FilePicker.log` / `FilePicker.trace.log` are **not** pruned or
  rewritten — only the upload is a 3-day window (the app's normal logging,
  including the `[logpush]` status lines, keeps appending locally).
* **In-place updates keep both logs (since 0.6.60):** `FilePicker.log` and
  `FilePicker.trace.log` are on the updater's preserve list. Before 0.6.60
  the stale-file cleanup deleted the trace file during an update (the
  0.6.58 → 0.6.59 update wiped 0.6.58's trace, so the uploaded trace began at
  the 0.6.59 start), and the main log survived only because logging held it
  open.
* **All copies merge:** the remote file and the local logs are union-merged by
  timestamp, so several PCs pushing to the same file do not overwrite each
  other. A push that loses a race (`409`, or `422` when the file was created or
  deleted between read and write) re-fetches, re-merges and retries.
  The trace log's 15-second `ui heartbeat` lines are thinned to **one per
  10 minutes** in the uploaded copy (they are most of the trace file); the
  local trace keeps every one. If three busy days exceed **8 MB**, the oldest
  lines are dropped and the header says so. Entries are **not tagged with a
  machine name** (they are verbatim log lines; each process's start lines show
  its `exe=`/`cwd=` paths): copies are expected to be in the same timezone,
  because line timestamps are local wall-clock time.
* **History:** each hourly upload is one commit on `main`; the file itself only
  ever holds 3 days, but Git keeps the commit history (each commit adds the new
  lines only, as a delta). If repository size ever matters, the log can be
  moved to a dedicated branch or its history squashed without touching the
  app/updater.
* **Requires the GitHub token** (`github_token.txt` next to the exe, or
  `FILEPICKER_GITHUB_TOKEN` / `GITHUB_TOKEN`) with **Contents: read & write**
  — the same token the catalog push uses. The token is never uploaded.
* **Turn it off:** set `"push_logs_to_github": false` in `config.json` (a
  per-machine preference, not synced from GitHub; on a shared install a
  per-person `push_logs_to_github` local setting wins) or set
  `FILEPICKER_LOG_PUSH=0` in the environment. On a shared install the default
  is off unless `"push_logs_to_github": true` is set explicitly.
* **From source:** a dev run (`python main.py`) stays off by default so tests
  and experiments cannot pollute the repo; set `FILEPICKER_LOG_PUSH=1` to push
  from source, or push once explicitly:
  `python main.py --push-logs` (prints the result). The compiled
  `FilePicker.exe --push-logs` does the same one-shot upload, but the exe has
  no console, so it prints nothing — check the commit in the repo or
  `FilePicker.trace.log`.
* **Diagnosing it:** the main log says
  `[logpush] hourly log push armed — logs/FilePicker.log (… first push in 60s …)`
  at startup, then `[logpush] pushed N log line(s) … — commit abc1234` or
  `[logpush] push failed: …` followed by `[logpush] will retry in 10 min`
  (transient failures retry every 10 minutes, not hourly). The trace log
  records `logpush:` armed and failure lines. **No `[logpush]` line at all** in
  `FilePicker.log`? Before 0.6.59 that was the compiled-build detection bug
  above — upgrade to 0.6.59. On 0.6.59 the compiled app prints either the
  armed line or `[logpush] hourly log push is off — <reason>` (and the trace
  log always records `logpush off: <reason>` when disabled). Common failures:
  no token / token lacks
  Contents write / repo not reachable from the PC (`FilePicker.log` shows the
  exact HTTP status).
* **Privacy:** the repository is **public** — anything in these logs is public
  too. That includes file names, paths the app prints at startup, the OCR
  fields it logs (`company=… client=… site=… serial=… goods=…`), a truncated
  model reply when a read returns no fields, gateway error details, and the
  file/company/client/site names in every popup line. Turn the push off on a
  machine whose logs must not be public, or ask for the repo/upload to be
  private before enabling it. GitHub's web view stops rendering very large
  files (~1 MB); the **Raw** button (or the raw link above) still shows the
  complete file.
* Log commits touch only `logs/FilePicker.log`, which `.github/workflows/build.yml`
  ignores (`paths-ignore: logs/**`): they **never** trigger a Windows build,
  a new release or an auto-update.

## Usage

**From source (dev):**

```bash
python main.py
```

**Compiled .exe:** double-click `FilePicker.exe`. It was built with
`--windows-console-mode=disable`, so **no terminal window appears** — the app
runs silently in the background (hidden main window) and pops up the metadata
dialog whenever a download completes. A **system tray icon** (📄) provides a
**Check for updates** action (manual update trigger) and a **Quit** option.

**One-shot log upload:** `python main.py --push-logs` (or
`FilePicker.exe --push-logs`) merges/prunes the rolling 3-day log and pushes it
once, without starting the GUI — handy to send the current logs without
waiting for the hourly upload. From source it prints the result; the compiled
exe has no console, so check the repo/trace log instead.

**First-run setup:** on the very first launch the app shows a one-time dialog
asking for your **watch folder** (where downloads land) and **root folder**
(where files get organised), pre-filled with the defaults from `config.json`
so you can just press **Save & Start** to accept them (or Browse to change).

**Auto-start at Windows login:** the app **registers itself at every launch**
and repairs a missing or stale entry — two independent mechanisms, because on
a real machine one of them is always unavailable for some reason:

- the per-user **Run key**
  (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`) — written with
  `winreg`, so it needs no PowerShell, no COM and no child process. This is the
  primary one;
- the classic **Startup-folder shortcut** (`shell:startup`), which you can see
  and delete yourself.

A mechanism only counts when it points at the *currently running* app and that
file still exists, so an update that replaces the .exe can never leave a
startup entry pointing at a dead path. The entry always names
**`FilePicker.exe` itself**: in a compiled build `sys.executable` is *not* the
app — Nuitka reports `<install folder>\python.exe`, a file the release does not
contain — and registering that phantom path is exactly how auto-start ended up
doing nothing at login while the log still claimed an entry was present. The
target is resolved the same way the updater resolves it, nothing is ever
registered for a file that is not there, and both writes are read back before
they are reported as installed. Windows' own **Task Manager → Startup apps**
switch is honoured too: if that entry is switched off, the log says so
(`switched OFF in Task Manager -> Startup apps`) and tells you to turn it back
on there — the app never flips it behind your back. If registration fails, the
log says so explicitly, with the reason (`[filepicker] auto-start FAILED …`)
instead of failing silently. Control it from the tray (**Auto-start at login:
On/Off**) or:

- Disable auto-start: set `"auto_start": false` in `config.json` (or use the tray).
- Manual control: `FilePicker.exe --install-startup` / `FilePicker.exe --remove-startup`
  / `FilePicker.exe --check-startup`.
- Manual alternative: press `Win+R`, type `shell:startup`, and drop a shortcut
  to `FilePicker.exe` in the folder that opens.

At login the app also **waits for the watch folder** (usually a mapped network
drive like `Z:\Unsorted`) to become available: Windows starts auto-start
programs *before* it reconnects mapped drives, so it retries for up to 30
minutes and starts watching the moment the drive appears — instead of crashing
at startup and looking like "auto-start doesn't work".

## Uninstalling

FilePicker is **portable** — there is no installer. It keeps everything in its
own folder; the only thing it writes elsewhere is the per-user Run key entry
(and the Startup shortcut) it registers so it can start with Windows, both
removable from the tray or with `--remove-startup`. To remove it completely:

1. **Remove it from startup** (so it stops launching at login):
   `FilePicker.exe --remove-startup`
   (or press `Win+R`, type `shell:startup`, and delete the `FilePicker.lnk` shortcut).
2. **Stop it if it's running** — close it from Task Manager.
3. **Delete the app folder** — the `.exe` and everything next to it
   (`config.json`, `installed_version.txt`, `last_update.txt` if present).
4. **Optionally delete the organised data** — the `root_directory` you set in
   `config.json` (e.g. `D:/Company_Data`) contains all the copied/organised
   files. Delete it only if you don't want to keep them.

That's it — no registry keys, no services, no leftover system entries.

## Updating the version number

The version lives in **one place**: `version.py` (`VERSION = "0.1.2"`). Every
window title, the update popup, the Nuitka binary metadata, the release tag and
the updater all read it from there. To bump the version:

1. Edit `version.py` → change `VERSION = "0.1.2"` to the new value (e.g. `"0.1.3"`).
2. Commit + push. CI builds a release tagged `v0.1.3-<sha>` automatically, and
   installed copies auto-update to it.

No other file needs changing — the rest all import `VERSION`.

## Filename rules

- **Financial Year (FY)** — the year the *document* belongs to, read from its
  **Delivery Note No.** (`RS/DC/25-26/123` → `25-26`) and editable in the
  popup. When the read has no year pair, the file name (`RS-DC-25-26-7.pdf`)
  is used, and only then today's Indian fiscal year (Apr 1 – Mar 31: month ≥
  April → `YY-(YY+1)`, e.g. Aug 2026 → `26-27`; month < April → `(YY-1)-YY`,
  e.g. Feb 2026 → `25-26`). A value that is not a consecutive year pair is
  ignored, so a typo can never reach a filename.
- **Material shortcodes** — multiple materials joined with `+`, e.g. `A+C`.
- **Status** — `Received` when *Received Copy* is checked, else `Submitted`.
- **Sanitisation** — illegal Windows characters `\ / : * ? " < > |` are removed,
  and trailing dots/spaces are stripped.

## Building a standalone app (no Python needed on target)

Compile with **Nuitka** into a **standalone folder** (not a packed onefile) and
zip it:

```bash
pip install -r requirements.txt
pip install nuitka
python build.py        # or run build.bat
```

This produces `dist/FilePicker-<version>-win64.zip` — a folder containing
`FilePicker.exe` + bundled libraries, with Python embedded, so target machines
need no Python installation. To install: extract the zip and run
`FilePicker.exe`.

### Why standalone (a folder) instead of onefile?

Nuitka's `--onefile` build is a packed, self-extracting bootstrap that unpacks
to a temp folder at runtime and runs from there. That behavior matches a common
malware-dropper signature, so heuristic antivirus engines (Windows Defender,
VirusTotal) frequently flag it as a **false positive**. A **standalone folder**
has no self-extractor, which removes that main heuristic trigger and greatly
reduces false positives. The auto-updater downloads the new zip, extracts it,
swaps the app folder, and relaunches — the same experience, minus the AV noise.

### Windows SmartScreen / Defender

- On the **first** run of a browser-downloaded exe, SmartScreen may warn
  ("unknown publisher") because it's unsigned. Click **More info → Run anyway**.
- **Auto-updates** are downloaded by the app itself (not a browser), so they
  don't carry the download "Mark of the Web" tag and generally don't re-trigger
  the warning.
- The standalone build is the free mitigation for the Defender false positive.
  For the definitive fix, code-sign the binary (OV/EV certificate).

## Auto-update via GitHub Releases

- The app checks **GitHub Releases** for a newer binary at startup and every
  5 minutes (`updater.py`). The repository is `tirth0jain/filepicker`.
- Each release is tagged `v<version>-<commit-sha>`; the app stores the tag it
  is running in `installed_version.txt` next to the binary, so every new commit
  triggers an update.
- **Safe update timing:** the new binary is downloaded as soon as an update is
  detected, but the swap is **deferred until the app is fully idle** — it waits
  for any open popup, queued file, or in-progress organise operation to finish
  before replacing the running exe and relaunching. No work is ever interrupted.
- On update: the new `.exe` is swapped in (running binary renamed to `.old`),
  and the app relaunches.
- **Leftover cleanup:** files locked by the still-running process are renamed
  to `.old`, and the freshly launched process removes all `.old` files at
  first startup (`resume_pending_update`) — leftovers never accumulate, even
  if a swap is interrupted.
- **A leftover `.old` can never block an update:** the running exe is moved
  aside with `os.replace` (which overwrites a stale `FilePicker.exe.old`
  atomically) and, when that leftover is locked by something else (antivirus,
  a dying process), the swap falls back to a free name
  (`FilePicker.exe.old2`, …) instead of failing. Older builds reported
  `WinError 183: Cannot create a file when that file already exists` here and
  stayed on their old version forever.
- **After an update, a popup appears** telling you what version it was updated
  from and to (e.g. `v0.1.2-aaa -> v0.1.2-bbb`).
- The current version is shown in the title bar of every window
  (e.g. `FilePicker v0.1.2 — New Download`).

## CI: auto-compile on every commit

`.github/workflows/build.yml` builds the app with Nuitka on every push to
`main` and uploads the `.exe` to GitHub Releases, so a fresh binary is always
available and the updater picks it up automatically.

Pushes that only change `logs/FilePicker.log` (the hourly log upload, see
[Logs in the GitHub repo](#logs-in-the-github-repo--one-rolling-3-day-file))
are excluded via `paths-ignore`, so they never compile or release a new
binary.

## Project layout

```
filepicker/
├── main.py          # entry point & controller
├── instance.py      # single-instance lock, heartbeat, wake request & takeover
├── skipmemory.py    # remembers Skipped files so the startup scan won't re-pop them
├── trace_log.py     # independent popup/UI trace log (survives a broken FilePicker.log)
├── logpush.py       # hourly upload of the rolling 3-day log to logs/FilePicker.log
├── config.py        # ConfigManager (load/save config.json)
├── watcher.py       # watchdog-based folder watcher + lock debounce
├── popup.py         # customtkinter metadata popup
├── ocr.py           # OCR auto-fill (CommandCode DeepSeek V4.1 Flash)
├── winfocus.py      # Windows foreground/focus claim for popups & dialogs
├── viewer.py        # lightweight PDF / image / Excel preview window
├── filename.py      # filename formatting & collision resolution
├── organizer.py     # directory routing & file distribution
├── updater.py       # GitHub Releases auto-update (check + atomic swap)
├── tray.py          # system tray icon + auto-start / updates / Quit menu
├── startup.py       # Windows auto-start (Run key + Startup shortcut)
├── setup.py         # one-time first-run setup dialog (watch/root folders)
├── version.py       # app version
├── build.py         # Nuitka build script
├── build.bat        # Windows build shortcut
├── config.json      # persistent configuration
├── requirements.txt
├── logs/FilePicker.log            # uploaded rolling 3-day log (updated hourly by the app)
└── .github/workflows/build.yml   # CI: build + release on every commit
```
