# orpheusdl-deezer
[OrpheusDL](https://github.com/yarrm80s/orpheusdl) module for downloading music from [Deezer](https://www.deezer.com/)

# Getting started
## Prerequisites
- [OrpheusDL](https://github.com/yarrm80s/orpheusdl), duh

## Installation
- Clone the repository from your ```orpheusdl``` directory:\
```git clone https://github.com/uhwot/orpheusdl-deezer modules/deezer```
- Update ```config/settings.json``` with Deezer settings:\
```python orpheus.py```

# Configuration
## Global
```download_quality```:
| Value      | Format |
| ---------- | ------ |
| "hifi"     | FLAC up to 24-bit 192kHz, falling back to 16-bit 44.1kHz FLAC |
| "lossless" | 16-bit 44.1kHz FLAC |
| "high"     | MP3 320kbps |
| "medium"   | MP3 320kbps |
| "low"      | MP3 128kbps |
| "minimum"  | MP3 128kbps |

```main_resolution```:\
Maxes out at 3000px\
If original cover size is smaller than the one specified, falls back to 1200px

## Deezer
| Setting         | Description                                         |
| --------------- | --------------------------------------------------- |
| `client_id`     | Client ID used for login                            |
| `client_secret` | Client secret used for login                        |
| `bf_secret`     | Constant for deriving key used for track decryption |
| `email`         | Account email                                       |
| `password`      | Account password                                    |
| `quality_format` | Album `{quality}` folder label, default `{bit_depth}B-{sample_rate}kHz` |

Note on lossless downloads:
Track specs (bit depth and sample rate) are read from the stream header of the first probed track of each album.
Deezer HiFi reaches up to 24-bit 192kHz; most albums are 24-bit 96kHz or 16-bit 44.1kHz.
On albums mixing different masters, the per-track console display and the `{quality}` album folder label show that first track's specs. Use a tool like ffprobe to check each file.

# Credits
This fork is based on [bascurtiz/orpheusdl-deezer](https://github.com/bascurtiz/orpheusdl-deezer). HiFi / 24-bit support is ported from [uhwot/orpheusdl-deezer](https://github.com/uhwot/orpheusdl-deezer).

Upstream contributors:
- [uhwot](https://github.com/uhwot) — original module
- [DJDoubleD](https://github.com/DJDoubleD) — Deezer login fix
- [m4t7w](https://github.com/m4t7w) — HiFi `FLAC_24` support, stream probing, and album quality labels

Fork contributors:
- [bascurtiz](https://github.com/bascurtiz) — GUI, public API, and download-flow changes kept in this copy
