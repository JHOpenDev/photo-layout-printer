# Photo Layout & Print Studio

[中文](README.md) | **English**

A local one-click photo layout & printing studio for macOS: **auto-fit two 4-inch photos on one 4×6" sheet**, plus A4 layouts, single full-bleed prints, ID-photo layouts and more, with automatic photo-paper handling for HP printers and a print queue manager. Vanilla HTML/JS + Python standard library only — **zero third-party dependencies**.

![Screenshot](docs/screenshot.png)

## Features

- **Two print modes**
  - **Layout sheets**: multiple cells per page, cell sizing selectable among "fill the page (minimal white borders) / 2/3 of the page / standard photo-print sizes"
  - **Single 4×6"**: one borderless full-bleed photo per sheet; landscape photos are auto-rotated within the page to work around an HP firmware defect that renders only half of a landscape page
- **Smart layout engine**
  - Cell orientation follows each photo's orientation; "auto-rotate" tries both upright and 90°-rotated and picks whichever prints larger
  - Photos fill cells in order with automatic pagination, one copy per photo
  - Adjustable: paper size (4×6"/5"/7"/A4/A6/custom), cell count, spacing, margins, bleed, crop marks
- **Print settings auto-linkage**: choosing photo paper automatically carries the right size + photographic media type + photo quality; choosing A4 switches to A4 size + plain media type
- **Print queue management**: see pending jobs (filename, sequence, printing/queued, elapsed), cancel one or all; a queue that macOS put on hold is resumed automatically, and a job stuck in "printing" past its time limit is cancelled so later jobs are not blocked forever
- **Three output paths**: print directly / download a PDF with exact physical dimensions / open a preview for manual printing
- **File integrity checks**: rejects truncated JPEG/PNG transfers (prevents white ghosting on prints)

## Quick start

```bash
# macOS ships Python 3 — nothing else to install
git clone https://github.com/JHOpenDev/photo-layout-printer.git
cd photo-layout-printer
python3 server.py          # or double-click 启动.command (opens the page, closing the window stops it)
```

Open <http://127.0.0.1:8791> in your browser and drag photos into the left-hand list.

## Printing notes

- Load the matching paper in the printer; leave "paper size / media type" on "auto" (it follows your paper choice automatically)
- For borderless: pick `4x6.Fullbleed` as the paper size (provided by the HP driver)
- Job progress percentages are unavailable due to macOS CUPS limitations; the queue panel shows "printing · elapsed time" instead

## Printing from your phone

On the same WiFi, open `http://<computer-ip>:8791/m` (e.g. `http://192.168.1.198:8791/m`):

- Minimal flow: pick photos → preview → print, **4×6" only**, one full-bleed photo per sheet, no other options
- Landscape photos auto-rotate so the print comes out landscape 4×6"
- Capture time and GPS place names are read automatically (Chinese place names via OpenStreetMap reverse geocoding) and stamped on the bottom-right corner
- The independent `/m4` page places two 4-inch photos on one 4×6" sheet. When both photos were taken on the same day at the same place, only the second carries the date/place stamp; otherwise both are stamped
- **Duplicate-print guard**: printed photos are registered locally by content hash; re-printing is intercepted with a warning, and thumbnails carry a "printed" badge. To reprint after a paper jam, use "Reset current photos" in the 「📋 Jobs」 panel to reset only the photos currently added, leaving all other history intact; a separate "Reset all records" remains available. Jobs that never came out (cancelled, aborted or timed out) are released automatically, so those photos can be printed again without resetting

## Layout

```
├── index.html      # Layout UI + layout engine + PDF generation (pure JS, pages in exact physical sizes)
├── mobile.html     # Mobile version: 4×6" only, one full-bleed photo per sheet + duplicate-print guard
├── server.py       # Local service: queue query/cancel, lp direct printing (stdlib only)
├── 启动.command     # Double-click launcher (closing the window stops it)
└── 使用说明.md      # Detailed usage docs
```

## Technical notes

- PDFs are generated in pure front-end JS (a custom writer); page MediaBoxes use exact physical dimensions (e.g. 102×152 mm), images are resampled to 300 DPI and embedded as DCTDecode
- Printing goes through CUPS: `lp` submits (job title carries the filename), `lpstat` queries the queue, `cancel` cancels; print options are auto-probed via `lpoptions`
- Everything runs locally; photos are never uploaded to any server

## License

[MIT](LICENSE)
