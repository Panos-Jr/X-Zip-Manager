# X-Zip Manager

A desktop app for Xbox 360 homebrew. It walks you through Bad Update setup, extracts your game backups (ISO, ZIP, RAR, 7Z) with extract-xiso, and copies them to a FAT32 USB drive laid out for Aurora.

<img width="1364" height="733" alt="image" src="https://github.com/user-attachments/assets/77138732-fb62-40ba-a24b-d4c33b84ff57" />


## Features

- **Library**: scans your Games folder (at any depth) and recognises:
  - disc images
  - extracted games (with `default.xex` or `default.xbe`)
  - Title ID folders (Games on Demand, title updates, DLC)
  - archives, including multi-part sets
- **Reads names from the files themselves**: Title IDs come from `default.xex`, game names from Games on Demand packages, and disc numbers from multi-disc games. You don't need a `titleids.json` for most items.
- **Safe ISO extraction** (based on xzip.py):
  - lists the disc first and checks that every path will fit before writing anything
  - shows live progress, and you can cancel at any time
  - extracts into a temporary folder, so a failed or cancelled run never leaves a half-extracted game and never deletes an earlier extraction
- **Archive extraction**: zip is built in; 7-Zip or UnRAR handles RAR and 7Z. It detects password-protected and incomplete multi-part archives, and removes a single wrapper folder so you don't get `Games/Foo/Foo`.
- **Copying to USB**:
  - checks each file against the 4 GB FAT32 limit
  - writes files under a temporary name and only renames them once complete
  - can resume: files already on the drive are skipped
  - shows whether each game is already on the drive
- **Automation**:
  - extract everything pending in one go
  - extract and copy to the drive in one step
  - watch the Games folder and extract new files automatically
  - optionally delete the ISO or archive afterwards
  - detect USB drives as they're plugged in and optionally eject when done
- **Downloads**: links to Archive.org's Xbox 360 collection, a site search built on the bundled `game_parse` module, and setup for Free Download Manager (FDM) with its browser extensions.
- **Console setup guide**: step-by-step Bad Update preparation, including copying `$SystemUpdate` and the exploit files to USB.
- **Aurora guide**: where X-Zip puts things on the drive and which scan paths to add.
- **Activity view**: a job queue with speed and time remaining, plus a full log.

## Requirements

- Windows 10 or 11 (the core runs elsewhere, but drive detection, ejecting and the right-click tools are Windows-only)
- Python 3.10+
- `exiso.exe` (extract-xiso) next to the app, needed for `.iso` files
- 7-Zip (`7z.exe`) or `UnRAR.exe`, installed or next to the app, needed for `.rar` and `.7z` files

```bash
pip install customtkinter
pip install send2trash                                   # optional: deletions go to the Recycle Bin
pip install "httpx[http2]" lxml beautifulsoup4 seleniumbase   # optional: Downloads → Site search
```

## Getting started

1. Put `exiso.exe` next to `xzip_manager.py`. If you're running the Console setup, put the `$SystemUpdate` and `exploit` folders there too.
2. Run the app:
   ```bash
   python xzip_manager.py
   ```
3. On first launch, the **Console setup** guide opens. You can skip it and reopen it from the sidebar at any time.
4. Add your game backups to the `Games` folder, either with **Library › Add files…** or by copying them in.
5. Extract them: double-click an item, or use **Extract all pending**.
6. Tick the games you want (☐ column or Space), pick your USB drive and press **Copy to drive**.

## Folder layout

Next to the app:

```
X-Zip Manager/
├── xzip_manager.py
├── game_parse.py          # used by Downloads › Site search
├── sites.json             # sites searched by game_parse
├── exiso.exe
├── 7z.exe                 # optional, if 7-Zip isn't installed
├── 7z.dll                 # optional, if 7-Zip isn't installed
├── titleids.json          # optional extra Title ID names
├── xzip_manager.json          # settings file generated automatically
├── $SystemUpdate/         # optional, for Console setup
├── exploit/               # optional, for Console setup
└── Games/                 # your library (location can be changed in Settings)
```

On the USB drive:

| Item | Copied to | Aurora scan depth |
|---|---|---|
| Extracted games | `Usb0:\Games\<name>\` | 2 |
| Title ID folders (GoD, TUs, DLC) | `Usb0:\Content\0000000000000000\<Title ID>\` | 3 |

You can rename the games folder on the drive in Settings.

## Pages

| Page | What it does |
|---|---|
| **Library** | Browse, search and filter your games; extract them; copy them to a drive |
| **Downloads** | Archive.org collection links, site search (`game_parse` + `sites.json`), FDM setup and browser extensions |
| **Activity** | Job queue, cancel, and a log you can copy |
| **Console setup** | Bad Update preparation in 8 steps |
| **Aurora guide** | Scan paths and drive tips |
| **Settings** | Folders, tool paths, extraction options and automation |

## Settings

| Option | Default | Notes |
|---|---|---|
| Skip `$SystemUpdate` folders | On | Games don't need the console update included on the disc |
| Shorten long folder names automatically | On | exiso can't write paths over 260 characters |
| Extract ISOs found inside archives | On | Chains archive → ISO extraction |
| Remove single wrapper folders from archives | On | Avoids `Games/Foo/Foo` |
| Delete ISO or archive after extraction | Off | Uses the Recycle Bin if `send2trash` is installed |
| Watch the Games folder | On | Rescans automatically when files change |
| Automatically extract new ISOs and archives | Off | Waits until a file has stopped changing for 20 seconds, so downloads in progress are left alone |
| Safely eject the drive when copying finishes | Off | Windows only |

Settings are saved to `xzip_manager.json` next to the app.

## Keyboard shortcuts

| Key | Action |
|---|---|
| Space | Tick or untick the selected games |
| Enter / double-click | Extract, or open if already extracted |
| Delete | Delete the selected items |
| Ctrl+F | Search |
| F5 | Rescan |

## Troubleshooting

- **"exiso.exe was not found"**: put `exiso.exe` next to the app, or choose it in Settings.
- **"Paths would be too long"**: turn on *Shorten long folder names automatically*, or move the Games folder closer to the root of the drive (e.g. `D:\Games`).
- **A game is skipped because a file is over 4 GB**: FAT32, the only USB format the Xbox 360 reads, can't store files over 4 GB. Convert the game to Games on Demand format instead.
- **The drive shows as NTFS or exFAT**: format it on the console (Settings › System › Storage). This is also the most reliable way to format drives larger than 32 GB.
- **An archive fails with a password or missing-volume error**: extract it manually with the password, or wait until every part has finished downloading.

## Building an executable

Use a PyInstaller `--onedir` build, not `--onefile`, so `exiso.exe` and the other files can sit next to the executable:

```bash
pyinstaller --onedir --windowed --name "X-Zip Manager" --icon xzip.ico xzip_manager.py
```

Then copy `exiso.exe`, `sites.json` and any optional folders into the output folder.

## Credits

- [extract-xiso](https://github.com/XboxDev/extract-xiso), the XboxDev project that does the actual ISO extraction
- Bad Update, XeUnshackle and Aurora, by their respective authors
- [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) for the interface

## Disclaimer

X-Zip Manager isn't affiliated with Microsoft or Xbox. Only download, extract and play games you have the right to use; the Downloads page doesn't change that. Don't connect to Xbox Live while using Bad Update. Modifying your console is at your own risk.
#   X - Z i p - M a n a g e r 
 
 
