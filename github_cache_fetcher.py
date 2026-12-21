import asyncio
import json
import os
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

import requests

CACHE_TTL_SECONDS = 3600
# After a failed refresh, keep serving the previous copy and retry after this long
FAILURE_RETRY_SECONDS = 120
SNAPSHOT_CACHE_SIZE = 64
# Runs-archive shards downloaded at once when (re)building verified counts
SHARD_FETCH_CONCURRENCY = 8
RUNS_ARCHIVE_DIR = 'time-travel-cache/'

# speedrun.com games in the FastSnakeStats runs archive: key -> (game id, url slug)
SRC_GAMES = {
    'main': ('o1y9pyk6', 'snake_game'),
    'ce': ('9dow0go1', 'snake_game_ce'),
}


def _updated_stamp(data: Optional[Dict]) -> str:
    if not data:
        return ''
    meta = data.get('meta') or {}
    return str(meta.get('lastUpdated') or data.get('lastUpdated') or '')


def run_src_game(record: Dict) -> str:
    """'main' or 'ce': explicit game field, else the speedrun.com link, else the source tag."""
    game = str(record.get('game') or record.get('gameId') or '').lower()
    for key, ids in SRC_GAMES.items():
        if game and game in ids:
            return key
    link = str(record.get('weblink') or '').lower()
    for key, (_game_id, slug) in SRC_GAMES.items():
        if f'/{slug}/' in link:
            return key
    return 'ce' if str(record.get('source') or '').lower() == 'ce' else 'main'


def _is_verified(record: Dict) -> bool:
    status = record.get('status')
    if isinstance(status, dict):
        status = status.get('status')
    return status is None or str(status).lower() == 'verified'


def _user_name(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        value = value.get('name') or (value.get('names') or {}).get('international')
    value = str(value).strip() if value else ''
    return value or None


def run_examiner(record: Dict) -> Tuple[Optional[str], Optional[str]]:
    """(examiner key, examiner name) of a run; the key is the speedrun.com user id when known."""
    examiner = record.get('examiner')
    status = record.get('status')
    if examiner is None and isinstance(status, dict):
        examiner = status.get('examiner')
    name = _user_name(record.get('examinerName'))
    if isinstance(examiner, dict):
        name = name or _user_name(examiner)
        examiner = examiner.get('id')
    key = str(examiner).strip() if examiner else ''
    return (key or name or None), name


def classify_shard_runs(shard: Dict) -> Dict[str, Dict]:
    """Verified runs of one runs-archive shard plus the user names it reveals.

    {'runs': {run id: (game key, examiner key or None)},
     'examinerNames': {examiner key: name}, 'playerNames': {player id: name}}
    """
    runs = (shard or {}).get('runs') or {}
    records = runs.values() if isinstance(runs, dict) else runs
    classified: Dict[str, Tuple[str, Optional[str]]] = {}
    examiner_names: Dict[str, str] = {}
    player_names: Dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict) or not record.get('id') or not _is_verified(record):
            continue
        examiner, name = run_examiner(record)
        if examiner and name:
            examiner_names[examiner] = name
        player_id, player_name = record.get('playerId'), record.get('playerName')
        if player_id and player_name and not record.get('guest'):
            player_names[str(player_id)] = str(player_name)
        classified[str(record['id'])] = (run_src_game(record), examiner)
    return {'runs': classified, 'examinerNames': examiner_names, 'playerNames': player_names}


def _activity_player_key(record: Dict) -> Optional[str]:
    player_id = record.get('playerId')
    if player_id and not record.get('guest'):
        return str(player_id)
    name = str(record.get('playerName') or '').strip()
    if name:
        return f"guest:{name.lower()}"
    return None


def classify_shard_activity(shard: Dict) -> Dict[str, Tuple[str, Optional[str]]]:
    """Submitted board runs of one archive shard: run id -> (category key, player key)."""
    runs = (shard or {}).get('runs') or {}
    records = runs.values() if isinstance(runs, dict) else runs
    classified: Dict[str, Tuple[str, Optional[str]]] = {}
    for record in records:
        if not isinstance(record, dict) or not record.get('id'):
            continue
        category = str(record.get('category') or '').strip()
        if category.count('|') != 4:
            continue
        classified[str(record['id'])] = (category, _activity_player_key(record))
    return classified


