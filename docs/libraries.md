[← Back to README](../README.md)

# Libraries

Metascan can keep several separate media libraries, for example one for
photos and one for generated work. Each library has its own media folder,
database, ratings, categories, folders, thumbnails, similarity index, taste
scorer and writer adapters. Everything else is shared: models, the
llama-server binary, vocabularies, templates, prompt guides, caption lists,
workflows and the prompt YAML files.

## Switching, adding, renaming and removing

The library picker sits at the left of the toolbar on the main screen. It
shows the open library's name.

- **Switch:** open the picker and choose a library. The server closes the
  open library, opens the one you chose, and the page reloads. A switch
  waits until running work finishes: a scan, an index build, writer
  training, ComfyUI jobs, T2I batches, storyboards, upscales, a scorecard,
  a library data import, or a move of the upscale originals. Import
  polling, hygiene, tagging and hindsight briefs stop, then pick up again
  when you come back to that library.
- **New library…:** enter a unique name. A name is used as a folder name,
  so it can't contain `< > : " / \ | ? *`, can't end with a dot, and can be
  up to 64 characters. A new library starts from the global settings, with
  no folders. Choose its Library Folder in Configuration → Directories.
- **Manage libraries…:** rename or open any library, and remove any
  library except the one that is open. Renaming the open library closes and
  reopens it.
- **Remove:** after you confirm, this deletes the library's data folder.
  That means its ratings, categories, folders, thumbnails, similarity index,
  taste and training data. It never deletes your media. Inside the data
  folder, anything that holds media is kept: upscale originals (`_original`),
  upscale candidates, generated output (`storyboards`), and any folder the
  library scans or writes output to. You can't remove the last library.

The phone layout has no library picker. It shows the library that is open
on the server.

## Where libraries live

| OS | Libraries folder |
|----|------------------|
| Windows | `%LOCALAPPDATA%\Metascan\libraries\<Library Name>\` |
| macOS | `~/Library/Application Support/Metascan/libraries/<Library Name>/` |
| Linux | `$XDG_DATA_HOME/Metascan/libraries/<Library Name>/` (default `~/.local/share/...`) |

To use another folder, set the `METASCAN_HOME` environment variable. The
registry (`libraries.json`, which lists every library and the open one)
sits beside the `libraries` folder.

Each library folder (`$METASCAN_LIBRARY_HOME`) holds `config.json`,
`metascan.db`, `thumbnails/`, `archive/`, `similarity/` (the FAISS index),
`taste/`, `training/`, `models/vlm/adapters/` (its writer adapters) and its
background state. The shared data stays in `./data` in a source checkout.

## Settings

The global `config.json` holds the defaults. A library's own `config.json`
starts as a copy of it and overrides it key by key. Settings you save in
Configuration go to the open library's `config.json`.

These keys are read from the library's own file only, never from the
global one:

- `library_root` and `directories`: what the library scans.
- `watch_directories`: whether Import watches the library.
- `upscale.original_root` and `upscale.staging_root`: where upscale
  originals and candidates are kept.

A new library also drops `comfy.output_root`, so its generated output goes
to its own `storyboards` folder.

## Upgrading from a single library

On its first start, a build with libraries creates the library **Default**.
It moves the library files from `./data` into it: the database and its
backups, thumbnails, archive, similarity index, taste models and runs,
training runs, writer adapters, and the full-clean state. Nothing is copied,
so no extra disk space is needed when `./data` and the libraries folder are
on the same drive. You can rename Default later.

Media folders stay where they are, because the database names their files
by absolute path. These are the upscale originals, the upscale candidates
and `data/storyboards`. The Default library's `config.json` points at them
with absolute paths.

If the first start is interrupted, the next start finishes the move.
Anything already moved is left in place.

Rules for the code: [CLAUDE.md](../CLAUDE.md) ("Multiple libraries").
