# CS2 Sticker Downloader

![CS2 stickers](assets/banner.png)

Downloads every CS2 sticker as a PNG, sorted into folders by tournament and capsule. Run it again later and it only grabs new ones.

Needs Python 3.8 or newer. Nothing else to install.

## Commands

Download every sticker:

```
python cs2_stickers_downloader.py
```

Download only stickers that match some words:

```
python cs2_stickers_downloader.py s1mple
python cs2_stickers_downloader.py cologne 2026 gold
```

See what matches without downloading:

```
python cs2_stickers_downloader.py --list katowice
```

Save somewhere else (default is the current folder):

```
python cs2_stickers_downloader.py -o D:\CS2
```

Change how many files download at once (default 16):

```
python cs2_stickers_downloader.py -j 8
```

Get the raw game files from the image tracker repo instead (only about 1,600 files, not the full set but you do get some unreleased stickers):

```
python cs2_stickers_downloader.py --raw
```

Show help:

```
python cs2_stickers_downloader.py --help
```

Run the tests:

```
pip install pytest
pytest -q
```

## Notes

- Files go into `cs2_stickers_api/` (or `cs2_stickers/` with `--raw`).
- Ctrl+C is safe. Run it again to pick up where it stopped.
- On macOS, if you get `certificate verify failed`, run `Install Certificates.command` from your Python folder.

## Credits

Sticker data from [ByMykel/CSGO-API](https://github.com/ByMykel/CSGO-API) and [ByMykel/counter-strike-image-tracker](https://github.com/ByMykel/counter-strike-image-tracker). Sticker art belongs to Valve and the teams and players.