def tally_category_activity(shards: Iterable[Dict[str, Tuple[str, Optional[str]]]]) -> Dict:
    """Submitted-run and distinct-player counts per board and per game mode.

    A run listed in two shards counts once. Mode/total player counts are unions,
    not sums of per-board player counts.
    """
    merged: Dict[str, Tuple[str, Optional[str]]] = {}
    for shard in shards:
        merged.update(shard or {})

    categories: Dict[str, Dict[str, Any]] = {}
    modes: Dict[str, Dict[str, Any]] = {}
    all_players = set()
    for category, player in merged.values():
        cat = categories.get(category)
        if cat is None:
            cat = {'runs': 0, 'players': set()}
            categories[category] = cat
        cat['runs'] += 1
        mode = category.split('|')[3]
        mode_row = modes.get(mode)
        if mode_row is None:
            mode_row = {'runs': 0, 'players': set()}
            modes[mode] = mode_row
        mode_row['runs'] += 1
        if player:
            cat['players'].add(player)
            mode_row['players'].add(player)
            all_players.add(player)

    def freeze(rows: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
        return {
            key: {'runs': row['runs'], 'players': len(row['players'])}
            for key, row in rows.items()
        }

    return {
        'categories': freeze(categories),
        'modes': freeze(modes),
        'totalRuns': len(merged),
        'totalPlayers': len(all_players),
    }


def tally_verified(shards: Iterable[Dict[str, Dict]], index_examiners: Optional[Dict] = None) -> Dict:
    """Verified run counts per game and per examiner across shards (a run listed twice counts once).

    Examiner names come from the runs, then the index's `examiners` map, then the examiner's
    own runs as a player, else the raw id. Lists are [name, runs] sorted by most runs.
    """
    merged: Dict[str, Tuple[str, Optional[str]]] = {}
    examiner_names: Dict[str, str] = {}
    player_names: Dict[str, str] = {}
    for shard in shards:
        merged.update(shard.get('runs') or {})
        examiner_names.update(shard.get('examinerNames') or {})
        player_names.update(shard.get('playerNames') or {})
    for key, value in (index_examiners or {}).items() if isinstance(index_examiners, dict) else ():
        name = _user_name(value)
        if name:
            examiner_names.setdefault(str(key), name)

    counts: Dict[str, Any] = {key: 0 for key in SRC_GAMES}
    per_examiner: Dict[str, Dict[str, int]] = {key: {} for key in [*SRC_GAMES, 'both']}
    unexamined = {key: 0 for key in [*SRC_GAMES, 'both']}
    for game, examiner in merged.values():
        counts[game] = counts.get(game, 0) + 1
        for scope in (game, 'both'):
            if examiner:
                per_examiner[scope][examiner] = per_examiner[scope].get(examiner, 0) + 1
            else:
                unexamined[scope] += 1
    counts['total'] = len(merged)

    def name_of(key: str) -> str:
        return examiner_names.get(key) or player_names.get(key) or key

    counts['examiners'] = {
        scope: sorted(
            ([name_of(key), n] for key, n in tallies.items()),
            key=lambda row: (-row[1], row[0].lower()),
        )
        for scope, tallies in per_examiner.items()
    }
    counts['unexamined'] = unexamined
    return counts


def _safe_shard_path(path: Any) -> bool:
    return (
        isinstance(path, str)
        and path.startswith(RUNS_ARCHIVE_DIR)
        and path.endswith('.json')
        and '..' not in path.split('/')
    )


class GitHubCacheFetcher:
    """Fetches world records from FastSnakeStats runs-derived WR timelines."""

    def __init__(self):
        self.base_url = 'https://raw.githubusercontent.com/DarkSnakeGang/FastSnakeStats/refs/heads/main'
        self.runs_dates_url = f"{self.base_url}/time-travel-cache/metadata/available-dates-runs.json"
        self.timelines_url = f"{self.base_url}/time-travel-cache/runs-derived/wr-timelines.json"
        self.player_stats_url = f"{self.base_url}/time-travel-cache/metadata/player-stats.json"
        self.statistics_explorer_url = f"{self.base_url}/time-travel-cache/metadata/statistics-explorer.json"
        self.mastery_challenge_url = f"{self.base_url}/time-travel-cache/metadata/mastery-challenge.json"
        self.chronicle_url = f"{self.base_url}/time-travel-cache/metadata/chronicle.json"
        self.runs_archive_index_url = f"{self.base_url}/time-travel-cache/metadata/runs-archive-index.json"
        # Sibling FastSnakeStats checkout used when GitHub lags
        self._local_fss_root = os.path.normpath(os.path.join(
            os.path.dirname(__file__),
            '..',
            'FastSnakeStats',
            'time-travel-cache',
        ))
        self._local_runs_dates_path = os.path.join(
            self._local_fss_root, 'metadata', 'available-dates-runs.json'
        )
        self._local_timelines_path = os.path.join(
            self._local_fss_root, 'runs-derived', 'wr-timelines.json'
        )
        self._local_statistics_explorer_path = os.path.join(
            self._local_fss_root, 'metadata', 'statistics-explorer.json'
        )
        self._local_mastery_challenge_path = os.path.join(
            self._local_fss_root, 'metadata', 'mastery-challenge.json'
        )
        self._local_chronicle_path = os.path.join(
            self._local_fss_root, 'metadata', 'chronicle.json'
        )
        self._local_runs_archive_index_path = os.path.join(
            self._local_fss_root, 'metadata', 'runs-archive-index.json'
        )
        # shard path -> {'stamp', 'runs': {run id: game key}}; only changed shards re-download
        self._verified_shards: Dict[str, Dict[str, Any]] = {}
        # shard path -> {'stamp', 'runs': {run id: (category, player key)}}
        self._activity_shards: Dict[str, Dict[str, Any]] = {}
        # name -> {'data', 'expires' (monotonic seconds), 'loads' (attempt counter)}
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        # date -> derived day snapshot, valid for `_snapshots_source` only
        self._snapshots: "OrderedDict[str, Dict]" = OrderedDict()
        self._snapshots_source: Optional[Dict] = None

    def _load_local_json(self, path: str) -> Optional[Dict]:
        if not os.path.isfile(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                return json.load(handle)
        except Exception as error:
            print(f'Error reading local JSON {path}: {error}')
            return None

    async def _load_local_json_async(self, path: str) -> Optional[Dict]:
        return await asyncio.to_thread(self._load_local_json, path)

    @staticmethod
    def _get_json_blocking(url: str, timeout: float) -> Optional[Dict]:
        response = requests.get(url, timeout=timeout)
        if not response.ok:
            print(f'GitHub fetch failed ({response.status_code}): {url}')
            return None
        return response.json()

    async def _fetch_remote_json(self, url: str, timeout: float) -> Optional[Dict]:
        try:
            return await asyncio.to_thread(self._get_json_blocking, url, timeout)
        except Exception as error:
            print(f'Error fetching {url}: {error}')
            return None

    async def _cached(
        self,
        name: str,
        loader: Callable[[], Awaitable[Optional[Dict]]],
        force_refresh: bool = False,
    ) -> Optional[Dict]:
        """Serve `name` from memory; reload at most once at a time, backing off on failure."""
        entry = self._cache.get(name)
        if not force_refresh and entry and time.monotonic() < entry['expires']:
            return entry['data']
        seen = entry['loads'] if entry else 0

        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            entry = self._cache.get(name)
            loads = entry['loads'] if entry else 0
            if loads != seen:
                return entry['data']
            try:
                data = await loader()
            except Exception as error:
                print(f'Error loading {name}: {error}')
                data = None
            now = time.monotonic()
            if data is None:
                previous = entry['data'] if entry else None
                self._cache[name] = {
                    'data': previous,
                    'expires': now + FAILURE_RETRY_SECONDS,
                    'loads': loads + 1,
                }
                return previous
            self._cache[name] = {
                'data': data,
                'expires': now + CACHE_TTL_SECONDS,
                'loads': loads + 1,
            }
            return data

    async def _load_fresher(
        self, local_path: str, url: str, timeout: float, valid: Callable[[Dict], bool]
    ) -> Optional[Dict]:
        """Load local sibling + GitHub copies and keep whichever was updated last."""
        local, remote = await asyncio.gather(
            self._load_local_json_async(local_path),
            self._fetch_remote_json(url, timeout),
        )
        local = local if local and valid(local) else None
        remote = remote if remote and valid(remote) else None
        if local and remote:
            return local if _updated_stamp(local) > _updated_stamp(remote) else remote
        return remote or local

    async def _get_runs_dates(self, force_refresh: bool = False) -> Optional[Dict]:
        """available-dates-runs.json (fresher of local sibling / GitHub)."""
        return await self._cached(
            'runs_dates',
            lambda: self._load_fresher(
                self._local_runs_dates_path,
                self.runs_dates_url,
                15,
                lambda d: bool(d.get('availableDates')),
            ),
            force_refresh,
        )

    @staticmethod
    def _index_run_first_seen(timelines: Dict) -> Dict:
        """Attach run id -> first timeline date, used as the run's real date."""
        first_seen: Dict[str, str] = {}
        for timeline in ((timelines or {}).get('boards') or {}).values():
            for event in timeline or []:
                day = event.get('d')
                if not day:
                    continue
                for run in event.get('runs') or []:
                    run_id = run.get('id')
                    if run_id and run_id not in first_seen:
                        first_seen[run_id] = day
        timelines['_runFirstSeen'] = first_seen
        return timelines

    async def _load_timelines_fresh(self) -> Optional[Dict]:
        print('Loading runs-derived WR timelines...')
        data = await self._load_fresher(
            self._local_timelines_path,
            self.timelines_url,
            120,
            lambda d: bool(d.get('boards')),
        )
        if not data:
            print('WR timelines not available')
            return None
        return await asyncio.to_thread(self._index_run_first_seen, data)

    async def _get_timelines(self, force_refresh: bool = False) -> Optional[Dict]:
        """wr-timelines.json (fresher of local sibling / GitHub)."""
        return await self._cached('timelines', self._load_timelines_fresh, force_refresh)

    async def refresh_world_records(self) -> None:
        """Force-reload dates + timelines (used before WR watch probes)."""
        await self._get_runs_dates(force_refresh=True)
        await self._get_timelines(force_refresh=True)

    @staticmethod
    def _wr_as_of(timeline: List[Dict], date: str) -> List[Dict]:
        """Binary-search last timeline event with d <= date; return its runs."""
        if not timeline:
            return []
        lo = 0
        hi = len(timeline) - 1
        best = -1
        while lo <= hi:
            mid = (lo + hi) >> 1
            if timeline[mid].get('d', '') <= date:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best < 0:
            return []
        return timeline[best].get('runs') or []

    def _build_derived_day(self, timelines: Dict, date: str) -> Dict:
        """Expand compact timeline runs into daily-cache-compatible records."""
        boards = (timelines or {}).get('boards') or {}
        first_seen = (timelines or {}).get('_runFirstSeen') or {}
        records: Dict[str, Any] = {}
        for category, timeline in boards.items():
            top = self._wr_as_of(timeline or [], date)
            parts = category.split('|')
            count_part = parts[4] if len(parts) > 4 else ''
            settings_count = (
                'H' if count_part == 'High Score'
                else str(count_part or '').replace(' Apples', '')
            )
            records[category] = {
                'success': len(top) > 0,
                'settings': [
                    parts[0] if len(parts) > 0 else '',
                    parts[1] if len(parts) > 1 else '',
                    parts[2] if len(parts) > 2 else '',
                    0,
                    settings_count,
                ],
                'runs': [
                    self._expand_compact_run(run, first_seen.get(run.get('id')) or date)
                    for run in top
                ],
            }
        return {
            'date': date,
            'timestamp': datetime.utcnow().isoformat() + 'Z',
            'source': 'runs-derived',
            'records': records,
        }

    @staticmethod
    def _expand_compact_run(run: Dict, date: str) -> Dict:
        """Expand a compact timeline run into SRC-like run shape."""
        is_guest = bool(run.get('g')) or str(run.get('p', '')).startswith('guest:')
        name_style = run.get('ns') or {
            'style': 'solid',
            'color': {'dark': '#9e9e9e', 'light': '#9e9e9e'},
        }
        if is_guest:
            player = {
                'rel': 'guest',
                'name': run.get('n'),
                'name-style': name_style,
            }
        else:
            player = {
                'rel': 'user',
                'id': run.get('p'),
                'names': {'international': run.get('n')},
                'weblink': f"https://www.speedrun.com/user/{run.get('p')}",
                'name-style': run.get('ns') or None,
            }
        return {
            'id': run.get('id'),
            'date': date,
            'weblink': run.get('w'),
            'times': {
                'primary': run.get('t'),
                'primary_t': run.get('pt'),
            },
            'players': {'data': [player]},
            'values': {},
        }

    async def get_most_recent_date(self) -> Optional[str]:
        """Get the most recent available date from runs-derived metadata"""
        try:
            metadata = await self._get_runs_dates()
            if metadata and metadata.get('availableDates'):
                return metadata['availableDates'][-1]
            print('Runs-derived dates metadata not available')
        except Exception as error:
            print(f'Error fetching most recent date: {error}')
        return None

    async def is_date_available(self, date: str) -> bool:
        """Check if a specific date is available in runs-derived cache"""
        try:
            dates = await self.get_available_dates()
            return date in dates
        except Exception as error:
            print(f'Error checking date availability: {error}')
            return False

    async def fetch_cache_for_date(self, date: str) -> Optional[Dict]:
        """Build (memoized) day snapshot from runs-derived WR timelines"""
        try:
            timelines = await self._get_timelines()
            if not timelines:
                print(f"WR timelines unavailable; cannot build snapshot for {date}")
                return None
            if self._snapshots_source is not timelines:
                self._snapshots.clear()
                self._snapshots_source = timelines
            snapshot = self._snapshots.get(date)
            if snapshot is not None:
                self._snapshots.move_to_end(date)
                return snapshot
            snapshot = await asyncio.to_thread(self._build_derived_day, timelines, date)
            if self._snapshots_source is timelines:
                self._snapshots[date] = snapshot
            while len(self._snapshots) > SNAPSHOT_CACHE_SIZE:
                self._snapshots.popitem(last=False)
            return snapshot
        except Exception as error:
            print(f"Error building runs-derived cache for {date}: {error}")
            return None
    
    def convert_cache_format(self, github_cache: Dict, target_date: str) -> Optional[Dict]:
        """Convert GitHub cache format to the format expected by the app"""
        if not github_cache or 'records' not in github_cache:
            return None
        
        converted_data = {}
        
        # Convert each record from GitHub format to app format
        for key, record in github_cache['records'].items():
            if record.get('success') and record.get('runs') and isinstance(record['runs'], list):
                # The runs are already in the correct format from our script
                # Just ensure they have the right structure
                converted_runs = []
                for run in record['runs']:
                    # Check if this is already in the correct format
                    if (run.get('players') and run['players'].get('data') and 
                        isinstance(run['players']['data'], list) and len(run['players']['data']) > 0):
                        # Already in correct format, return as is
                        converted_run = {
                            'times': run.get('times', {}),
                            'date': run.get('date', target_date),
                            'id': run.get('id', ''),
                            'weblink': run.get('weblink', ''),
                            'players': run['players'],
                            'values': run.get('values', {})
                        }
                        converted_runs.append(converted_run)
                    else:
                        # Handle legacy format (if any)
                        print(f"Legacy format detected for run {run.get('id', 'unknown')}, skipping")
                
                converted_data[key] = converted_runs
            else:
                # Handle empty results
                converted_data[key] = []
        
        return converted_data
    
    async def fetch_current_world_records(self) -> Optional[Dict]:
        """Fetch world records for current settings (most recent available data)"""
        most_recent_date = await self.get_most_recent_date()
        if not most_recent_date:
            print('No GitHub cache available')
            return None
        
        cache_data = await self.fetch_cache_for_date(most_recent_date)
        if not cache_data:
            print('Failed to fetch GitHub cache')
            return None
        
        return self.convert_cache_format(cache_data, most_recent_date)
    
    async def fetch_world_records_for_date(self, date: str) -> Optional[Dict]:
        """Fetch world records for a specific date"""
        # Don't check metadata - just try to fetch the cache directly
        cache_data = await self.fetch_cache_for_date(date)
        if not cache_data:
            print(f"Failed to fetch GitHub cache for {date}")
            return None
        
        return self.convert_cache_format(cache_data, date)
    
    async def get_available_dates(self) -> List[str]:
        """Get available dates from runs-derived metadata"""
        try:
            metadata = await self._get_runs_dates()
            if not metadata:
                return []
            return metadata.get('availableDates', [])
        except Exception as error:
            print(f'Error fetching available dates: {error}')
            return []

    async def get_complete_year_months(self) -> List[str]:
        """Return YYYY-MM months with a full calendar of runs-derived dates.

        Computed on the fly from available-dates-runs.json — no hardcoded month list.
        A month is complete only when every day 1..N is present (so the current
        partial month and any gap months are excluded automatically).
        """
        from calendar import monthrange

        dates = await self.get_available_dates()
        if not dates:
            return []

        days_by_month: Dict[str, set] = {}
        for day in dates:
            if len(day) < 10:
                continue
            ym = day[:7]
            try:
                days_by_month.setdefault(ym, set()).add(int(day[8:10]))
            except ValueError:
                continue

        complete: List[str] = []
        for ym, days in days_by_month.items():
            try:
                year, month = map(int, ym.split('-'))
                expected = monthrange(year, month)[1]
            except ValueError:
                continue
            if set(range(1, expected + 1)).issubset(days):
                complete.append(ym)

        complete.sort(reverse=True)
        return complete

    async def is_year_month_complete(self, year_month: str) -> bool:
        """True if FastSnakeStats currently has every day of YYYY-MM."""
        if not year_month:
            return False
        complete = await self.get_complete_year_months()
        return year_month in complete
    
    async def is_github_cache_available(self) -> bool:
        """Check if runs-derived cache is accessible"""
        try:
            metadata = await self._get_runs_dates()
            return bool(metadata and metadata.get('availableDates'))
        except Exception as error:
            print(f'Error checking GitHub cache availability: {error}')
            return False
    
    async def get_cache_stats(self) -> Optional[Dict]:
        """Get cache statistics from runs-derived metadata"""
        try:
            metadata = await self._get_runs_dates()
            if not metadata:
                return None

            date_range = metadata.get('dateRange') or {}
            # Normalize earliest/latest (runs-derived) alongside legacy start/end
            normalized_range = {
                'start': date_range.get('start') or date_range.get('earliest'),
                'end': date_range.get('end') or date_range.get('latest'),
                'earliest': date_range.get('earliest') or date_range.get('start'),
                'latest': date_range.get('latest') or date_range.get('end'),
            } if date_range else None

            return {
                'totalDates': metadata.get('totalDates', 0),
                'dateRange': normalized_range,
                'lastUpdated': metadata.get('lastUpdated'),
                'source': metadata.get('source', 'runs-derived'),
            }
        except Exception as error:
            print(f'Error fetching cache stats: {error}')
            return None

    async def fetch_player_stats_metadata(self, force_refresh: bool = False) -> Optional[Dict]:
        """Fetch player peak-stats metadata (cached in memory for 1 hour)."""
        return await self._cached(
            'player_stats',
            lambda: self._fetch_remote_json(self.player_stats_url, 20),
            force_refresh,
        )

    async def search_player_names(self, query: str, limit: int = 25) -> List[str]:
        """Player names from player-stats.json (startswith, then contains)."""
        metadata = await self.fetch_player_stats_metadata()
        if not metadata or not metadata.get('players'):
            return []

        players = [p for p in metadata['players'] if p.get('name')]
        needle = (query or '').lower().strip()
        if needle:
            players = [
                p for p in players if needle in (p.get('name') or '').lower()
            ]
            players.sort(
                key=lambda p: (
                    0 if (p.get('name') or '').lower().startswith(needle) else 1,
                    -(p.get('totalRecords') or 0),
                    (p.get('name') or '').lower(),
                )
            )
        else:
            players.sort(
                key=lambda p: (-(p.get('totalRecords') or 0), (p.get('name') or '').lower())
            )

        names: List[str] = []
        seen = set()
        for player in players:
            name = player.get('name') or ''
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            names.append(name)
            if len(names) >= limit:
                break
        return names

    async def get_player_peak_stats(self, player_name: str) -> Optional[Dict]:
        """Look up peak records / peak percentage for a player (case-insensitive)."""
        metadata = await self.fetch_player_stats_metadata()
        if not metadata or not metadata.get('players'):
            return None

        needle = player_name.lower().strip()
        for player in metadata['players']:
            name = player.get('name') or ''
            if name.lower() == needle:
                return {
                    'id': player.get('id'),
                    'name': name,
                    'totalRecords': player.get('totalRecords'),
                    'totalDates': player.get('totalDates'),
                    'peakRecords': player.get('peakRecords'),
                    'peakPercentage': player.get('peakPercentage'),
                    'latest': player.get('latest'),
                    'lastUpdated': metadata.get('lastUpdated'),
                }
        return None

    async def get_player_longevity_best(
        self, player_id: Optional[str] = None, player_name: Optional[str] = None
    ) -> Optional[Dict]:
        """Best all-time and still-standing holds for a player."""
        if not player_id and not player_name:
            return None

        career = await self.get_player_career(player_id=player_id, player_name=player_name)
        if career and (career.get('bestAll') or career.get('bestStanding')):
            return {
                'allTime': career.get('bestAll'),
                'standing': career.get('bestStanding'),
            }

        explorer = await self.fetch_statistics_explorer()
        if not explorer:
            return None

        progression = explorer.get('progression') or {}
        latest = ((explorer.get('meta') or {}).get('dateRange') or {}).get('latest')
        if not latest:
            latest = datetime.utcnow().strftime('%Y-%m-%d')

        name_lower = (player_name or '').lower().strip()
        best_all = None
        best_standing = None

        for category, flips in progression.items():
            if not flips:
                continue
            for i, flip in enumerate(flips):
                fid = flip.get('i')
                fname = (flip.get('n') or '').lower()
                if player_id and fid == player_id:
                    matched = True
                elif name_lower and fname == name_lower:
                    matched = True
                else:
                    matched = False
                if not matched:
                    continue

                start = flip.get('d')
                if not start:
                    continue
                next_flip = flips[i + 1] if i + 1 < len(flips) else None
                next_date = next_flip.get('d') if next_flip else None
                if next_date:
                    end = next_date
                    still_standing = False
                else:
                    end = latest
                    still_standing = True
                try:
                    days = (
                        datetime.fromisoformat(end).date()
                        - datetime.fromisoformat(start).date()
                    ).days
                except ValueError:
                    continue

                row = {
                    'category': category,
                    'playerId': fid,
                    'playerName': flip.get('n') or player_name or 'Unknown',
                    'time': flip.get('t') or '',
                    'weblink': flip.get('w'),
                    'start': start,
                    'end': end,
                    'days': days,
                    'stillStanding': still_standing,
                }
                if best_all is None or days > best_all['days']:
                    best_all = row
                if still_standing and (best_standing is None or days > best_standing['days']):
                    best_standing = row

        return {'allTime': best_all, 'standing': best_standing}

    async def get_player_career(
        self, player_id: Optional[str] = None, player_name: Optional[str] = None
    ) -> Optional[Dict]:
        """Look up explorer career row for a player (WR-days, holds, best longevity)."""
        if not player_id and not player_name:
            return None
        explorer = await self.fetch_statistics_explorer()
        if not explorer:
            return None
        rows = explorer.get('career') or []
        if not rows:
            return None

        name_lower = (player_name or '').lower().strip()
        for row in rows:
            if player_id and row.get('playerId') == player_id:
                return row
            if name_lower and (row.get('playerName') or '').lower() == name_lower:
                return row
        return None

    async def get_player_improving(
        self, player_id: Optional[str] = None, player_name: Optional[str] = None
    ) -> Optional[Dict[str, Dict]]:
        """Improving deltas for a player across explorer windows."""
        if not player_id and not player_name:
            return None
        explorer = await self.fetch_statistics_explorer()
        if not explorer or not explorer.get('improving'):
            return None

        name_lower = (player_name or '').lower().strip()
        found: Dict[str, Dict] = {}
        for window, rows in (explorer.get('improving') or {}).items():
            for row in rows or []:
                if player_id and row.get('playerId') == player_id:
                    found[window] = row
                    break
                if name_lower and (row.get('playerName') or '').lower() == name_lower:
                    found[window] = row
                    break
        return found or None

    def _load_local_statistics_explorer(self) -> Optional[Dict]:
        """Load sibling FastSnakeStats explorer JSON when present."""
        return self._load_local_json(self._local_statistics_explorer_path)

    def _prefer_explorer_with_career(self, remote: Optional[Dict]) -> Optional[Dict]:
        """Prefer local explorer when it has career data GitHub does not yet."""
        local = self._load_local_statistics_explorer()
        if not local:
            return remote
        local_has_career = bool(local.get('career'))
        remote_has_career = bool(remote and remote.get('career'))
        if local_has_career and not remote_has_career:
            return local
        if not remote:
            return local
        local_ver = ((local.get('meta') or {}).get('analyzerVersion') or 0)
        remote_ver = ((remote.get('meta') or {}).get('analyzerVersion') or 0)
        if local_has_career and local_ver > remote_ver:
            return local
        return remote

    async def _load_statistics_explorer(self) -> Optional[Dict]:
        remote = await self._fetch_remote_json(self.statistics_explorer_url, 60)
        return await asyncio.to_thread(self._prefer_explorer_with_career, remote)

    async def fetch_statistics_explorer(self, force_refresh: bool = False) -> Optional[Dict]:
        """Fetch statistics-explorer metadata (cached in memory for 1 hour)."""
        return await self._cached(
            'statistics_explorer', self._load_statistics_explorer, force_refresh
        )

    async def get_progression(self, settings_key: str) -> Optional[List[Dict]]:
        """Get WR progression timeline for a category key."""
        data = await self.fetch_statistics_explorer()
        if not data or not data.get('progression'):
            return None
        series = data['progression'].get(settings_key)
        return series if series else None

    async def get_longevity(self, mode: str = 'standing') -> Optional[List[Dict]]:
        """Get longevity list (`all` or `standing`)."""
        data = await self.fetch_statistics_explorer()
        if not data or not data.get('longevity'):
            return None
        key = 'standing' if mode == 'standing' else 'all'
        return data['longevity'].get(key) or []

    async def get_improving(self, window: str = '30d') -> Optional[List[Dict]]:
        """Get improving players for a window (`7d`, `30d`, `90d`, `365d`)."""
        data = await self.fetch_statistics_explorer()
        if not data or not data.get('improving'):
            return None
        return data['improving'].get(window) or []

    async def get_contested(self) -> Optional[List[Dict]]:
        """Get most contested categories."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('contested') or []

    async def get_popularity(self) -> Optional[List[Dict]]:
        """Get most popular categories by unique holders."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('popularity') or []

    async def get_stale(self) -> Optional[List[Dict]]:
        """Get least-flipped / stalest held categories."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('stale') or []

    async def get_career(self) -> Optional[List[Dict]]:
        """Get career WR-days leaderboard rows."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('career') or []

    async def get_unicorns(self) -> Optional[List[Dict]]:
        """Get Lottery-tier unicorn holds (present and past)."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('unicorns') or []

    async def get_legends(self) -> Optional[List[Dict]]:
        """Get Mythic-tier legend holds (present and past)."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('legends') or []

    async def get_unheld(self, tier: Optional[str] = None) -> Optional[Dict]:
        """Get never-held categories (optional difficulty tier filter)."""
        data = await self.fetch_statistics_explorer()
        if not data or not data.get('unheld'):
            return None

        unheld = data['unheld']
        rows = list(unheld.get('rows') or [])
        if tier:
            rows = [row for row in rows if (row.get('tier') or '') == tier]

        return {
            'tiers': unheld.get('tiers') or [],
            'total': unheld.get('total', len(unheld.get('rows') or [])),
            'shown': len(rows),
            'tier': tier,
            'rows': rows,
        }

    async def get_activity_heatmap(self) -> Optional[List[Dict]]:
        """Get daily activity heatmap entries."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('activityHeatmap') or []

    async def get_countries(self) -> Optional[List[Dict]]:
        """Get country aggregate leaderboard rows from the explorer."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('countries') or []

    async def get_player_countries(self) -> Optional[Dict]:
        """Get playerId → countryCode map from the explorer."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('playerCountries') or {}

    async def get_country_names(self) -> Optional[Dict]:
        """Get countryCode → display name map from the explorer."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('countryNames') or {}

    async def get_explorer_meta(self) -> Optional[Dict]:
        """Get statistics-explorer meta (lastUpdated, dateRange, analyzerVersion)."""
        data = await self.fetch_statistics_explorer()
        if not data:
            return None
        return data.get('meta') or {}

    def _load_local_mastery_challenge(self) -> Optional[Dict]:
        return self._load_local_json(self._local_mastery_challenge_path)

    def _prefer_mastery_challenge(self, remote: Optional[Dict]) -> Optional[Dict]:
        """Prefer local mastery JSON when it is newer than GitHub."""
        local = self._load_local_mastery_challenge()
        if not local:
            return remote
        if not remote:
            return local
        local_updated = ((local.get('meta') or {}).get('lastUpdated') or '')
        remote_updated = ((remote.get('meta') or {}).get('lastUpdated') or '')
        if local_updated and local_updated > remote_updated:
            return local
        local_seen = ((local.get('meta') or {}).get('seenRuns') or 0)
        remote_seen = ((remote.get('meta') or {}).get('seenRuns') or 0)
        if local_seen > remote_seen:
            return local
        return remote

    async def _load_mastery_challenge(self) -> Optional[Dict]:
        remote = await self._fetch_remote_json(self.mastery_challenge_url, 30)
        return await asyncio.to_thread(self._prefer_mastery_challenge, remote)

    async def fetch_mastery_challenge(self, force_refresh: bool = False) -> Optional[Dict]:
        """Fetch mastery-challenge metadata (cached in memory for 1 hour)."""
        return await self._cached(
            'mastery_challenge', self._load_mastery_challenge, force_refresh
        )

    async def get_mastery_player(
        self, player_id: Optional[str] = None, player_name: Optional[str] = None
    ) -> Optional[Dict]:
        """Look up a player's mastery entry by id or name."""
        data = await self.fetch_mastery_challenge()
        if not data:
            return None
        by_player = data.get('byPlayer') or {}
        if player_id and player_id in by_player:
            entry = dict(by_player[player_id])
            entry['playerId'] = player_id
            return entry
        name_lower = (player_name or '').lower().strip()
        if not name_lower:
            return None
        for pid, entry in by_player.items():
            if (entry.get('playerName') or '').lower() == name_lower:
                out = dict(entry)
                out['playerId'] = pid
                return out
        return None

    def _load_local_chronicle(self) -> Optional[Dict]:
        return self._load_local_json(self._local_chronicle_path)

    def _prefer_chronicle(self, remote: Optional[Dict]) -> Optional[Dict]:
        """Prefer local chronicle JSON when it is newer than GitHub."""
        local = self._load_local_chronicle()
        if not local:
            return remote
        if not remote:
            return local
        local_updated = ((local.get('meta') or {}).get('lastUpdated') or '')
        remote_updated = ((remote.get('meta') or {}).get('lastUpdated') or '')
        if local_updated and local_updated > remote_updated:
            return local
        local_eras = ((local.get('meta') or {}).get('eraCount') or 0)
        remote_eras = ((remote.get('meta') or {}).get('eraCount') or 0)
        if local_eras > remote_eras:
            return local
        return remote

    async def _load_chronicle(self) -> Optional[Dict]:
        remote = await self._fetch_remote_json(self.chronicle_url, 60)
        return await asyncio.to_thread(self._prefer_chronicle, remote)

    async def fetch_chronicle(self, force_refresh: bool = False) -> Optional[Dict]:
        """Fetch chronicle metadata (cached in memory for 1 hour)."""
        return await self._cached('chronicle', self._load_chronicle, force_refresh)

    async def get_chronicle_era(self, date: Optional[str] = None) -> Optional[Dict]:
        """Get an era newspaper day (default: latest chronological loud day)."""
        data = await self.fetch_chronicle()
        if not data:
            return None
        eras = list(data.get('eras') or [])
        if not eras:
            return None
        eras_chrono = sorted(eras, key=lambda e: e.get('date') or '')
        if date:
            for era in eras_chrono:
                if era.get('date') == date:
                    return era
            return None
        defaults = (data.get('meta') or {}).get('defaults') or {}
        default_date = defaults.get('eraDate')
        if default_date:
            for era in eras_chrono:
                if era.get('date') == default_date:
                    return era
        return eras_chrono[-1] if eras_chrono else None

    async def get_chronicle_empire(
        self, player_id: Optional[str] = None, player_name: Optional[str] = None
    ) -> Optional[Dict]:
        """Look up a player's empire arc (default: top empire by peak drop)."""
        data = await self.fetch_chronicle()
        if not data:
            return None
        empires = list(data.get('empires') or [])
        if not empires:
            return None
        if player_id:
            for empire in empires:
                if empire.get('id') == player_id:
                    return empire
        name_lower = (player_name or '').lower().strip()
        if name_lower:
            for empire in empires:
                if (empire.get('name') or '').lower() == name_lower:
                    return empire
            return None
        defaults = (data.get('meta') or {}).get('defaults') or {}
        default_id = defaults.get('empireId')
        if default_id:
            for empire in empires:
                if empire.get('id') == default_id:
                    return empire
        return empires[0]

    async def get_chronicle_wars(self) -> Optional[List[Dict]]:
        """Get contested board war reels ranked by flips."""
        data = await self.fetch_chronicle()
        if not data:
            return None
        return list(data.get('wars') or [])

    async def get_chronicle_war(self, category: Optional[str] = None) -> Optional[Dict]:
        """Get one board war (default: top contested / meta default)."""
        wars = await self.get_chronicle_wars()
        if not wars:
            return None
        if category:
            for war in wars:
                if war.get('category') == category:
                    return war
            return None
        data = await self.fetch_chronicle()
        defaults = ((data or {}).get('meta') or {}).get('defaults') or {}
        default_cat = defaults.get('warCategory')
        if default_cat:
            for war in wars:
                if war.get('category') == default_cat:
                    return war
        return wars[0]

    async def get_chronicle_introductions(self) -> Optional[List[Dict]]:
        """First-seen settings (count/speed/size/mode/run) from runs archive."""
        data = await self.fetch_chronicle()
        if not data:
            return None
        return list(data.get('introductions') or [])

    async def _load_runs_archive_index(self) -> Tuple[Optional[Dict], bool]:
        """Fresher of local sibling / GitHub runs-archive index, and whether it's the local one."""
        local, remote = await asyncio.gather(
            self._load_local_json_async(self._local_runs_archive_index_path),
            self._fetch_remote_json(self.runs_archive_index_url, 30),
        )
        def valid(data: Any) -> bool:
            return isinstance(data, dict) and isinstance(data.get('shards'), list)

        local = local if valid(local) else None
        remote = remote if valid(remote) else None
        if local and (not remote or _updated_stamp(local) > _updated_stamp(remote)):
            return local, True
        return remote, False

    async def _load_runs_archive_shard(self, path: str, use_local: bool) -> Optional[Dict]:
        if use_local:
            local_path = os.path.join(os.path.dirname(self._local_fss_root), *path.split('/'))
            data = await self._load_local_json_async(local_path)
            if data is not None:
                return data
        return await self._fetch_remote_json(f'{self.base_url}/{path}', 60)

    async def _load_verified_counts(self) -> Optional[Dict]:
        index, use_local = await self._load_runs_archive_index()
        if not index:
            return None
        shards = [s for s in index['shards'] if isinstance(s, dict) and _safe_shard_path(s.get('path'))]
        index_stamp = _updated_stamp(index)
        slots = asyncio.Semaphore(SHARD_FETCH_CONCURRENCY)

        async def refresh(shard: Dict) -> bool:
            path = shard['path']
            stamp = str(shard.get('sha') or shard.get('updated') or shard.get('count') or index_stamp)
            cached = self._verified_shards.get(path)
            if cached and cached['stamp'] == stamp:
                return True
            async with slots:
                data = await self._load_runs_archive_shard(path, use_local)
            if not isinstance(data, dict):
                return cached is not None
            classified = await asyncio.to_thread(classify_shard_runs, data)
            self._verified_shards[path] = {'stamp': stamp, 'data': classified}
            return True

        loaded = await asyncio.gather(*(refresh(shard) for shard in shards))
        live = {shard['path'] for shard in shards}
        for path in list(self._verified_shards):
            if path not in live:
                del self._verified_shards[path]
        if shards and not any(loaded):
            return None
        counts = await asyncio.to_thread(
            tally_verified,
            [entry['data'] for path, entry in self._verified_shards.items() if path in live],
            index.get('examiners'),
        )
        return {
            **counts,
            'lastUpdated': index.get('lastUpdated') or '',
            'lastVerifyDate': index.get('lastVerifyDate') or '',
            'shards': len(shards),
            'missingShards': loaded.count(False),
        }

    async def get_verified_run_counts(self, force_refresh: bool = False) -> Optional[Dict]:
        """Verified speedrun.com runs per game from the FastSnakeStats runs archive.

        {'main', 'ce', 'total', 'examiners': {'main'|'ce'|'both': [[name, runs], ...]},
         'unexamined': {'main'|'ce'|'both': runs without an examiner}, 'lastUpdated',
         'lastVerifyDate', 'shards', 'missingShards'}
        """
        return await self._cached('verified_counts', self._load_verified_counts, force_refresh)

    async def _load_category_activity(self) -> Optional[Dict]:
        index, use_local = await self._load_runs_archive_index()
        if not index:
            return None
        shards = [
            s for s in index['shards']
            if isinstance(s, dict) and s.get('board') and _safe_shard_path(s.get('path'))
        ]
        index_stamp = _updated_stamp(index)
        slots = asyncio.Semaphore(SHARD_FETCH_CONCURRENCY)

        async def refresh(shard: Dict) -> bool:
            path = shard['path']
            stamp = str(shard.get('sha') or shard.get('updated') or shard.get('count') or index_stamp)
            cached = self._activity_shards.get(path)
            if cached and cached['stamp'] == stamp:
                return True
            async with slots:
                data = await self._load_runs_archive_shard(path, use_local)
            if not isinstance(data, dict):
                return cached is not None
            classified = await asyncio.to_thread(classify_shard_activity, data)
            self._activity_shards[path] = {'stamp': stamp, 'runs': classified}
            return True

        loaded = await asyncio.gather(*(refresh(shard) for shard in shards))
        live = {shard['path'] for shard in shards}
        for path in list(self._activity_shards):
            if path not in live:
                del self._activity_shards[path]
        if shards and not any(loaded):
            return None
        counts = await asyncio.to_thread(
            tally_category_activity,
            [entry['runs'] for path, entry in self._activity_shards.items() if path in live],
        )
        return {
            **counts,
            'lastUpdated': index.get('lastUpdated') or '',
            'lastVerifyDate': index.get('lastVerifyDate') or '',
            'indexTotalRuns': index.get('totalRuns') or 0,
            'shards': len(shards),
            'missingShards': loaded.count(False),
        }

    async def get_category_activity(self, force_refresh: bool = False) -> Optional[Dict]:
        """Submitted runs and distinct players per FastSnakeStats board and mode.

        Built from public runs-archive shards. {'categories': {key: {runs, players}},
        'modes': {mode: {runs, players}}, 'totalRuns', 'totalPlayers', 'lastUpdated',
        'lastVerifyDate', 'indexTotalRuns', 'shards', 'missingShards'}
        """
        return await self._cached('category_activity', self._load_category_activity, force_refresh)


# Create global instance
github_cache_fetcher = GitHubCacheFetcher()
