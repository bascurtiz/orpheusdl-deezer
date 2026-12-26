import ast
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# dzapi imports Orpheus helpers that are not part of this module repo.
utils = types.ModuleType('utils')
utils_utils = types.ModuleType('utils.utils')
utils_utils.tqdm = lambda *a, **k: None
utils_utils.create_requests_session = lambda: None
sys.modules.setdefault('utils', utils)
sys.modules.setdefault('utils.utils', utils_utils)

from dzapi import parse_flac_streaminfo  # noqa: E402


def pick_format(requested, track, available):
    premium_formats = ['FLAC_24', 'FLAC', 'MP3_320']
    formats_to_check = list(premium_formats)
    if requested in formats_to_check:
        while formats_to_check and formats_to_check[0] != requested:
            formats_to_check.pop(0)
    else:
        formats_to_check = [requested]
    chosen = None
    for fmt in formats_to_check:
        if str(track.get(f'FILESIZE_{fmt}', '0')) != '0':
            chosen = fmt
            break
    if chosen is None:
        chosen = 'MP3_128'
    error = None if chosen in available else 'Format not available by your subscription'
    return chosen, error


def flac_header(sample_rate, bit_depth, total_samples, channels=2):
    packed = (
        (sample_rate << 44)
        | ((channels - 1) << 41)
        | ((bit_depth - 1) << 36)
        | total_samples
    )
    return b'fLaC' + bytes(14) + packed.to_bytes(8, 'big')


class HiFiFlac24Tests(unittest.TestCase):
    def test_streaminfo_reads_24bit_96khz(self):
        specs = parse_flac_streaminfo(flac_header(96000, 24, 96000 * 201))
        self.assertEqual(specs['sample_rate'], 96000)
        self.assertEqual(specs['bit_depth'], 24)
        self.assertEqual(specs['total_samples'], 96000 * 201)

    def test_streaminfo_reads_16bit_44100(self):
        specs = parse_flac_streaminfo(flac_header(44100, 16, 44100 * 180))
        self.assertEqual(specs['sample_rate'], 44100)
        self.assertEqual(specs['bit_depth'], 16)

    def test_streaminfo_rejects_non_flac(self):
        self.assertIsNone(parse_flac_streaminfo(b'ID3' + bytes(30)))

    def test_hifi_falls_back_when_flac24_missing(self):
        track = {
            'FILESIZE_FLAC_24': 0,
            'FILESIZE_FLAC': '25000000',
            'FILESIZE_MP3_320': '8000000',
        }
        chosen, error = pick_format('FLAC_24', track, ['MP3_128', 'MP3_320', 'FLAC', 'FLAC_24'])
        self.assertEqual(chosen, 'FLAC')
        self.assertIsNone(error)

    def test_hifi_keeps_flac24_when_present_as_int(self):
        track = {
            'FILESIZE_FLAC_24': 41234567,
            'FILESIZE_FLAC': '25000000',
            'FILESIZE_MP3_320': '8000000',
        }
        chosen, error = pick_format('FLAC_24', track, ['MP3_128', 'MP3_320', 'FLAC', 'FLAC_24'])
        self.assertEqual(chosen, 'FLAC_24')
        self.assertIsNone(error)

    def test_lossless_does_not_upgrade_to_flac24(self):
        track = {
            'FILESIZE_FLAC_24': 41234567,
            'FILESIZE_FLAC': '25000000',
            'FILESIZE_MP3_320': '8000000',
        }
        chosen, error = pick_format('FLAC', track, ['MP3_128', 'MP3_320', 'FLAC', 'FLAC_24'])
        self.assertEqual(chosen, 'FLAC')
        self.assertIsNone(error)

    def test_source_maps_hifi_and_credits_upstream(self):
        interface = (ROOT / 'interface.py').read_text()
        dzapi = (ROOT / 'dzapi.py').read_text()
        readme = (ROOT / 'README.md').read_text()
        self.assertIn("QualityEnum.HIFI: 'FLAC_24'", interface)
        self.assertIn("self.available_formats.append('FLAC_24')", dzapi)
        self.assertIn('def parse_flac_streaminfo', dzapi)
        self.assertIn('def probe_flac_specs', dzapi)
        self.assertIn('https://github.com/uhwot', readme)
        self.assertIn('https://github.com/DJDoubleD', readme)
        self.assertIn('https://github.com/m4t7w', readme)
        ast.parse(interface)
        ast.parse(dzapi)


if __name__ == '__main__':
    unittest.main()
