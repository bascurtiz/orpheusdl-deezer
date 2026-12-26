import concurrent.futures
import logging
import re
from enum import Enum
from urllib.parse import urlparse
from requests import get
from requests.exceptions import RequestException
from utils.models import *
from utils.utils import create_temp_filename
from .dzapi import DeezerAPI, APIError


module_information = ModuleInformation(
    service_name = 'Deezer',
    module_supported_modes = ModuleModes.download | ModuleModes.lyrics | ModuleModes.covers | ModuleModes.credits,
    global_settings = {'client_id': '447462', 'client_secret': 'a83bf7f38ad2f137e444727cfc3775cf', 'bf_secret': 'g4el58wc0zvf9na1', 'quality_format': '{bit_depth}B-{sample_rate}kHz'},
    session_settings = {'email': '', 'password': '', 'arl': '', 'use_arl': 'false'},
    session_storage_variables = ['arl'],
    netlocation_constant = ['deezer', 'dzr'],
    url_decoding = ManualEnum.manual,
    test_url = 'https://www.deezer.com/track/3135556',
)

class ImageType(Enum):
    cover = auto(),
    artist = auto(),
    playlist = auto(),
    user = auto(),
    misc = auto(),
    talk = auto()

class ModuleInterface:
    def __init__(self, module_controller: ModuleController):
        self.settings = module_controller.module_settings
        self.exception = module_controller.module_error
        self.tsc = module_controller.temporary_settings_controller
        self.default_cover = module_controller.orpheus_options.default_cover_options
        self.disable_subscription_check = module_controller.orpheus_options.disable_subscription_check
        if self.default_cover.file_type is ImageFileTypeEnum.webp:
            self.default_cover.file_type = ImageFileTypeEnum.jpg

        self.session = DeezerAPI(
            self.exception,
            self.settings.get('client_id', '447462'),
            self.settings.get('client_secret', 'a83bf7f38ad2f137e444727cfc3775cf'),
            self.settings.get('bf_secret', '')
        )
        arl = module_controller.temporary_settings_controller.read('arl') or (self.settings.get('arl') or '').strip()
        if arl:
            try:
                self.session.login_via_arl(arl)
                self.tsc.set('arl', arl)
            except self.exception:
                em = (self.settings.get('email') or '').strip()
                pw = (self.settings.get('password') or '').strip()
                if em and pw:
                    self.login(em, pw)
                else:
                    raise

        self.quality_parse = {
            QualityEnum.MINIMUM: 'MP3_128',
            QualityEnum.LOW: 'MP3_128',
            QualityEnum.MEDIUM: 'MP3_320',
            QualityEnum.HIGH: 'MP3_320',
            QualityEnum.LOSSLESS: 'FLAC',
            QualityEnum.HIFI: 'FLAC_24',
            QualityEnum.ATMOS: 'FLAC_24'
        }
        self.format = self.quality_parse[module_controller.orpheus_options.quality_tier]
        self.quality_format = self.settings.get('quality_format', '')
        self._probe_cache = {}
        self.compression_nums = {
            CoverCompressionEnum.high: 80,
            CoverCompressionEnum.low: 50
        }
        if arl:
            self.check_sub()

    def ensure_can_download(self):
        """Raise with credentials message if not authenticated. Call before starting batch track downloads (album/playlist/artist)."""
        self._ensure_credentials()

    def _ensure_credentials(self):
        """Require valid credentials before download/metadata. Without this, we would fail with
        AttributeError (e.g. missing language) or only get previews. Matches Spotify/Qobuz: show
        what's missing and where to fill it in."""
        if getattr(self.session, 'api_token', None):
            return
        arl = self.tsc.read('arl') or (self.settings.get('arl') or '').strip()
        email = (self.settings.get('email') or '').strip()
        password = (self.settings.get('password') or '').strip()
        if arl:
            try:
                self.session.login_via_arl(arl)
                self.tsc.set('arl', arl)
                self.check_sub()
            except self.exception:
                if email and password:
                    self.login(email, password)
                else:
                    raise
            return
        if email and password:
            self.login(email, password)
            return
        
        error_msg = 'Deezer credentials are required for downloading. Please fill in either email and password, or arl in the settings.'
        raise self.exception(error_msg)

    def login(self, email: str, password: str):
        arl_from_settings = (self.settings.get('arl') or '').strip()
        if arl_from_settings:
            self.session.login_via_arl(arl_from_settings)
            self.tsc.set('arl', arl_from_settings)
            self.check_sub()
            return True
        if not (email and password):
            raise self.exception(
                'Deezer credentials are required for downloading. Please fill in either email and password, or arl in the settings.'
            )
        arl, _ = self.session.login_via_email(email, password)
        self.tsc.set('arl', arl)
        self.check_sub()

    def custom_url_parse(self, link):
        url = urlparse(link)

        if url.hostname == 'dzr.page.link':
            r = get('https://dzr.page.link' + url.path, allow_redirects=False)
            if r.status_code != 302:
                raise self.exception(f'Invalid URL: {link}')
            url = urlparse(r.headers['Location'])

        path_match = re.match(r'^\/(?:[a-z]{2}\/)?(track|album|artist|playlist)\/(\d+)\/?$', url.path)
        if not path_match:
            raise self.exception(f'Invalid URL: {link}')

        return MediaIdentification(
            media_type = DownloadTypeEnum[path_match.group(1)],
            media_id = path_match.group(2)
        )

    def get_track_info(self, track_id: str, quality_tier: QualityEnum, codec_options: CodecOptions, data={}, alb_tags={}) -> TrackInfo:
        if not self.session.is_authenticated():
            return self._get_track_info_public(track_id, quality_tier, codec_options, data, alb_tags)

        self._ensure_credentials()
        is_user_upped = int(track_id) < 0
        format = self.quality_parse[quality_tier] if not is_user_upped else 'MP3_MISC'

        track = None
        cached = None
        if data:
            cached = data.get(track_id) or data.get(str(track_id))
        if cached is not None:
            # Album/playlist SONGS entries are a flat schema (no DATA, often no TRACK_TOKEN).
            # Only use cache when it is a full pageTrack payload.
            if not is_user_upped and isinstance(cached, dict) and 'DATA' in cached:
                track = cached
            elif is_user_upped:
                track = cached
        if track is None:
            if not is_user_upped:
                track = self.session.get_track(track_id)
            else:   # user-upped tracks can't be requested with deezer.pageTrack
                track = self.session.get_track_data(track_id)

        t_data = track
        if not is_user_upped:
            t_data = t_data['DATA']
        if 'FALLBACK' in t_data:
            t_data = t_data['FALLBACK']

        tags = Tags(
            track_number = t_data.get('TRACK_NUMBER'),
            copyright = t_data.get('COPYRIGHT'),
            isrc = t_data['ISRC'],
            disc_number = t_data.get('DISK_NUMBER'),
            replay_gain = t_data.get('GAIN'),
            release_date = t_data.get('PHYSICAL_RELEASE_DATE'),
            track_url = f"https://www.deezer.com/track/{track_id}",
        )

        for key in alb_tags:
            setattr(tags, key, alb_tags[key])

        # Ensure label, upc, and genre info is present even for single track downloads
        if (not tags.label or not tags.upc or not tags.genres) and t_data.get('ALB_ID'):
            try:
                album_data = self.session.get_album(t_data['ALB_ID'])
                if album_data and 'DATA' in album_data:
                    if not tags.label:
                        tags.label = album_data['DATA'].get('LABEL_NAME')
                    if not tags.upc:
                        tags.upc = album_data['DATA'].get('UPC')
                    if not tags.genres and 'GENRES' in album_data['DATA'] and 'data' in album_data['DATA']['GENRES']:
                        tags.genres = [g['GENRE_NAME'] for g in album_data['DATA']['GENRES']['data'] if g.get('GENRE_NAME')]
            except:
                pass

        # Ensure album_artist is set even for single track downloads (triggers credit filter)
        if not tags.album_artist:
            tags.album_artist = t_data.get('ART_NAME')

        # Extract genres from track data if not already provided by album tags
        if not tags.genres and 'GENRES' in t_data and 'data' in t_data['GENRES']:
            tags.genres = [g['GENRE_NAME'] for g in t_data['GENRES']['data'] if g.get('GENRE_NAME')]

        # Robust fallback: check public API for genres if still missing (common for single tracks)
        if not tags.genres:
            try:
                public_track = self.session.get_track_public(track_id)
                if public_track and 'album' in public_track:
                    public_album = self.session.get_album_public(public_track['album']['id'])
                    if public_album and 'genres' in public_album and 'data' in public_album['genres']:
                        tags.genres = [g['name'] for g in public_album['genres']['data'] if g.get('name')]
            except:
                pass
        
        # Explicitly suppress the automated UPC_DISC_TRACK comment string
        tags.comment = None

        error = None
        if is_user_upped:
            if not t_data['RIGHTS']['STREAM_ADS_AVAILABLE']:
                error = 'Cannot download track uploaded by another user'
        else:
            premium_formats = ['FLAC_24', 'FLAC', 'MP3_320']
            countries = t_data['AVAILABLE_COUNTRIES']['STREAM_ADS']
            if not countries:
                error = 'Track not available'
            elif self.session.country not in countries:
                error = 'Track not available in your country'
            else:
                formats_to_check = premium_formats
                while len(formats_to_check) != 0:
                    if formats_to_check[0] != format:
                        formats_to_check.pop(0)
                    else:
                        break

                temp_f = None
                for f in formats_to_check:
                    # FILESIZE_FLAC_24 can be an int instead of a string
                    if str(t_data.get(f'FILESIZE_{f}', '0')) != '0':
                        temp_f = f
                        break
                if temp_f is None:
                    temp_f = 'MP3_128'
                format = temp_f

                if format not in self.session.available_formats:
                    error = 'Format not available by your subscription'

        codec = {
            'MP3_MISC': CodecEnum.MP3,
            'MP3_128': CodecEnum.MP3,
            'MP3_320': CodecEnum.MP3,
            'FLAC': CodecEnum.FLAC,
            'FLAC_24': CodecEnum.FLAC,
        }[format]

        default_specs = {
            'MP3_MISC': (16, 44.1, None),
            'MP3_128': (16, 44.1, 128),
            'MP3_320': (16, 44.1, 320),
            'FLAC': (16, 44.1, 1411),
            'FLAC_24': (24, 192.0, 9216),
        }[format]

        # Lossless specs vary per album; read the actual ones from the stream header.
        bit_depth, sample_rate, bitrate = default_specs
        if format in ('FLAC', 'FLAC_24') and error is None:
            specs = self._get_probed_specs(t_data['ALB_ID'], t_data, format)
            if specs:
                bit_depth = specs['bit_depth']
                sample_rate = specs['sample_rate'] / 1000.0
                # total_samples is exact but belongs to the probed track; the API only
                # reports whole-second durations for the rest.
                if specs['probed_track'] == t_data['SNG_ID'] and specs['total_samples']:
                    probed_duration = specs['total_samples'] / specs['sample_rate']
                else:
                    probed_duration = float(t_data['DURATION']) if t_data.get('DURATION') not in (None, '0') else None
                if probed_duration:
                    bitrate = int(int(t_data[f'FILESIZE_{format}']) * 8 / probed_duration / 1000)

        download_extra_kwargs = {
            'id': t_data['SNG_ID'],
            'track_token': t_data['TRACK_TOKEN'],
            'track_token_expiry': t_data['TRACK_TOKEN_EXPIRE'],
            'format': format,
        }

        duration_sec = None
        if t_data.get('DURATION') is not None:
            try:
                duration_sec = int(t_data['DURATION'])
            except (TypeError, ValueError):
                pass
        return TrackInfo(
            id = str(track_id),
            name = t_data['SNG_TITLE'] if not t_data.get('VERSION') else f'{t_data["SNG_TITLE"]} {t_data["VERSION"]}',
            album_id = t_data['ALB_ID'],
            album = t_data['ALB_TITLE'],
            artists = [a['ART_NAME'] for a in t_data['ARTISTS']] if 'ARTISTS' in t_data else [t_data['ART_NAME']],
            tags = tags,
            codec = codec,
            cover_url = self.get_image_url(t_data['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, self.default_cover.resolution, self.compression_nums[self.default_cover.compression]),
            release_year = int(tags.release_date.split('-')[0]) if tags.release_date else None,
            duration = duration_sec,
            explicit = t_data['EXPLICIT_LYRICS'] == '1' if 'EXPLICIT_LYRICS' in t_data else None,
            artist_id = t_data['ART_ID'],
            bit_depth = bit_depth,
            sample_rate = sample_rate,
            bitrate = bitrate,
            download_extra_kwargs = download_extra_kwargs,
            cover_extra_kwargs = {'data': {track_id: t_data['ALB_PICTURE']}},
            credits_extra_kwargs = {'data': {track_id: t_data.get('SNG_CONTRIBUTORS')}},
            lyrics_extra_kwargs = {'data': {track_id: track.get('LYRICS')}},
            error = error
        )

    def _get_track_info_public(self, track_id: str, quality_tier: QualityEnum, codec_options: CodecOptions, data={}, alb_tags={}) -> TrackInfo:
        """Build TrackInfo from public API when not authenticated. Download will require login."""
        # Use pre-fetched public data when available (e.g. from playlist expansion)
        t = data.get(track_id) or data.get(str(track_id)) if data else None
        if not t:
            t = self.session.get_track_public(track_id)
        if not t:
            raise self.exception('Track not found or unavailable.')
        album = t.get('album') or {}
        release_date = (album.get('release_date') or t.get('release_date') or '')
        tags = Tags(
            track_number=t.get('track_position'),
            copyright=None,
            isrc=t.get('isrc') or '',
            disc_number=t.get('disk_number'),
            replay_gain=None,
            release_date=release_date,
            track_url=f"https://www.deezer.com/track/{track_id}",
        )
        for key in alb_tags:
            setattr(tags, key, alb_tags[key])
        
        # Extract genres from track data if not already provided by album tags
        if not tags.genres and 'genres' in t and 'data' in t['genres']:
            tags.genres = [g['name'] for g in t['genres']['data'] if g.get('name')]

        title = t.get('title') or t.get('title_short', '')
        if t.get('title_version'):
            title = f"{title} {t['title_version']}"
        artist = t.get('artist') or {}
        artists = [artist.get('name', '')] if isinstance(artist, dict) else [str(artist)]
        cover_url = (album.get('cover_big') or album.get('cover_medium') or album.get('cover_small') or '').strip() or None
        duration_sec = t.get('duration')
        if duration_sec is not None:
            duration_sec = int(duration_sec)
        preview_url = (t.get('preview') or '').strip() or None
        return TrackInfo(
            id=str(track_id),
            name=title,
            album_id=str(album.get('id', '')),
            album=album.get('title', ''),
            artists=artists,
            tags=tags,
            codec=CodecEnum.MP3,
            cover_url=cover_url,
            preview_url=preview_url,
            release_year=int(release_date[:4]) if len(release_date) >= 4 else None,
            duration=duration_sec,
            explicit=bool(t.get('explicit_lyrics', False)),
            artist_id=str(artist.get('id', '')) if isinstance(artist, dict) else None,
            bit_depth=16,
            sample_rate=44.1,
            bitrate=128,
            download_extra_kwargs={},
            cover_extra_kwargs={},
            credits_extra_kwargs={},
            lyrics_extra_kwargs={},
            error='Deezer credentials are required for downloading. Please fill in either email and password, or arl in the settings.',
        )

    def get_track_download(self, id, track_token, track_token_expiry, format):
        self._ensure_credentials()
        path = create_temp_filename()

        url = self.session.get_track_url(id, track_token, track_token_expiry, format)

        self.session.dl_track(id, url, path)

        return TrackDownloadInfo(
            download_type = DownloadEnum.TEMP_FILE_PATH,
            temp_file_path = path
        )

    def get_album_info(self, album_id: str, data={}) -> Optional[AlbumInfo]:
        if not self.session.is_authenticated():
            return self._get_album_info_public(album_id)
        self._ensure_credentials()
        album = data[album_id] if album_id in data else self.session.get_album(album_id)
        a_data = album['DATA']

        # placeholder images can't be requested as pngs
        cover_type = self.default_cover.file_type if a_data['ALB_PICTURE'] != '' else ImageFileTypeEnum.jpg

        tracks_data = album['SONGS']['data']
        try:
            total_tracks = int(tracks_data[-1]['TRACK_NUMBER'])
            total_discs = int(tracks_data[-1]['DISK_NUMBER'])
        except IndexError:
            total_tracks = 0
            total_discs = 0

        album_artist = a_data['ART_NAME']

        genres = [g['GENRE_NAME'] for g in a_data['GENRES']['data'] if g.get('GENRE_NAME')] if 'GENRES' in a_data and 'data' in a_data['GENRES'] else []

        alb_tags = {
            'total_tracks': total_tracks,
            'total_discs': total_discs,
            'upc': a_data.get('UPC'),
            'label': a_data['LABEL_NAME'],
            'album_artist': album_artist,
            'release_date': a_data.get('ORIGINAL_RELEASE_DATE') or a_data['PHYSICAL_RELEASE_DATE'],
            'genres': genres
        }

        # Deezer album SONGS have reduced schema (no TRACK_TOKEN, etc.); get_track_info needs full pageTrack data, so do not pass track data here
        expected_track_count = total_tracks
        if a_data.get('NUMBER_TRACK') is not None:
            try:
                expected_track_count = int(a_data['NUMBER_TRACK'])
            except (TypeError, ValueError):
                pass
        songs_prefetch = {str(t['SNG_ID']): t for t in tracks_data}
        return AlbumInfo(
            id = str(album_id),
            name = a_data['ALB_TITLE'],
            quality = self._get_album_quality(album_id, tracks_data),
            artist = a_data['ART_NAME'],
            tracks = [track['SNG_ID'] for track in tracks_data],
            release_year = alb_tags['release_date'].split('-')[0],
            explicit = a_data['EXPLICIT_ALBUM_CONTENT']['EXPLICIT_LYRICS_STATUS'] in (1, 4),
            artist_id = a_data['ART_ID'],
            upc = a_data.get('UPC'),
            cover_url = self.get_image_url(a_data['ALB_PICTURE'], ImageType.cover, cover_type, self.default_cover.resolution, self.compression_nums[self.default_cover.compression]),
            cover_type = cover_type,
            all_track_cover_jpg_url = self.get_image_url(a_data['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, self.default_cover.resolution, self.compression_nums[self.default_cover.compression]),
            track_extra_kwargs = {'alb_tags': alb_tags, 'data': songs_prefetch},
            expected_track_count = expected_track_count or None,
        )

    def _track_stream_data(self, track):
        # Album SONGS rows on this fork omit the stream token, so fetch pageTrack when needed.
        if track.get('TRACK_TOKEN') and track.get('TRACK_TOKEN_EXPIRE') is not None:
            if 'FALLBACK' in track:
                return track['FALLBACK']
            return track
        full = self.session.get_track(track['SNG_ID'])
        t_data = full.get('DATA', full)
        if 'FALLBACK' in t_data:
            t_data = t_data['FALLBACK']
        return t_data

    def _get_probed_specs(self, album_id, t_data, format):
        # Tracks of an album share their master, so bit depth and sample rate are probed once
        # per album and format. total_samples stays track specific.
        cached = self._probe_cache.get((album_id, format))
        if cached is not None:
            return cached
        try:
            stream = self._track_stream_data(t_data)
            specs = self.session.probe_flac_specs(stream['SNG_ID'], stream['TRACK_TOKEN'], stream['TRACK_TOKEN_EXPIRE'], format)
            if specs:
                specs['probed_track'] = stream['SNG_ID']
        except (APIError, self.exception, RequestException, KeyError) as e:
            # Probe is best-effort; fall back to tier defaults. KeyError is expected when a song
            # entry has no stream token. The download path still surfaces real API changes.
            logging.debug(f'Deezer: failed to probe lossless specs for track {t_data.get("SNG_ID")}: {e}')
            specs = None
        self._probe_cache[(album_id, format)] = specs
        return specs

    def _get_album_quality(self, album_id, tracks_data):
        if not self.quality_format:
            return None

        # Best format any track in the album has, in the same fallback order used per track.
        premium_formats = ['FLAC_24', 'FLAC', 'MP3_320']
        chain = premium_formats[premium_formats.index(self.format):] if self.format in premium_formats else [self.format]
        for f in chain:
            track = next((t for t in tracks_data if str(t.get(f'FILESIZE_{f}', '0')) != '0'), None)
            if track is None:
                continue
            bit_depth, sample_rate = (24, 192.0) if f == 'FLAC_24' else (16, 44.1)
            if f in ('FLAC', 'FLAC_24'):
                specs = self._get_probed_specs(album_id, track, f)
                if specs:
                    bit_depth = specs['bit_depth']
                    sample_rate = specs['sample_rate'] / 1000.0
            return self.quality_format.format(bit_depth=bit_depth, sample_rate=sample_rate)
        return self.quality_format.format(bit_depth=16, sample_rate=44.1)

    def _get_album_info_public(self, album_id: str) -> Optional[AlbumInfo]:
        """Build AlbumInfo from public API when not authenticated."""
        raw = self.session.get_album_public(album_id)
        if not raw:
            return None
        tracks_data = (raw.get('tracks') or {}).get('data') or []
        track_ids = [str(t.get('id', '')) for t in tracks_data if t.get('id') is not None]
        release_date = raw.get('release_date') or ''
        release_year = int(release_date[:4]) if len(release_date) >= 4 else None
        artist = raw.get('artist') or {}
        artist_name = artist.get('name', '') if isinstance(artist, dict) else ''
        cover_url = (raw.get('cover_big') or raw.get('cover_medium') or raw.get('cover_xl') or '').strip() or None
        # Public API

        genres = [g['name'] for g in raw['genres']['data'] if g.get('name')] if 'genres' in raw and 'data' in raw['genres'] else []

        alb_tags = {
            'total_tracks': len(track_ids),
            'total_discs': 1,
            'upc': raw.get('upc') or '',
            'label': '',
            'album_artist': artist_name,
            'release_date': release_date,
            'genres': genres,
        }
        return AlbumInfo(
            id=str(album_id),
            name=raw.get('title', ''),
            artist=artist_name,
            tracks=track_ids,
            release_year=release_year or 0,
            explicit=bool(raw.get('explicit_lyrics', False)),
            artist_id=str(artist.get('id', '')) if isinstance(artist, dict) else None,
            cover_url=cover_url,
            cover_type=ImageFileTypeEnum.jpg,
            all_track_cover_jpg_url=cover_url,
            track_extra_kwargs={'alb_tags': alb_tags},
        )

    def _get_playlist_info_public(self, playlist_id: str) -> PlaylistInfo:
        """Build PlaylistInfo from public API when not authenticated."""
        raw = self.session.get_playlist_public(playlist_id)
        if not raw:
            raise self.exception('Playlist not found or unavailable.')
        # Fetch ALL tracks with pagination (public API embeds at most ~100)
        tracks_data = self.session.get_playlist_tracks_public(playlist_id)
        if not tracks_data:
            # Fallback to embedded tracks if paginated endpoint fails
            tracks_data = (raw.get('tracks') or {}).get('data') or []
        track_ids = [str(t.get('id', '')) for t in tracks_data if t.get('id') is not None]
        # Build pre-fetched data dict so _get_track_info_public can skip individual API calls
        prefetched = {}
        for t in tracks_data:
            tid = t.get('id')
            if tid is not None:
                prefetched[str(tid)] = t
        user = raw.get('user') or {}
        creator = user.get('name', '') if isinstance(user, dict) else ''
        creation = raw.get('creation_date') or raw.get('created') or ''
        release_year = int(creation[:4]) if creation and len(str(creation)) >= 4 else 0
        cover_url = (raw.get('picture_xl') or raw.get('picture_big') or raw.get('picture_medium') or '').strip() or None
        return PlaylistInfo(
            id=str(playlist_id),
            name=raw.get('title', ''),
            creator=creator,
            tracks=track_ids,
            release_year=release_year,
            creator_id=str(user.get('id', '')) if isinstance(user, dict) else None,
            cover_url=cover_url,
            cover_type=ImageFileTypeEnum.jpg,
            description=(raw.get('description') or '').strip() or None,
            track_extra_kwargs={'data': prefetched},
        )

    def get_playlist_info(self, playlist_id: str, data={}) -> PlaylistInfo:
        if not self.session.is_authenticated():
            return self._get_playlist_info_public(playlist_id)
        self._ensure_credentials()
        playlist = data[playlist_id] if playlist_id in data else self.session.get_playlist(playlist_id, -1, 0)
        p_data = playlist['DATA']
        songs = playlist.get('SONGS', {}).get('data') or []

        # Prefer public API for cover: it returns the proper 2x2 composite; internal pagePlaylist often returns a placeholder.
        cover_url = self.session.get_playlist_cover_public(playlist_id)
        p_pic = (p_data.get('PLAYLIST_PICTURE') or '').strip()
        if not cover_url and p_pic:
            cover_type = self.default_cover.file_type if p_pic else ImageFileTypeEnum.jpg
            cover_url = self.get_image_url(p_pic, ImageType.playlist, cover_type, self.default_cover.resolution, self.compression_nums[self.default_cover.compression])
        if not cover_url and songs and isinstance(songs[0], dict) and songs[0].get('ALB_PICTURE'):
            cover_url = self.get_image_url(songs[0]['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, self.default_cover.resolution, self.compression_nums[self.default_cover.compression])

        # placeholder images can't be requested as pngs
        cover_type = self.default_cover.file_type if p_pic else ImageFileTypeEnum.jpg

        # Prefetch SONGS rows for GUI expand (title/duration); user-upped tracks still need full row in data.
        prefetched = {str(t['SNG_ID']): t for t in songs}

        return PlaylistInfo(
            id = str(playlist_id),
            name = p_data['TITLE'],
            creator = p_data['PARENT_USERNAME'],
            tracks = [t['SNG_ID'] for t in songs],
            release_year = p_data['DATE_ADD'].split('-')[0],
            creator_id = p_data['PARENT_USER_ID'],
            cover_url = cover_url,
            cover_type = cover_type,
            description = p_data['DESCRIPTION'],
            track_extra_kwargs = {'data': prefetched}
        )

    def get_artist_info(self, artist_id: str, get_credited_albums: bool, artist_name = None) -> ArtistInfo:
        if not self.session.is_authenticated():
            return self._get_artist_info_public(artist_id, artist_name)
        self._ensure_credentials()
        name = artist_name if artist_name else self.session.get_artist_name(artist_id)
        discography = self.session.get_artist_discography(artist_id, 0, -1, get_credited_albums)
        albums_out = []
        for a in discography:
            if not isinstance(a, dict):
                albums_out.append(str(a) if a is not None else '')
                continue
            data = a.get('DATA', a)
            title = data.get('ALB_TITLE') if isinstance(data, dict) else None
            if title is not None:
                release_date = (data.get('ORIGINAL_RELEASE_DATE') or data.get('PHYSICAL_RELEASE_DATE') or '') if isinstance(data, dict) else ''
                release_year = release_date.split('-')[0] if release_date else None
                cover_url = ''
                pic = data.get('ALB_PICTURE') if isinstance(data, dict) else None
                if pic:
                    cover_url = self.get_image_url(pic, ImageType.cover, ImageFileTypeEnum.jpg, 56, 80)
                # Multi-level explicit check for Deezer
                explicit_status = None
                exp_content = data.get('EXPLICIT_ALBUM_CONTENT') or a.get('EXPLICIT_ALBUM_CONTENT')
                if isinstance(exp_content, dict):
                    explicit_status = str(exp_content.get('EXPLICIT_LYRICS_STATUS')) in ('1', '4')
                
                if not explicit_status:
                    # Check all known explicit-related keys
                    for k in ('EXPLICIT_LYRICS', 'explicit_lyrics', 'EXPLICIT_ALBUM', 'explicit_content_lyrics'):
                        val = data.get(k) if isinstance(data, dict) else None
                        if val is None: val = a.get(k)
                        if val is not None:
                            if (str(val).lower() == "true") or (str(val) in ("1", "4")):
                                explicit_status = True
                                break

                # Title-based fallback (last resort)
                if not explicit_status and title and ("explicit" in title.lower() or "(explicit" in title.lower()):
                    explicit_status = True
                
                # If still not sure, leave as None to force batch fetch check
                if not explicit_status:
                    explicit_status = None

                albums_out.append({
                    'id': data.get('ALB_ID', a.get('ALB_ID', '')),
                    'name': title,
                    'artist': data.get('ART_NAME', name) if isinstance(data, dict) else name,
                    'release_year': release_year,
                    'cover_url': cover_url,
                    'explicit': explicit_status,
                })
        # Batch fetch missing durations/years/track counts for albums (fetch explicit if not confirmed True)
        missing_metadata = [idx for idx, t in enumerate(albums_out) if isinstance(t, dict) and (not t.get('duration') or not t.get('release_year') or not t.get('additional') or t.get('explicit') is not True)]
        if missing_metadata:
            a_meta = {}
            def _fetch_dz_album_meta(aid):
                try:
                    a_data = self.session.get_album_public(aid)
                    if a_data:
                        nb_tracks = a_data.get('nb_tracks')
                        # Check multiple explicit keys in the public album data
                        explicit = any([
                            a_data.get('explicit_lyrics'),
                            str(a_data.get('explicit_content_lyrics')) == '1',
                            "explicit" in str(a_data.get('title')).lower()
                        ])
                        
                        # Fallback: check tracks if album level info is missing or false

                        return aid, {
                            'dur': a_data.get('duration'),
                            'year': str(a_data.get('release_date', ''))[:4] or None,
                            'tracks': [f"1 track" if nb_tracks == 1 else f"{nb_tracks} tracks"] if nb_tracks is not None else None,
                            'explicit': explicit
                        }
                except: pass
                return aid, None

            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                fetch_ids = [albums_out[idx]['id'] for idx in missing_metadata]
                for aid, meta in executor.map(_fetch_dz_album_meta, fetch_ids):
                    if meta: a_meta[str(aid)] = meta
            
            for idx in missing_metadata:
                t = albums_out[idx]
                aid = str(t['id'])
                if aid in a_meta:
                    if not t.get('duration'):
                        t['duration'] = a_meta[aid]['dur']
                    if not t.get('release_year'):
                        t['release_year'] = a_meta[aid]['year']
                    if not t.get('additional'):
                        t['additional'] = a_meta[aid]['tracks']
                    if t.get('explicit') is not True:
                        t['explicit'] = a_meta[aid].get('explicit')

        return ArtistInfo(
            name = name,
            albums = albums_out if albums_out else self.session.get_artist_album_ids(artist_id, 0, -1, get_credited_albums),
        )

    def _get_artist_info_public(self, artist_id: str, artist_name=None) -> ArtistInfo:
        """Build ArtistInfo from public API when not authenticated."""
        artist = self.session.get_artist_public(artist_id)
        if not artist:
            raise self.exception('Artist not found or unavailable.')
        name = artist_name or artist.get('name', '')
        albums_raw = self.session.get_artist_albums_public(artist_id, 0, 200)
        albums_out = []
        for a in albums_raw:
            aid = a.get('id', '')
            title = a.get('title', '')
            release_date = a.get('release_date') or ''
            release_year = str(release_date)[:4] if release_date else None
            cover_url = (a.get('cover_medium') or a.get('cover_small') or '').strip() or None
            nb_tracks = a.get('nb_tracks')
            additional = [f"1 track" if nb_tracks == 1 else f"{nb_tracks} tracks"] if nb_tracks is not None else None
            
            # Extract explicit status for public path
            explicit_status = None
            for k in ('explicit_lyrics', 'explicit_content_lyrics', 'explicitStatus', 'isExplicit'):
                val = a.get(k)
                if val is not None:
                    explicit_status = (str(val).lower() == "true") or (str(val) in ("1", "4"))
                    if explicit_status: break
            
            if not explicit_status and title and ("explicit" in title.lower() or "(explicit" in title.lower()):
                explicit_status = True
            
            if not explicit_status:
                explicit_status = None
                
            albums_out.append({
                'id': str(aid),
                'name': title,
                'artist': name,
                'release_year': release_year,
                'cover_url': cover_url,
                'additional': additional,
                'explicit': explicit_status,
            })
        
        # Batch fetch missing durations/years/track counts/explicit status for albums
        missing_metadata = [idx for idx, t in enumerate(albums_out) if isinstance(t, dict) and (not t.get('duration') or not t.get('release_year') or not t.get('additional') or t.get('explicit') is not True)]
        if missing_metadata:
            a_meta = {}
            def _fetch_dz_album_meta_public(aid):
                try:
                    a_data = self.session.get_album_public(aid)
                    if a_data:
                        nb_tracks = a_data.get('nb_tracks')
                        # Check multiple explicit keys in the public album data
                        explicit = any([
                            a_data.get('explicit_lyrics'),
                            str(a_data.get('explicit_content_lyrics')) == '1',
                            "explicit" in str(a_data.get('title')).lower()
                        ])
                        
                        return aid, {
                            'dur': a_data.get('duration'),
                            'year': str(a_data.get('release_date', ''))[:4] or None,
                            'tracks': [f"1 track" if nb_tracks == 1 else f"{nb_tracks} tracks"] if nb_tracks is not None else None,
                            'explicit': explicit
                        }
                except: pass
                return aid, None

            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                fetch_ids = [albums_out[idx]['id'] for idx in missing_metadata]
                for aid, meta in executor.map(_fetch_dz_album_meta_public, fetch_ids):
                    if meta: a_meta[str(aid)] = meta
            
            for idx in missing_metadata:
                t = albums_out[idx]
                aid = str(t['id'])
                if aid in a_meta:
                    if not t.get('duration'):
                        t['duration'] = a_meta[aid]['dur']
                    if not t.get('release_year'):
                        t['release_year'] = a_meta[aid]['year']
                    if not t.get('additional'):
                        t['additional'] = a_meta[aid]['tracks']
                    if t.get('explicit') is not True:
                        t['explicit'] = a_meta[aid].get('explicit')

        return ArtistInfo(name=name, artist_id=str(artist.get('id', '')), albums=albums_out)

    def get_track_credits(self, track_id: str, data={}):
        if int(track_id) < 0:
            return []
        if not self.session.is_authenticated():
            return []

        credits = data[track_id] if track_id in data else self.session.get_track_contributors(track_id)
        if not credits:
            return []

        # fixes tagging conflict with normal artist tag, it's redundant anyways
        credits.pop('artist', None)

        return [CreditsInfo(k, v) for k, v in credits.items()]

    def get_track_cover(self, track_id: str, cover_options: CoverOptions, data={}) -> CoverInfo:
        if not self.session.is_authenticated():
            t = self.session.get_track_public(track_id)
            if t and t.get('album'):
                cover_url = (t['album'].get('cover_big') or t['album'].get('cover_medium') or t['album'].get('cover_small') or '').strip()
                if cover_url:
                    return CoverInfo(url=cover_url, file_type=ImageFileTypeEnum.jpg)
            return CoverInfo(url='', file_type=ImageFileTypeEnum.jpg)

        cover_md5 = data[track_id] if track_id in data else self.session.get_track_cover(track_id)

        # placeholder images can't be requested as pngs
        file_type = cover_options.file_type if cover_md5 != '' and cover_options.file_type is not ImageFileTypeEnum.webp else ImageFileTypeEnum.jpg

        url = self.get_image_url(cover_md5, ImageType.cover, file_type, cover_options.resolution, self.compression_nums[cover_options.compression])
        return CoverInfo(url=url, file_type=file_type)

    def get_track_lyrics(self, track_id: str, data={}) -> LyricsInfo:
        if int(track_id) < 0:
            return LyricsInfo()
        if not self.session.is_authenticated():
            return LyricsInfo()

        try:
            lyrics = data[track_id] if track_id in data else self.session.get_track_lyrics(track_id)
        except self.exception:
            return LyricsInfo()
        if not lyrics:
            return LyricsInfo()

        synced_text = None
        if 'LYRICS_SYNC_JSON' in lyrics:
            synced_text = ''
            for line in lyrics['LYRICS_SYNC_JSON']:
                if 'lrc_timestamp' in line:
                    synced_text += f'{line["lrc_timestamp"]}{line["line"]}\n'
                else:
                    synced_text += '\n'

        return LyricsInfo(embedded=lyrics['LYRICS_TEXT'], synced=synced_text)

    def search(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo = None, limit: int = 10):
        use_public = not self.session.is_authenticated()

        if use_public:
            return self._search_public(query_type, query, track_info, limit)

        self._ensure_credentials()
        results = {}
        if track_info and track_info.tags.isrc:
            results = [self.session.get_track_data_by_isrc(track_info.tags.isrc)]
        if not results:
            results = self.session.search(query, query_type.name, 0, limit)['data']

        if query_type is DownloadTypeEnum.track:
            search_results = []
            
            # Fetch preview URLs from public API for all tracks at once
            track_ids = [i['SNG_ID'] for i in results]
            public_data = self.session.get_tracks_public_data(track_ids)
            
            for i in results:
                track_id = str(i['SNG_ID'])
                
                # Get preview URL from public API data
                preview_url = None
                if track_id in public_data:
                    preview_url = public_data[track_id].get('preview')
                
                # Get cover image URL (small thumbnail for search results)
                cover_url = None
                if i.get('ALB_PICTURE'):
                    cover_url = self.get_image_url(i['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, 56, 80)
                elif track_id in public_data and public_data[track_id].get('album_cover_small'):
                    cover_url = public_data[track_id].get('album_cover_small')
                
                year = i.get('PHYSICAL_RELEASE_DATE', '').split('-')[0] if i.get('PHYSICAL_RELEASE_DATE') else None
                
                search_results.append(SearchResult(
                    result_id = i['SNG_ID'],
                    name = i['SNG_TITLE'] if not i.get('VERSION') else f'{i["SNG_TITLE"]} {i["VERSION"]}',
                    artists = [a['ART_NAME'] for a in i['ARTISTS']],
                    year = year,
                    explicit = i['EXPLICIT_LYRICS'] == '1',
                    duration = int(i['DURATION']) if i.get('DURATION') else None,
                    image_url = cover_url,
                    preview_url = preview_url,
                    additional = [i["ALB_TITLE"]]
                ))

            # Batch fetch missing years from album metadata
            missing_year_tracks = [t for t in search_results if not t.year]
            if missing_year_tracks:
                album_ids = list(set(str(t_raw['ALB_ID']) for t_raw, t_res in zip(results, search_results) if not t_res.year and t_raw.get('ALB_ID')))
                album_dates = {}
                
                def _fetch_album_date(aid):
                    try:
                        a_data = self.session.get_album_public(aid)
                        if a_data and a_data.get('release_date'):
                            return aid, str(a_data['release_date']).split('-')[0]
                    except: pass
                    return aid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for aid, y in executor.map(_fetch_album_date, album_ids):
                        if y: album_dates[aid] = y
                
                for t_raw, t_res in zip(results, search_results):
                    if not t_res.year and str(t_raw.get('ALB_ID')) in album_dates:
                        t_res.year = album_dates[str(t_raw.get('ALB_ID'))]
            
            return search_results
        elif query_type is DownloadTypeEnum.album:
            search_results = []
            for i in results:
                cover_url = None
                if i.get('ALB_PICTURE'):
                    cover_url = self.get_image_url(i['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, 56, 80)
                search_results.append(SearchResult(
                    result_id = i['ALB_ID'],
                    name = i['ALB_TITLE'],
                    artists = [a['ART_NAME'] for a in i['ARTISTS']],
                    year = i['PHYSICAL_RELEASE_DATE'].split('-')[0],
                    explicit = i['EXPLICIT_ALBUM_CONTENT']['EXPLICIT_LYRICS_STATUS'] in (1, 4),
                    image_url = cover_url,
                    additional = [f"1 track" if i['NUMBER_TRACK'] == 1 else f"{i['NUMBER_TRACK']} tracks"]
                ))
            
            # Batch fetch missing durations/years for albums
            missing_metadata = [t for t in search_results if not t.duration or not t.year]
            if missing_metadata:
                a_meta = {}
                def _fetch_dz_album_meta_internal(aid):
                    try:
                        a_data = self.session.get_album_public(aid)
                        if a_data:
                            return aid, {
                                'dur': a_data.get('duration'),
                                'year': str(a_data.get('release_date', ''))[:4] or None
                            }
                    except: pass
                    return aid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for aid, meta in executor.map(_fetch_dz_album_meta_internal, [t.result_id for t in missing_metadata]):
                        if meta: a_meta[aid] = meta
                
                for t in missing_metadata:
                    if t.result_id in a_meta:
                        if not t.duration:
                            t.duration = a_meta[t.result_id]['dur']
                        if not t.year:
                            t.year = a_meta[t.result_id]['year']

            return search_results
        elif query_type is DownloadTypeEnum.artist:
            search_results = []
            for i in results:
                # Artist picture
                cover_url = None
                if i.get('ART_PICTURE'):
                    cover_url = self.get_image_url(i['ART_PICTURE'], ImageType.artist, ImageFileTypeEnum.jpg, 56, 80)
                search_results.append(SearchResult(
                    result_id = i['ART_ID'],
                    name = i['ART_NAME'],
                    image_url = cover_url,
                    extra_kwargs = {'artist_name': i['ART_NAME']}
                ))
            return search_results
        elif query_type is DownloadTypeEnum.playlist:
            search_results = []
            for idx, i in enumerate(results):
                if not i.get('NB_SONG'):
                    continue
                cover_url = None
                if i.get('PLAYLIST_PICTURE'):
                    cover_url = self.get_image_url(i['PLAYLIST_PICTURE'], ImageType.playlist, ImageFileTypeEnum.jpg, 56, 80)
                # Deezer search/internal API often return a placeholder. Deemix uses public API (playlist/id) for proper composite cover. Prefer it for first 25.
                if idx < 25:
                    try:
                        public_cover = self.session.get_playlist_cover_public(i['PLAYLIST_ID'])
                        if public_cover:
                            cover_url = public_cover
                        if not cover_url:
                            full = self.session.get_playlist(i['PLAYLIST_ID'], 4, 0)
                            p_data = full.get('DATA') if isinstance(full.get('DATA'), dict) else None
                            p_pic = (p_data.get('PLAYLIST_PICTURE') or '').strip() if p_data else ''
                            songs = (full.get('SONGS') or {}).get('data') or []
                            if p_pic:
                                cover_url = self.get_image_url(p_pic, ImageType.playlist, ImageFileTypeEnum.jpg, 56, 80)
                            elif songs and isinstance(songs[0], dict) and songs[0].get('ALB_PICTURE'):
                                cover_url = self.get_image_url(songs[0]['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, 56, 80)
                    except Exception:
                        pass
                search_results.append(SearchResult(
                    result_id = str(i.get('PLAYLIST_ID') or i.get('id', '')),
                    name = i['TITLE'],
                    artists = [i['PARENT_USERNAME']],
                    year = i['DATE_ADD'].split('-')[0] if i.get('DATE_ADD') else None,
                    image_url = cover_url,
                    additional = [f"1 track" if i['NB_SONG'] == 1 else f"{i['NB_SONG']} tracks"],
                    duration = i.get('DURATION')
                ))

            # Batch fetch missing durations for authenticated playlist search
            missing_durations = [t for t in search_results if not t.duration]
            if missing_durations:
                p_durs = {}
                def _fetch_dz_playlist_duration_auth(pid):
                    try:
                        p_data = self.session.get_playlist_public(pid)
                        if p_data and p_data.get('duration'):
                            return pid, p_data['duration']
                    except: pass
                    return pid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for pid, dur in executor.map(_fetch_dz_playlist_duration_auth, [t.result_id for t in missing_durations]):
                        if dur: p_durs[pid] = dur
                
                for t in missing_durations:
                    if t.result_id in p_durs:
                        t.duration = p_durs[t.result_id]

            return search_results

    def _search_public(self, query_type: DownloadTypeEnum, query: str, track_info: TrackInfo, limit: int):
        """Search using public API when not authenticated. Returns list of SearchResult."""
        type_map = {
            DownloadTypeEnum.track: 'track',
            DownloadTypeEnum.album: 'album',
            DownloadTypeEnum.artist: 'artist',
            DownloadTypeEnum.playlist: 'playlist',
        }
        resource_type = type_map.get(query_type, 'track')
        data, _ = self.session.search_public(query, resource_type, 0, limit)

        if query_type is DownloadTypeEnum.track:
            if track_info and track_info.tags and getattr(track_info.tags, 'isrc', None):
                try:
                    one = self.session.get_track_data_by_isrc(track_info.tags.isrc)
                    data = [one]
                except self.exception:
                    data = []
            track_ids = [str(i.get('SNG_ID') or i.get('id')) for i in data if (i.get('SNG_ID') or i.get('id'))]
            public_data = self.session.get_tracks_public_data(track_ids) if track_ids else {}
            out = []
            for i in data:
                tid = str(i.get('SNG_ID') or i.get('id', ''))
                title = (i.get('SNG_TITLE') or i.get('title') or i.get('title_short', ''))
                if i.get('VERSION') or i.get('title_version'):
                    title = f"{title} {i.get('VERSION') or i.get('title_version', '')}"
                artists = i.get('ARTISTS')
                if artists:
                    artists = [a.get('ART_NAME', a) if isinstance(a, dict) else str(a) for a in artists]
                else:
                    art = i.get('artist') or {}
                    artists = [art.get('name', '')] if isinstance(art, dict) else [str(art)]
                if not artists:
                    artists = ['']
                duration = i.get('DURATION') or i.get('duration')
                if duration is not None:
                    duration = int(duration)
                explicit = i.get('EXPLICIT_LYRICS') == '1' if 'EXPLICIT_LYRICS' in i else bool(i.get('explicit_lyrics', False))
                cover_url = None
                if i.get('ALB_PICTURE'):
                    cover_url = self.get_image_url(i['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, 56, 80)
                elif i.get('album') and isinstance(i['album'], dict):
                    cover_url = (i['album'].get('cover_medium') or i['album'].get('cover_small') or '').strip() or None
                if not cover_url and tid in public_data:
                    cover_url = public_data[tid].get('album_cover_small') or public_data[tid].get('album_cover_medium')
                preview_url = (public_data.get(tid) or {}).get('preview') if tid else None
                if not preview_url and isinstance(i.get('preview'), str):
                    preview_url = i['preview']
                album_title = (i.get('ALB_TITLE') or (i.get('album') or {}).get('title', ''))
                
                year = None
                if i.get('PHYSICAL_RELEASE_DATE'):
                    year = str(i['PHYSICAL_RELEASE_DATE']).split('-')[0]
                elif i.get('album') and isinstance(i['album'], dict) and i['album'].get('release_date'):
                    year = str(i['album']['release_date']).split('-')[0]
                elif tid in public_data:
                    release = public_data[tid].get('PHYSICAL_RELEASE_DATE') or public_data[tid].get('release_date') or (public_data[tid].get('album') or {}).get('release_date')
                    if release:
                        year = str(release).split('-')[0]

                duration_sec = i.get('duration')
                if duration_sec is not None:
                    duration_sec = int(duration_sec)
                
                out.append(SearchResult(
                    result_id=tid,
                    name=i.get('title') if not i.get('title_version') else f'{i["title"]} {i["title_version"]}',
                    artists=[(i.get('artist') or {}).get('name', 'Unknown Artist')],
                    year=year,
                    explicit=bool(i.get('explicit_lyrics', False)),
                    duration=duration_sec,
                    image_url=cover_url,
                    preview_url=(i.get('preview') or '').strip() or None,
                    additional=[album_title] if album_title else []
                ))

            # Batch fetch missing years
            missing_year_tracks = [t for t in out if not t.year]
            if missing_year_tracks:
                album_ids = list(set(str(t_raw.get('album', {}).get('id', '')) for t_raw, t_res in zip(data, out) if not t_res.year and isinstance(t_raw.get('album'), dict) and t_raw.get('album').get('id')))
                album_ids = [aid for aid in album_ids if aid]
                album_dates = {}
                
                def _fetch_album_date(aid):
                    try:
                        a_data = self.session.get_album_public(aid)
                        if a_data and a_data.get('release_date'):
                            return aid, str(a_data['release_date']).split('-')[0]
                    except: pass
                    return aid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for aid, y in executor.map(_fetch_album_date, album_ids):
                        if y: album_dates[aid] = y
                
                for t_raw, t_res in zip(data, out):
                    aid = str(t_raw.get('album', {}).get('id', ''))
                    if not t_res.year and aid in album_dates:
                        t_res.year = album_dates[aid]

            return out

        if query_type is DownloadTypeEnum.album:
            out = []
            for i in data:
                name = i.get('ALB_TITLE') or i.get('title', '')
                artist = (i.get('artist') or {}).get('name', '') if isinstance(i.get('artist'), dict) else (i.get('ART_NAME') or '')
                release = i.get('PHYSICAL_RELEASE_DATE') or i.get('release_date') or ''
                year = str(release)[:4] if release else None
                explicit = (i.get('EXPLICIT_ALBUM_CONTENT') or {}).get('EXPLICIT_LYRICS_STATUS') in (1, 4) if isinstance(i.get('EXPLICIT_ALBUM_CONTENT'), dict) else bool(i.get('explicit_lyrics', False))
                cover = i.get('cover_medium') or i.get('cover_small') or (self.get_image_url(i['ALB_PICTURE'], ImageType.cover, ImageFileTypeEnum.jpg, 56, 80) if i.get('ALB_PICTURE') else None)
                nb = i.get('NUMBER_TRACK') or i.get('nb_tracks', 0)
                out.append(SearchResult(result_id=str(i.get('id', '')), name=name, artists=[artist], year=year, explicit=explicit, image_url=cover, additional=[f"1 track" if nb == 1 else f"{nb} tracks"]))
            
            # Batch fetch missing durations/years for albums
            missing_metadata = [t for t in out if not t.duration or not t.year]
            if missing_metadata:
                a_meta = {}
                def _fetch_dz_album_meta_public(aid):
                    try:
                        a_data = self.session.get_album_public(aid)
                        if a_data:
                            return aid, {
                                'dur': a_data.get('duration'),
                                'year': str(a_data.get('release_date', ''))[:4] or None
                            }
                    except: pass
                    return aid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for aid, meta in executor.map(_fetch_dz_album_meta_public, [t.result_id for t in missing_metadata]):
                        if meta: a_meta[aid] = meta
                
                for t in missing_metadata:
                    if t.result_id in a_meta:
                        if not t.duration:
                            t.duration = int(a_meta[t.result_id]['dur']) if a_meta[t.result_id]['dur'] is not None else None
                        if not t.year:
                            t.year = a_meta[t.result_id]['year']

            return out

        if query_type is DownloadTypeEnum.artist:
            return [
                SearchResult(
                    result_id=str(i.get('id', '')),
                    name=i.get('ART_NAME') or i.get('name', ''),
                    image_url=(i.get('ART_PICTURE') and self.get_image_url(i['ART_PICTURE'], ImageType.artist, ImageFileTypeEnum.jpg, 56, 80)) or (i.get('picture_medium') or i.get('picture_small') or '').strip() or None,
                    extra_kwargs={'artist_name': i.get('ART_NAME') or i.get('name', '')},
                )
                for i in data
            ]

        if query_type is DownloadTypeEnum.playlist:
            out = []
            for i in data:
                name = i.get('TITLE') or i.get('title', '')
                artists = [(i.get('PARENT_USERNAME') or (i.get('user') or {}).get('name', ''))]
                year = str(i.get('creation_date') or i.get('DATE_ADD') or '')[:4] or None
                image_url = (i.get('PLAYLIST_PICTURE') or i.get('picture_medium') or i.get('picture_small') or '').strip() or None
                nb = i.get('NB_SONG') or i.get('nb_tracks', 0)
                additional = [f"1 track" if nb == 1 else f"{nb} tracks"]
                
                # Try to get duration from initial search results if available
                duration = i.get('DURATION') or i.get('duration')
                if duration is not None:
                    duration = str(duration)
                
                out.append(SearchResult(
                    result_id=str(i.get('id') or i.get('PLAYLIST_ID', '')),
                    name=name,
                    artists=artists,
                    year=year,
                    image_url=image_url,
                    additional=additional,
                    duration=duration
                ))

            # Batch fetch missing durations for playlists
            missing_durations = [t for t in out if not t.duration]
            if missing_durations:
                p_durs = {}
                def _fetch_dz_playlist_duration(pid):
                    try:
                        p_data = self.session.get_playlist_public(pid)
                        if p_data and p_data.get('duration'):
                            return pid, p_data['duration']
                    except: pass
                    return pid, None

                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                    for pid, dur in executor.map(_fetch_dz_playlist_duration, [t.result_id for t in missing_durations]):
                        if dur: p_durs[pid] = dur
                
                for t in missing_durations:
                    if t.result_id in p_durs:
                        t.duration = p_durs[t.result_id]

            return out

        return []

    def get_image_url(self, md5, img_type: ImageType, file_type: ImageFileTypeEnum, res, compression):
        if res > 3000:
            res = 3000

        filename = {
            ImageFileTypeEnum.jpg: f'{res}x0-000000-{compression}-0-0.jpg',
            ImageFileTypeEnum.png: f'{res}x0-none-100-0-0.png'
        }[file_type]

        return f'https://cdn-images.dzcdn.net/images/{img_type.name}/{md5}/{filename}'

    def check_sub(self):
        if not self.disable_subscription_check and (self.format not in self.session.available_formats):
            print('Deezer: quality set in the settings is not accessible by the current subscription')
