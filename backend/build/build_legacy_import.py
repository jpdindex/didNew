"""Legacy SQL import, metadata repair, and SQL-to-Firestore parity audit."""
from __future__ import annotations
import hashlib
import json
import argparse
import re
import time
import logging
import math
import pickle
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory, NamedTemporaryFile
from typing import Any, Callable, Iterator, TextIO
from google.api_core import retry as retries
from firebase_admin import firestore
from pydantic import ValidationError, BaseModel
from backend.system.system_firestore import BackendError, JpdDidData, PROJECT_ROOT
from backend.system.system_schema import (
    storage_contract_for_path,
    storage_field_expectation,
    CardDoc,
    MatchDoc,
    PathSnapshotDoc,
    PlayerStatsDoc,
    RecordDoc,
    RecordingDoc,
    storage_field_scope,
)

SUPPORTED_TABLES = {
    "ff_team", "ff_player", "ff_league", "ff_season", "ff_stadium", "ff_player_team",
    "ff_game", "ff_game_info", "ff_game_record", "ff_game_player", "ff_game_player_log",
    "ff_game_card", "ff_game_path", "ff_game_bap",
}


@dataclass(slots=True)
class ParsedTable:
    columns: list[str] | None
    rows: list[list[Any]]


@dataclass(frozen=True, slots=True)
class LegacyImportResult:
    matches_replaced: int
    documents_written: int
    records_written: int


ImportProgress = Callable[[str, int, int, int, int], None]
CHECKPOINT_DIRECTORY = Path(__file__).resolve().parents[1] / "data" / "legacy-import"
MAX_MATCH_ATTEMPTS = 3
IMPORTER_CHECKPOINT_VERSION = "legacy-source-order-v3"
SOURCE_ROW_INDEX = "__legacy_source_index"
logger = logging.getLogger(__name__)


def _log_import_memory(stage: str, gm_id: str | None = None) -> None:
    memory: dict[str, int] = {}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            field, _, value = line.partition(":")
            if field in {"VmRSS", "VmHWM"}:
                memory[field] = int(value.split()[0])
    except OSError:
        pass
    logger.info("SQL legacy import stage=%s match=%s rss_kib=%s process_peak_kib=%s",
                stage, gm_id, memory.get("VmRSS"), memory.get("VmHWM"))


def _sql_units(source: TextIO) -> Iterator[tuple[str, str]]:
    """Split outside quoted values, retaining at most one VALUES tuple.

    Dump INSERT statements can be hundreds of MB, even on a single line.
    Neither line reads nor statement reads bound their memory usage.
    """
    buffer: list[str] = []
    depth = 0
    quote = ""
    escaped = False
    line_comment = False
    block_comment = False
    previous = ""
    pending = ""
    # The sentinel gives the final real character the same lookahead handling
    # as every other character (including a closing quote/comment at EOF).
    for chunk in chain(iter(lambda: source.read(64 * 1024), ""), (" ",)):
        text = pending + chunk
        pending = text[-1:]
        for index, char in enumerate(text[:-1]):
            following = text[index + 1]
            if line_comment:
                if char == "\n":
                    line_comment = False
                    buffer.append(" ")
                continue
            if block_comment:
                if previous == "*" and char == "/":
                    block_comment = False
                    buffer.append(" ")
                previous = char
                continue
            if quote:
                buffer.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = ""
                continue
            if char == "#" or (char == "-" and following == "-"):
                line_comment = True
            elif char == "/" and following == "*":
                block_comment = True
                previous = ""
            elif char in {"'", '"', "`"}:
                quote = char
                buffer.append(char)
            elif char == "(":
                depth += 1
                buffer.append(char)
            elif char == ")":
                depth -= 1
                buffer.append(char)
            elif char == ";" or (char == "," and depth == 0):
                yield "".join(buffer).strip(), char
                buffer.clear()
            else:
                buffer.append(char)
    if pending:
        if pending == ";" and not quote and not line_comment and not block_comment:
            yield "".join(buffer).strip(), ";"
            buffer.clear()
        elif not line_comment and not block_comment:
            buffer.append(pending)
    if quote or depth or block_comment:
        raise BackendError("Incomplete SQL dump", 422, "legacy_sql_incomplete")
    if "".join(buffer).strip():
        yield "".join(buffer).strip(), ";"


class _LegacyDiskStage:
    """Index raw rows on disk so only one match is converted at a time."""

    def __init__(self, directory: Path) -> None:
        self.db = sqlite3.connect(directory / "rows.sqlite")
        self.db.execute("PRAGMA cache_size=-2048")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.execute("CREATE TABLE rows (name TEXT, ordinal INTEGER, gm TEXT, gi TEXT, payload BLOB)")
        self.columns: dict[str, list[str] | None] = {}

    def load(self, path: Path) -> None:
        header = re.compile(r"INSERT\s+INTO\s+`?(\w+)`?\s*(?:\(([^)]+)\))?\s*VALUES\s*", re.I)
        counts: Counter[str] = Counter()
        name: str | None = None
        with path.open(encoding="utf-8-sig") as source:
            for unit, delimiter in _sql_units(source):
                if match := header.match(unit):
                    name = match[1]
                    if match[2]:
                        self.columns[name] = [value.strip().strip("`") for value in match[2].split(",")]
                    unit = unit[match.end():]
                elif name is None:
                    self.columns.update({key: table.columns for key, table in parse_sql_dump(unit).items()})
                if name in SUPPORTED_TABLES and unit:
                    columns = self.columns.get(name)
                    if not columns:
                        raise BackendError(f"SQL dump has no column mapping: {name}", 422, "legacy_columns_missing")
                    if not unit.startswith("(") or not unit.endswith(")"):
                        raise BackendError(f"Invalid SQL row in {name}", 422, "legacy_sql_invalid")
                    values = _tuple_values(unit[1:-1])
                    row = dict(zip(columns, values))
                    self.db.execute("INSERT INTO rows VALUES (?, ?, ?, ?, ?)", (
                        name, counts[name], _string(row.get("gm_id")), _string(row.get("gi_id")), pickle.dumps(values),
                    ))
                    counts[name] += 1
                if delimiter == ";":
                    name = None
        self.db.execute("CREATE INDEX by_gm ON rows(name, gm, ordinal)")
        self.db.execute("CREATE INDEX by_gi ON rows(name, gi, ordinal)")
        self.db.commit()

    def tables(self, *, shared: bool = False, gm_id: str | None = None) -> dict[str, ParsedTable]:
        tables: dict[str, ParsedTable] = {}
        for name, columns in self.columns.items():
            if name not in SUPPORTED_TABLES:
                continue
            is_shared = not name.startswith("ff_game")
            if shared and not is_shared and name != "ff_game":
                continue
            if not shared and is_shared:
                continue
            if shared:
                query, args = "SELECT payload FROM rows WHERE name=? ORDER BY ordinal", (name,)
            elif name in {"ff_game", "ff_game_info"}:
                query, args = "SELECT payload FROM rows WHERE name=? AND gm=? ORDER BY ordinal", (name, gm_id)
            else:
                query = "SELECT payload FROM rows WHERE name=? AND gi IN (SELECT gi FROM rows WHERE name='ff_game_info' AND gm=?) ORDER BY ordinal"
                args = (name, gm_id)
            tables[name] = ParsedTable(columns, [pickle.loads(row[0]) for row in self.db.execute(query, args)])
        return tables

    def close(self) -> None:
        self.db.close()

# Competition documents remain in the existing ``leagues`` collection.  The
# importer only accepts this controlled registry; an arbitrary value in an old
# SQL dump must not recreate a retired competition document.
COMPETITION_TYPES: dict[str, str] = {
    "EPL": "league",
    "LALIGA": "league",
    "EREDIVISIE": "league",
    "K1": "league",
    "K2": "league",
    "BUNDESLIGA1": "league",
    "BUNDESLIGA2": "league",
    "LIGUE1PSG": "league",
    "UCL": "cup",
    "UEL": "cup",
    "AC2019": "national",
    "AC2023": "national",
    "COPA2019": "national",
    "EAFF": "national",
    "FF": "national",
    "OL2020": "national",
    "WC2018": "national",
    "WC2022": "national",
    "WQ": "national",
    "TEST": "test",
}


def normalize_legacy_date(value: Any) -> str:
    """Return one date representation for legacy identity fields.

    SQL history has both ``YYYY-MM-DD`` and ``YYYY.MM.DD`` values.  Contract
    document IDs are derived from this result, so cosmetic formatting cannot
    create a second contract any more.
    """
    raw = _string(value).strip()
    if not raw:
        return ""
    if match := re.fullmatch(r"(\d{4})[./-](\d{2})[./-](\d{2})", raw):
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    if match := re.fullmatch(r"(\d{4})(\d{2})(\d{2})", raw):
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return raw


def normalize_legacy_contract_end(value: Any) -> str | None:
    """Treat legacy open-ended sentinels as one nullable contract end."""
    normalized = normalize_legacy_date(value)
    return None if normalized in {"", "0000-00-00", "9999-99-99"} else normalized


def normalize_season_id(value: Any) -> str:
    """Normalize legacy season labels to the match ID's eight-digit contract."""
    raw = _string(value).strip().replace(" ", "")
    if re.fullmatch(r"\d{8}", raw):
        return raw
    if match := re.fullmatch(r"(\d{4})[./-](\d{2}|\d{4})", raw):
        start, end = match.groups()
        return f"{start}{end if len(end) == 4 else start[:2] + end}"
    return raw


# The installed Firestore client exposes the raw ``unary_stream`` callable for
# RunQuery. Passing the SDK default retry sentinel then attempts to read its
# private ``_retry`` member and crashes. The import preflight uses this explicit
# Retry object for its single read-only connection check.
NO_QUERY_RETRY = retries.Retry(predicate=lambda _exc: False)


def _string(value: Any) -> str:
    return "" if value is None else str(value)


def _legacy_label_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _string(value).lower())




def _normalize_position(value: Any) -> str:
    raw = re.sub(r"[^A-Z]", "", _string(value).upper())
    if raw in {"GK", "G", "GOALKEEPER", "KEEPER"}:
        return "GK"
    if raw in {"FW", "F", "ST", "CF", "SS", "LW", "RW", "LF", "RF", "FORWARD", "STRIKER"}:
        return "FW"
    if raw in {"MF", "M", "DM", "CDM", "CM", "CAM", "AM", "LM", "RM", "MIDFIELDER"}:
        return "MF"
    if raw in {"DF", "D", "CB", "LB", "RB", "LWB", "RWB", "SW", "DEFENDER"}:
        return "DF"
    return _string(value).upper()

def _number(value: Any) -> int | float:
    try:
        return float(value) if "." in str(value) else int(value)
    except (TypeError, ValueError):
        return 0


def _integer(value: Any) -> int:
    return int(_number(value))


def _timestamp(value: Any) -> datetime | None:
    if not value or value in {"0000-00-00", "0000-00-00 00:00:00"}:
        return None
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T")).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _half(value: Any) -> str:
    return {"1": "H1", "H1": "H1", "2": "H2", "H2": "H2", "3": "H3", "H3": "H3"}.get(str(value), "H4")


def _source_row_index(row: dict[str, Any]) -> int:
    value = row.get(SOURCE_ROW_INDEX)
    return value if isinstance(value, int) else 0


def legacy_record_sort_key(row: dict[str, Any], recording: tuple[str, str] | None) -> tuple[str, str, int, int, int]:
    """Order raw events by the SQL dump's legacy row order within each clock bucket."""
    gm_id, side = recording or ("", "")
    half = _half(row.get("gr_half"))
    return (
        gm_id,
        side,
        {"H1": 1, "H2": 2, "H3": 3, "H4": 4}[half],
        _integer(row.get("gr_half_seconds")),
        _source_row_index(row),
    )


def _literal(token: str, quoted: bool) -> Any:
    if quoted:
        return token.strip().replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\").replace("''", "'")
    token = token.strip()
    if not token or token.upper() == "NULL":
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", token):
        return float(token) if "." in token else int(token)
    return token.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")


def legacy_pitch_coordinates(row: dict[str, Any]) -> tuple[int | float | None, int | float | None]:
    """Recover a marker's center only when independent partial coordinates prove it.

    The old 44px ball marker stored its top-left corner. The half-pitch picker
    retained normalized center coordinates, rotated on the left half. Accept
    either half at the 485px seam; never infer a correction from a negative X
    alone, and never clamp legitimate positions outside the touchline.
    """
    x = _number(row['gr_pos_x']) if row.get('gr_pos_x') is not None else None
    y = _number(row['gr_pos_y']) if row.get('gr_pos_y') is not None else None
    if x is None or y is None:
        return x, y
    try:
        px, py = float(row['gr_part_pos_x']), float(row['gr_part_pos_y'])
    except (KeyError, TypeError, ValueError):
        return x, y
    cx, cy = x + 22, y + 22
    candidates = []
    if cx <= 485:
        candidates.append((1 - cy / 634, cx / 485))
    if cx >= 485:
        candidates.append((cy / 634, (971 - cx) / 486))
    if any(math.isclose(px, ex, rel_tol=0, abs_tol=0.000002)
           and math.isclose(py, ey, rel_tol=0, abs_tol=0.000002) for ex, ey in candidates):
        return cx, cy
    return x, y


def _tuple_values(source: str) -> list[Any]:
    values: list[Any] = []
    current = ""
    quoted = False
    quote = ""
    was_quoted = False
    index = 0
    while index < len(source):
        character = source[index]
        if quoted:
            if character == "\\":
                current += character
                index += 1
                if index < len(source):
                    current += source[index]
            elif character == quote:
                quoted = False
            else:
                current += character
        elif character in {"'", '"'}:
            quoted, quote, was_quoted = True, character, True
        elif character == ",":
            values.append(_literal(current, was_quoted))
            current, was_quoted = "", False
        else:
            current += character
        index += 1
    values.append(_literal(current, was_quoted))
    return values


def _split_tuples(source: str) -> list[list[Any]]:
    tuples: list[list[Any]] = []
    depth = 0
    current = ""
    quoted = False
    quote = ""
    index = 0
    while index < len(source):
        character = source[index]
        if quoted:
            current += character
            if character == "\\":
                index += 1
                if index < len(source):
                    current += source[index]
            elif character == quote:
                quoted = False
        elif character in {"'", '"'}:
            quoted, quote = True, character
            current += character
        elif character == "(":
            depth += 1
            if depth == 1:
                current = ""
            else:
                current += character
        elif character == ")":
            depth -= 1
            if depth == 0:
                tuples.append(_tuple_values(current))
            else:
                current += character
        elif depth:
            current += character
        index += 1
    return tuples


def parse_sql_dump(sql: str) -> dict[str, ParsedTable]:
    tables: dict[str, ParsedTable] = {}
    for match in re.finditer(r"CREATE TABLE\s+`?(\w+)`?\s*\(([\s\S]*?)\)\s*ENGINE", sql, re.IGNORECASE):
        columns = [line_match.group(1) for line in match.group(2).split(",\n") if (line_match := re.match(r"\s*`([^`]+)`", line))]
        tables[match.group(1)] = ParsedTable(columns, [])
    pattern = re.compile(r"INSERT INTO\s+`?(\w+)`?\s*(?:\(([^)]+)\))?\s*VALUES\s*([\s\S]*?);", re.IGNORECASE)
    for match in pattern.finditer(sql):
        name, explicit_columns, values = match.group(1), match.group(2), match.group(3)
        table = tables.setdefault(name, ParsedTable(None, []))
        if explicit_columns:
            table.columns = [column.strip().strip("`") for column in explicit_columns.split(",")]
        table.rows.extend(_split_tuples(values))
    return tables


def _rows(table: ParsedTable | None) -> list[dict[str, Any]]:
    if not table or not table.columns:
        return []
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(table.rows):
        item = dict(zip(table.columns, row))
        item[SOURCE_ROW_INDEX] = index
        rows.append(item)
    return rows


def _merge_document_values(target: dict[str, Any], update: dict[str, Any]) -> None:
    """Apply Firestore merge-set semantics for the nested maps emitted by the importer."""
    for key, value in update.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            _merge_document_values(existing, value)
        else:
            target[key] = value


def _firestore_values_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, datetime) and isinstance(actual, datetime):
        return expected == actual
    if isinstance(expected, dict) and isinstance(actual, dict):
        return expected.keys() == actual.keys() and all(_firestore_values_equal(expected[key], actual[key]) for key in expected)
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(_firestore_values_equal(left, right) for left, right in zip(expected, actual))
    return type(expected) is type(actual) and expected == actual


class BuildLegacyImport:
    """Safely converge legacy match trees to the output of one SQL dump."""

    def __init__(self, data: JpdDidData | None = None) -> None:
        self.data = data or JpdDidData()
        self.db = self.data.db

    @staticmethod
    def _validate_league(league_id: str) -> None:
        if league_id not in {'ALL', 'EPL', 'LALIGA'}:
            raise BackendError('리그는 ALL, EPL 또는 LALIGA만 선택할 수 있습니다.', 422, 'legacy_league_invalid')

    @staticmethod
    def _select_games(games: list[dict[str, Any]], league_id: str) -> list[dict[str, Any]]:
        return games if league_id == 'ALL' else [
            game for game in games if _string(game.get('gm_league')) == league_id
        ]

    @staticmethod
    def _select_global_items(
        items: list[tuple[str, dict[str, Any], bool]], games: list[dict[str, Any]],
        league_id: str, match_player_ids: set[str],
    ) -> list[tuple[str, dict[str, Any], bool]]:
        if league_id == 'ALL':
            return items
        teams = {
            _string(game.get(field)) for game in games
            for field in ('gm_h_t_code', 'gm_a_t_code')
        } - {''}
        stadiums = {_string(game.get('gm_s_code')) for game in games} - {''}
        contracts = {
            path: values for path, values, _ in items
            if path.startswith('players/') and '/contracts/' in path
            and values.get('teamId') in teams and values.get('leagueId') in {league_id, None, ''}
        }
        players = match_player_ids | {path.split('/')[1] for path in contracts}
        selected = []
        for item in items:
            path, values, _ = item
            parts = path.split('/')
            if parts[0] == 'leagues':
                keep = parts[1] == league_id
            elif parts[0] == 'seasons':
                keep = values.get('leagueId') == league_id
            elif parts[0] == 'stadiums':
                keep = parts[1] in stadiums
            elif parts[0] == 'teams':
                keep = parts[1] in teams and (len(parts) == 2 or parts[2] == 'seasons'
                    or (parts[2] == 'squad' and
                        f"players/{parts[3]}/contracts/{values.get('contractId')}" in contracts))
            elif parts[0] == 'players':
                keep = parts[1] in players and (len(parts) == 2 or path in contracts)
            else:
                keep = False
            if keep:
                if parts[0] == 'teams' and len(parts) == 4 and parts[2] == 'seasons':
                    # A league-scoped run must keep competitions imported earlier.
                    selected.append((path, {
                        **values, 'competitionIds': firestore.ArrayUnion(values['competitionIds']),
                    }, True))
                else:
                    selected.append(item)
        return selected

    def import_sql(self, sql: str, *, league_id: str = 'ALL', on_progress: ImportProgress | None = None) -> LegacyImportResult:
        # Compatibility for callers with an existing string; HTTP/CLI use the
        # file entry point and never allocate a full SQL string.
        with NamedTemporaryFile(suffix=".sql", delete=False) as source:
            path = Path(source.name)
            source.write(sql.encode("utf-8"))
        try:
            return self.import_file(path, league_id=league_id, on_progress=on_progress)
        finally:
            path.unlink(missing_ok=True)

    def import_file(self, path: Path, *, league_id: str = 'ALL', on_progress: ImportProgress | None = None) -> LegacyImportResult:
        self._validate_league(league_id)
        if on_progress:
            on_progress("preparing", 0, 0, 0, 0)
        digest = hashlib.sha256()
        digest.update(f"{IMPORTER_CHECKPOINT_VERSION}\n".encode())
        if league_id != 'ALL':
            digest.update(f"league={league_id}\n".encode())
        with path.open(encoding="utf-8-sig") as source:
            while chunk := source.read(64 * 1024):
                digest.update(chunk.encode("utf-8"))
        with TemporaryDirectory(prefix="legacy-import-") as temporary:
            directory = Path(temporary)
            stage = _LegacyDiskStage(directory)
            try:
                _log_import_memory("parse_start")
                stage.load(path)
                _log_import_memory("parse_complete")
                return self._import_staged(stage, directory, digest.hexdigest(), on_progress, league_id)
            finally:
                stage.close()

    def _import_staged(
        self, stage: _LegacyDiskStage, directory: Path, dump_hash: str,
        on_progress: ImportProgress | None, league_id: str,
    ) -> LegacyImportResult:
        shared = stage.tables(shared=True)
        games = self._select_games(_rows(shared.get("ff_game")), league_id)
        if not games:
            raise BackendError("SQL dump must include ff_game rows", status_code=422, code="legacy_games_missing")
        if on_progress:
            on_progress("preparing", len(games), 0, 0, 0)
        items, gm_ids, _ = self._build_items(shared, games)
        if not gm_ids:
            raise BackendError("SQL dump has no valid gm_id", status_code=422, code="legacy_games_missing")
        ordered_gm_ids = sorted(gm_ids)
        global_items = [item for item in items if not item[0].startswith("matches/")]
        del items
        shared.pop("ff_game", None)
        document_counts: dict[str, int] = {}
        record_count = 0
        match_player_ids: set[str] = set()
        # Validate every match before ANY Firestore write, retaining prepared
        # payloads on disk rather than keeping the whole season in RAM.
        for index, gm_id in enumerate(ordered_gm_ids):
            tables = {**shared, **stage.tables(gm_id=gm_id)}
            items, _, records = self._build_items(tables, _rows(tables.get("ff_game")))
            documents = self._expected_match_documents(items)
            match_player_ids.update(
                str(document.get('playerId')) for document in documents.values()
                if document.get('playerId')
            )
            self._preflight_import(documents, check_connection=index == 0)
            document_counts[gm_id] = len(documents)
            record_count += records
            with (directory / f"match-{index}.pickle").open("wb") as output:
                pickle.dump(documents, output, protocol=pickle.HIGHEST_PROTOCOL)
            del tables, items, documents
            _log_import_memory("match_preflight_complete", gm_id)
            if on_progress:
                on_progress("preflight", len(ordered_gm_ids), index + 1, 0, 0)
        global_items = self._select_global_items(global_items, games, league_id, match_player_ids)
        del shared, games
        documents_total = len(global_items) + sum(document_counts.values())
        logger.info("SQL legacy import stage=preflight complete matches=%s documents=%s records=%s", len(gm_ids), documents_total, record_count)
        completed_gm_ids, global_complete = self._load_checkpoint(dump_hash, set(ordered_gm_ids))
        completed_document_count = sum(document_counts[gm_id] for gm_id in completed_gm_ids)
        resumed_written = (len(global_items) if global_complete else 0) + completed_document_count
        if on_progress:
            on_progress("resuming" if (completed_gm_ids or global_complete) else "writing", len(ordered_gm_ids), len(completed_gm_ids), documents_total, resumed_written)

        # Shared reference data does not require match-tree replacement.
        def report_global(_state: str, _total: int, _processed: int, _documents: int, global_written: int) -> None:
            if on_progress:
                on_progress("writing", len(ordered_gm_ids), 0, documents_total, global_written)

        if global_complete:
            written = len(global_items) + completed_document_count
        else:
            written = self._run_with_retry(
                "shared reference write",
                None,
                lambda: self._write_items(global_items, on_progress=report_global),
            )
            self._save_checkpoint(dump_hash, completed_gm_ids, global_complete=True)
            written += completed_document_count
        for index, gm_id in enumerate(ordered_gm_ids, start=1):
            if gm_id in completed_gm_ids:
                continue
            with (directory / f"match-{index - 1}.pickle").open("rb") as source:
                match_documents = pickle.load(source)
            logger.info("SQL legacy import stage=write match=%s documents=%s", gm_id, len(match_documents))
            def report_match(match_written: int) -> None:
                if on_progress:
                    on_progress("writing", len(ordered_gm_ids), index - 1, documents_total, written + match_written)

            def replace_match() -> int:
                match_written = self._write_documents(match_documents, on_progress=report_match)
                self._verify_written_match(gm_id, match_documents)
                self._delete_unexpected_paths(gm_id, match_documents)
                # A fixture exists as soon as its schedule row is imported.
                # Pre-warm its roster and schedule/lobby read model now, before
                # anyone starts an input Draft.
                match = self.data.get_match(gm_id)
                self.data.refresh_input_squads(gm_id, match)
                self.data.refresh_input_summary(gm_id, match)
                return match_written

            match_written = self._run_with_retry("match write and verification", gm_id, replace_match)
            written += match_written
            completed_gm_ids.add(gm_id)
            self._save_checkpoint(dump_hash, completed_gm_ids, global_complete=True)
            if on_progress:
                on_progress("writing", len(ordered_gm_ids), len(completed_gm_ids), documents_total, written)
            del match_documents
            _log_import_memory("match_write_complete", gm_id)
        self._clear_checkpoint(dump_hash)
        _log_import_memory("complete")
        return LegacyImportResult(len(gm_ids), written, record_count)

    def _preflight_import(self, expected_documents: dict[str, dict[str, Any]], *, check_connection: bool = True) -> None:
        """Fail before writes for malformed output or an unavailable Firestore query path."""
        largest_path = ""
        largest_size = 0
        for path, document in expected_documents.items():
            if not path.startswith("matches/") or len(path.split("/")) % 2:
                raise BackendError(f"Invalid Firestore document path: {path}", status_code=422, code="legacy_import_invalid_path")
            self._validate_firestore_value(document, path)
            self._validate_storage_contract(path, document)
            estimated_size = len(json.dumps(document, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8"))
            if estimated_size > largest_size:
                largest_path, largest_size = path, estimated_size
            # Keep a margin below Firestore's 1 MiB document limit because JSON
            # is only an estimate of the encoded protobuf payload.
            if estimated_size >= 900_000:
                raise BackendError(
                    f"Firestore document is too large before import: {path} ({estimated_size} bytes estimated)",
                    status_code=422,
                    code="legacy_import_document_too_large",
                )
        if not check_connection:
            return
        try:
            # Use the exact retry mode used by stale cleanup, before any write.
            next(iter(self.db.collection("matches").limit(1).stream(retry=NO_QUERY_RETRY, timeout=10)), None)
        except Exception as exc:
            raise BackendError(
                f"Firestore read preflight failed before import: {type(exc).__name__}: {exc}",
                status_code=503,
                code="legacy_import_firestore_unavailable",
            ) from exc

    @staticmethod
    def _validate_storage_contract(path: str, document: dict[str, Any]) -> None:
        """Reject a malformed SQL match tree before its first Firestore write."""
        contract = storage_contract_for_path(path)
        if contract is None:
            return
        try:
            contract.model.model_validate(document)
        except ValidationError as exc:
            first = exc.errors(include_url=False)[0]
            location = tuple(str(item) for item in first["loc"])
            field = ".".join(location) or "document"
            raise BackendError(
                f"SQL importer DID contract violation at {path} field {field}: "
                f"expected {storage_field_expectation(path, location)}; "
                f"actual {first.get('input')!r} ({first['type']}: {first['msg']})",
                status_code=422,
                code="legacy_import_contract_violation",
            ) from exc

    @classmethod
    def _validate_firestore_value(cls, value: Any, path: str) -> None:
        if value is None or isinstance(value, (str, bool, int, float, datetime)):
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                cls._validate_firestore_value(item, f"{path}[{index}]")
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise BackendError(f"Firestore map key must be a string: {path}", status_code=422, code="legacy_import_invalid_value")
                cls._validate_firestore_value(item, f"{path}.{key}")
            return
        raise BackendError(
            f"Unsupported Firestore value at {path}: {type(value).__name__}",
            status_code=422,
            code="legacy_import_invalid_value",
        )

    @staticmethod
    def _checkpoint_path(dump_hash: str) -> Path:
        return CHECKPOINT_DIRECTORY / f"{dump_hash}.json"

    def _load_checkpoint(self, dump_hash: str, allowed_gm_ids: set[str]) -> tuple[set[str], bool]:
        path = self._checkpoint_path(dump_hash)
        if not path.exists():
            return set(), False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            completed = payload.get("completedGmIds", [])
            return (
                {gm_id for gm_id in completed if isinstance(gm_id, str) and gm_id in allowed_gm_ids},
                payload.get("globalComplete") is True,
            )
        except (OSError, ValueError, TypeError):
            return set(), False

    def _save_checkpoint(self, dump_hash: str, completed_gm_ids: set[str], *, global_complete: bool) -> None:
        CHECKPOINT_DIRECTORY.mkdir(parents=True, exist_ok=True)
        path = self._checkpoint_path(dump_hash)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"globalComplete": global_complete, "completedGmIds": sorted(completed_gm_ids)}, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(path)

    def _clear_checkpoint(self, dump_hash: str) -> None:
        self._checkpoint_path(dump_hash).unlink(missing_ok=True)

    @staticmethod
    def _run_with_retry(stage: str, gm_id: str | None, operation: Callable[[], Any]) -> Any:
        for attempt in range(1, MAX_MATCH_ATTEMPTS + 1):
            try:
                return operation()
            except BackendError:
                raise
            except Exception as exc:
                if attempt == MAX_MATCH_ATTEMPTS:
                    scope = gm_id or "shared reference data"
                    raise BackendError(
                        f"SQL import failed for {scope} during {stage} after {attempt} attempts: {type(exc).__name__}: {exc}",
                        status_code=500,
                        code="legacy_import_retry_exhausted",
                    ) from exc
                time.sleep(attempt)

    def build_expected_match_documents(self, sql: str, *, league_id: str = 'ALL') -> tuple[dict[str, dict[str, Any]], set[str], int]:
        """Build the exact match-tree documents an import would write, without Firestore I/O.

        The verifier uses this to compare an uploaded SQL dump against an
        already-imported match tree.  It must stay on the same conversion path
        as ``import_sql`` while never calling its delete or write phases.
        """
        self._validate_league(league_id)
        tables = parse_sql_dump(sql)
        games = self._select_games(_rows(tables.get("ff_game")), league_id)
        if not games:
            raise BackendError("SQL dump must include ff_game rows", status_code=422, code="legacy_games_missing")
        unsupported = [name for name, table in tables.items() if name in SUPPORTED_TABLES and table.columns is None]
        if unsupported:
            raise BackendError(f"SQL dump has no column mapping: {', '.join(sorted(unsupported))}", status_code=422, code="legacy_columns_missing")
        items, gm_ids, record_count = self._build_items(tables, games)
        return self._expected_match_documents(items), gm_ids, record_count

    def backfill_legacy_kpi_evidence(self, sql: str, *, on_progress: ImportProgress | None = None) -> LegacyImportResult:
        """Add only SQL KPI evidence to existing RAW; never replace match trees."""
        tables = parse_sql_dump(sql)
        games = _rows(tables.get("ff_game"))
        items, gm_ids, record_count = self._build_items(tables, games)
        evidence_by_path: dict[str, dict[str, Any]] = {}
        for path, payload, _ in items:
            values = {key: value for key, value in payload.items() if key in {"legacyPathId", "legacyPathType", "legacyPathTtp", "legacyKpiFlags"}}
            if "/records/" in path and values:
                evidence_by_path.setdefault(path, {}).update(values)
        evidence = [(path, payload, True) for path, payload in evidence_by_path.items()]
        self._write_items(evidence, on_progress=on_progress, total_matches=len(gm_ids))
        return LegacyImportResult(len(gm_ids), len(evidence), record_count)

    def _write_items(
        self,
        items: list[tuple[str, dict[str, Any], bool]],
        *,
        on_progress: ImportProgress | None = None,
        total_matches: int = 0,
    ) -> int:
        for offset in range(0, len(items), 200):
            batch = self.db.batch()
            for path, payload, merge in items[offset:offset + 200]:
                batch.set(self.db.document(path), payload, merge=merge)
            batch.commit(timeout=60)
            if on_progress:
                on_progress("writing", total_matches, total_matches, len(items), min(offset + 200, len(items)))
        return len(items)

    def _write_documents(
        self,
        documents: dict[str, dict[str, Any]],
        *,
        on_progress: Callable[[int], None] | None = None,
    ) -> int:
        """Write one complete payload per document, avoiding duplicate writes in a batch."""
        paths = sorted(documents)
        for offset in range(0, len(paths), 200):
            batch = self.db.batch()
            for path in paths[offset:offset + 200]:
                batch.set(self.db.document(path), documents[path], merge=False)
            batch.commit(timeout=60)
            if on_progress:
                on_progress(min(offset + 200, len(paths)))
        return len(paths)

    @staticmethod
    def _expected_match_documents(items: list[tuple[str, dict[str, Any], bool]]) -> dict[str, dict[str, Any]]:
        documents: dict[str, dict[str, Any]] = {}
        for path, payload, merge in items:
            if not path.startswith("matches/"):
                continue
            if merge and path in documents:
                _merge_document_values(documents[path], payload)
            else:
                documents[path] = dict(payload)
        return documents

    def _verify_written_match(self, gm_id: str, expected_documents: dict[str, dict[str, Any]]) -> None:
        missing: list[str] = []
        mismatched: list[str] = []
        paths = sorted(expected_documents)
        for offset in range(0, len(paths), 300):
            batch_paths = paths[offset:offset + 300]
            references = [self.db.document(path) for path in batch_paths]
            actual_documents = {
                snapshot.reference.path: snapshot.to_dict() or {}
                for snapshot in self.db.get_all(references, retry=None, timeout=30)
                if snapshot.exists
            }
            for path in batch_paths:
                actual = actual_documents.get(path)
                if actual is None:
                    missing.append(path)
                elif not _firestore_values_equal(expected_documents[path], actual):
                    mismatched.append(path)
        if missing or mismatched:
            preview_items = [*(f"missing {path}" for path in missing[:3]), *(f"mismatch {path}" for path in mismatched[:3])]
            preview = ", ".join(preview_items[:6])
            raise BackendError(
                f"SQL import write verification failed for {gm_id}: "
                f"{len(missing)} documents missing, {len(mismatched)} documents mismatched ({preview})",
                status_code=500,
                code="legacy_import_write_incomplete",
            )

    def _delete_unexpected_paths(self, gm_id: str, expected_documents: dict[str, dict[str, Any]]) -> None:
        recording_keys = {_recording_key(path) for path in expected_documents}
        for side in ("H", "A"):
            if (gm_id, side) not in recording_keys:
                continue
            recording = self.db.document(f"matches/{gm_id}/recordings/{side}")
            snapshots = recording.collection("paths").select([]).stream(retry=None, timeout=30)
            stale_references = [
                snapshot.reference for snapshot in snapshots
                if snapshot.reference.path not in expected_documents
            ]
            for offset in range(0, len(stale_references), 200):
                batch = self.db.batch()
                for reference in stale_references[offset:offset + 200]:
                    batch.delete(reference)
                batch.commit(timeout=60)

    def _build_items(self, tables: dict[str, ParsedTable], games: list[dict[str, Any]]) -> tuple[list[tuple[str, dict[str, Any], bool]], set[str], int]:
        now = datetime.now(timezone.utc)
        items: list[tuple[str, dict[str, Any], bool]] = []
        append = items.append
        gm_ids = {_string(row.get("gm_id")) for row in games if _string(row.get("gm_id"))}
        team_rows = _rows(tables.get("ff_team"))
        player_names = {_string(row.get("p_id")): _string(row.get("p_name")) for row in _rows(tables.get("ff_player"))}
        contracts: dict[str, list[dict[str, str | None]]] = defaultdict(list)
        team_season_competitions: dict[tuple[str, str], set[str]] = defaultdict(set)
        team_ids_by_label: dict[str, str] = {}
        for row in team_rows:
            team_id = _string(row.get("t_code"))
            for label in (row.get("t_name"), row.get("t_name_full"), row.get("t_name_short")):
                if team_id and (key := _legacy_label_key(label)):
                    team_ids_by_label[key] = team_id
        home_teams_by_stadium: dict[str, Counter[str]] = defaultdict(Counter)
        for row in games:
            stadium_id = _string(row.get("gm_s_code"))
            home_team_id = _string(row.get("gm_h_t_code"))
            if stadium_id and home_team_id:
                home_teams_by_stadium[stadium_id][home_team_id] += 1

        for row in team_rows:
            team_id = _string(row.get("t_code"))
            if team_id:
                # A historical dump can enrich immutable team identity fields,
                # but must never overwrite the team's present-day league/cup
                # cache or operational audit fields.
                payload = {
                    "name": _string(row.get("t_name")),
                    "nameKr": _string(row.get("t_name_kr")) or None,
                    "nameFull": _string(row.get("t_name_full")) or None,
                    "nameShort": _string(row.get("t_name_short")) or None,
                }
                if stadium_id := _string(row.get("s_code")):
                    payload["stadiumId"] = stadium_id
                append((f"teams/{team_id}", payload, True))
        for row in _rows(tables.get("ff_player")):
            player_id = _string(row.get("p_id"))
            if player_id:
                append((f"players/{player_id}", {"name": _string(row.get("p_name")), "nameEn": _string(row.get("p_name_en")) or None, "nameFull": _string(row.get("p_name_full")) or None, "foot": _string(row.get("p_foot")) or None, "birth": _string(row.get("p_birth")) or None, "height": _number(row.get("p_height")) if row.get("p_height") is not None else None, "nation": _string(row.get("p_nation")) or None, "legacyPlayerId": _integer(row.get("p_id_old")) if row.get("p_id_old") is not None else None, "active": True, "createdAt": now, "createdBy": "legacy-import", "updatedAt": now, "updatedBy": "legacy-import"}, True))
        for row in _rows(tables.get("ff_league")):
            league_id = _string(row.get("league_code"))
            if league_id in COMPETITION_TYPES:
                append((f"leagues/{league_id}", {"name": _string(row.get("league_name")), "nameEn": _string(row.get("league_name_en")) or None, "competitionType": COMPETITION_TYPES[league_id], "updatedAt": now, "updatedBy": "legacy-import"}, True))
        for row in _rows(tables.get("ff_season")):
            league_id, name = _string(row.get("l_code")), _string(row.get("s_name")).replace(" ", "")
            if league_id and name:
                append((f"seasons/{league_id}_{name}", {"leagueId": league_id, "name": _string(row.get("s_name")), "from": _string(row.get("s_fr_date")), "to": _string(row.get("s_to_date")), "alias": _string(row.get("s_alias")) or None, "createdAt": now, "createdBy": "legacy-import", "updatedAt": now, "updatedBy": "legacy-import"}, True))
        for row in _rows(tables.get("ff_stadium")):
            stadium_id = _string(row.get("s_code"))
            if stadium_id:
                home_team_id = team_ids_by_label.get(_legacy_label_key(row.get("s_hometeam")))
                if home_team_id is None and home_teams_by_stadium.get(stadium_id):
                    home_team_id = home_teams_by_stadium[stadium_id].most_common(1)[0][0]
                payload = {
                    "name": _string(row.get("s_name")),
                    "nameKr": _string(row.get("s_name_kr")) or None,
                    "seats": _integer(row.get("s_seats")) if row.get("s_seats") is not None else None,
                    "country": _string(row.get("s_country")) or None,
                    "city": _string(row.get("s_city")) or None,
                    "surface": _string(row.get("s_ground")) or None,
                    "createdAt": now,
                    "createdBy": "legacy-import",
                    "updatedAt": now,
                    "updatedBy": "legacy-import",
                }
                if home_team_id:
                    payload["homeTeamId"] = home_team_id
                append((f"stadiums/{stadium_id}", payload, True))
        for row in _rows(tables.get("ff_player_team")):
            player_id, team_id, begin = _string(row.get("p_id")), _string(row.get("t_code")), normalize_legacy_date(row.get("pt_begin"))
            if not player_id or not team_id or not begin:
                continue
            competition_id = _string(row.get("l_code")) or None
            contract = {"from": begin, "to": normalize_legacy_contract_end(row.get("pt_end")), "no": _string(row.get("pt_num")), "pos": _string(row.get("pt_pos"))}
            contracts[f"{player_id}_{team_id}"].append(contract)
            append((f"players/{player_id}/contracts/{team_id}_{begin}", {
                "teamId": team_id, "leagueId": competition_id,
                "competitionType": COMPETITION_TYPES.get(competition_id or ""),
                **contract, "createdAt": now, "createdBy": "legacy-import",
                "updatedAt": now, "updatedBy": "legacy-import",
            }, True))
            if not contract["to"]:
                append((f"teams/{team_id}/squad/{player_id}", {"name": player_names.get(player_id, ""), "no": contract["no"], "pos": contract["pos"], "contractId": f"{team_id}_{begin}", "since": begin}, True))

        matches: dict[str, dict[str, Any]] = {}
        for row in games:
            gm_id = _string(row.get("gm_id"))
            if not gm_id:
                continue
            raw_date = _string(row.get("gm_date"))
            date_digits = re.sub(r"\D", "", raw_date)
            match_date = f"{date_digits[:4]}.{date_digits[4:6]}.{date_digits[6:8]}" if len(date_digits) == 8 else raw_date
            match = {"home": _string(row.get("gm_h_t_code")), "away": _string(row.get("gm_a_t_code")), "date": match_date, "realtime": _string(row.get("is_realtime")).upper() == "Y" or _integer(row.get("is_realtime")) == 1}
            matches[gm_id] = match
            append((f"matches/{gm_id}", {"date": match["date"], "kickoffTime": _string(row.get("gm_time")) or None, "leagueId": _string(row.get("gm_league")), "seasonId": gm_id[:8], "matchType": "league", "round": _integer(row.get("gm_round")) if row.get("gm_round") is not None else None, "group": _string(row.get("gm_sub_league")) or None, "stadiumId": _string(row.get("gm_s_code")), "homeTeamId": match["home"], "awayTeamId": match["away"], "score": {"home": _integer(row.get("gi_goal_home")), "away": _integer(row.get("gi_goal_away"))}, "createdAt": now, "updatedAt": now}, False))
            competition_id = _string(row.get("gm_league"))
            for team_id in (match["home"], match["away"]):
                if team_id and competition_id:
                    team_season_competitions[(team_id, gm_id[:8])].add(competition_id)

        # A team can play EPL and UCL in one season.  Store the source truth as
        # a set of competition IDs; presentation can classify it via
        # leagues/{competitionId}.competitionType without one match overwriting
        # another competition's membership.
        for (team_id, season_id), competition_ids in sorted(team_season_competitions.items()):
            append((f"teams/{team_id}/seasons/{season_id}", {"competitionIds": sorted(competition_ids)}, True))

        recordings: dict[str, tuple[str, str]] = {}
        for row in _rows(tables.get("ff_game_info")):
            gm_id = _string(row.get("gm_id"))
            if gm_id not in matches:
                continue
            side = _string(row.get("gi_write_code")).upper()
            if side not in {"H", "A"}:
                side = "H" if matches[gm_id]["home"] == _string(row.get("gi_h_t_code")) else "A"
            home, away = _string(row.get("gi_h_t_code")), _string(row.get("gi_a_t_code"))
            team_id, opponent_id = (home, away) if side == "H" else (away, home)
            recordings[_string(row.get("gi_id"))] = (gm_id, side)
            append((f"matches/{gm_id}/recordings/{side}", {"side": side, "teamId": team_id, "opponentTeamId": opponent_id, "recorders": {}, "recorderIds": [_string(row.get("gi_user_id"))] if _string(row.get("gi_user_id")) else [], "status": "final", "inputMode": "실시간" if matches[gm_id]["realtime"] else "분석", "fieldSide": "right" if _string(row.get("gi_part")) == "R" else "left", "fieldSideEx": "right" if _string(row.get("gi_part_ex")) == "R" else ("left" if _string(row.get("gi_part_ex")) else None), "formationKey": _string(row.get("gi_formation")), "lineup": {}, "halves": {"H1": {"startedAt": _timestamp(row.get("gi_h1_begin")), "seconds": _integer(row.get("gi_h1_seconds"))}, "H2": {"startedAt": _timestamp(row.get("gi_h2_begin")), "seconds": _integer(row.get("gi_h2_seconds"))}}, "h1Locked": True, "h2Locked": True, "maxSeq": 0, "kpi": {"TAP": _number(row.get("gi_tmp")), "DAP": _number(row.get("gi_tap")), "TTP": _number(row.get("gi_ttp")), "DTP": _number(row.get("gi_ctp")), "BAP": _number(row.get("gi_bap")), "DTB": _number(row.get("gi_ctb")), "DTM": _number(row.get("gi_ctm")), "DTA": _number(row.get("gi_cta")), "DTS": _number(row.get("gi_cts")), "SHOT": _number(row.get("gi_sht")), "ASR": _number(row.get("gi_asr")), "SSR": _number(row.get("gi_ssr")), "GOAL": _number(row.get("gi_gol")), "OG": 0}, "kpiComputedAt": now, "kpiVersion": 1, "teamRating": None, "ratingBasedOn": None, "legacyGiId": _string(row.get("gi_id")), "syncedAt": None, "createdAt": _timestamp(row.get("gi_regdt")) or now, "updatedAt": _timestamp(row.get("gi_moddt")) or now}, False))

        path_records: dict[str, list[str]] = defaultdict(list)
        counters: dict[str, int] = defaultdict(int)
        record_count = 0
        record_rows = [
            row for row in _rows(tables.get("ff_game_record"))
            if _string(row.get("gi_id")) in recordings
        ]
        for row in sorted(
            record_rows,
            key=lambda item: legacy_record_sort_key(item, recordings.get(_string(item.get("gi_id")))),
        ):
            recording = recordings.get(_string(row.get("gi_id")))
            if not recording:
                continue
            gm_id, side = recording
            half, seconds = _half(row.get("gr_half")), _integer(row.get("gr_half_seconds"))
            key = f"{gm_id}:{side}:{half}:{seconds}"
            seq, counters[key] = counters[key], counters[key] + 1
            record_id = _string(row.get("gr_id"))
            if row.get("gt_id") is not None:
                path_records[f"{gm_id}:{side}:{_string(row.get('gt_id'))}"].append(record_id)
            pitch_x, pitch_y = legacy_pitch_coordinates(row)
            legacy_flags = {"tap": bool(_integer(row.get("gr_is_tmp"))), "tapSuccess": bool(_integer(row.get("gr_is_tmp_s"))), "dap": bool(_integer(row.get("gr_is_tap"))), "dapSuccess": bool(_integer(row.get("gr_is_tap_s"))), "ast": bool(_integer(row.get("gr_is_ast"))), "shot": bool(_integer(row.get("gr_is_sht"))), "shotSuccess": bool(_integer(row.get("gr_is_sht_s"))), "goal": bool(_integer(row.get("gr_is_gol"))), "dtb": bool(_integer(row.get("gr_is_ctb"))), "dtm": bool(_integer(row.get("gr_is_ctm"))), "dta": bool(_integer(row.get("gr_is_cta"))), "dts": bool(_integer(row.get("gr_is_cts"))), "gtb": bool(_integer(row.get("gr_is_gtb"))), "gtm": bool(_integer(row.get("gr_is_gtm")))}
            append((f"matches/{gm_id}/recordings/{side}/records/{record_id}", {"half": half, "halfSeconds": seconds, "seq": seq, "act": _string(row.get("gr_act_code")), "res": _string(row.get("gr_res_code")), "area": _integer(row.get("gr_area_code")), "posX": pitch_x / 971 * 100 if pitch_x is not None else None, "posY": pitch_y / 634 * 100 if pitch_y is not None else None, "shootPosX": _number(row.get("gr_shoot_pos_x")) if row.get("gr_shoot_pos_x") is not None else None, "shootPosY": _number(row.get("gr_shoot_pos_y")) if row.get("gr_shoot_pos_y") is not None else None, "legacyPathId": _string(row.get("gt_id")) or None, "legacyKpiFlags": legacy_flags, "playerId": _string(row.get("p_id")) or None, "createdBy": "legacy-import", "source": "did", "createdAt": _timestamp(row.get("gr_regdt")) or now}, False))
            record_count += 1

        lineups: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        player_rows = _rows(tables.get("ff_game_player"))
        for row in player_rows:
            recording = recordings.get(_string(row.get("gi_id")))
            if not recording:
                continue
            gm_id, side, player_id, team_id = *recording, _string(row.get("p_id")), _string(row.get("t_code"))
            candidates = contracts.get(f"{player_id}_{team_id}", [])
            date = matches[gm_id]["date"]
            date_key = re.sub(r"\D", "", date)
            contract = next((
                item for item in candidates
                if re.sub(r"\D", "", item["from"]) <= date_key
                and (not item["to"] or date_key <= re.sub(r"\D", "", item["to"]))
            ), candidates[0] if candidates else {"no": "", "pos": ""})
            player_type = "BENCH" if _string(row.get("gp_type")) == "ST" else "START"
            position = _normalize_position(contract["pos"])
            lineups[f"{gm_id}:{side}"][player_id] = {
                "slot": "gk" if player_type == "START" and position == "GK" else ("bench" if player_type == "BENCH" else "start"),
                "order": 1 if player_type == "START" and position == "GK" else _integer(row.get("gp_order")),
                "type": player_type,
                "no": contract["no"] or "", "name": player_names.get(player_id, ""), "pos": position,
                "inHalf": None if player_type == "BENCH" else "H1",
                "inSeconds": None if player_type == "BENCH" else 0,
                "outHalf": None, "outSeconds": None,
            }
            append((f"matches/{gm_id}/recordings/{side}/playerStats/{player_id}", {"playerId": player_id, "TAP": _number(row.get("gp_tmp")), "DAP": _number(row.get("gp_tap")), "UTP": _number(row.get("gp_utp")), "DTP": _number(row.get("gp_ctp")), "TTP": _number(row.get("gp_ttp")), "SHOT": _number(row.get("gp_sht")), "AST": _number(row.get("gp_ast")), "GOAL": _number(row.get("gp_gol")), "DTB": _number(row.get("gp_ctb")), "DTM": _number(row.get("gp_ctm")), "DTA": _number(row.get("gp_cta")), "DTS": _number(row.get("gp_cts")), "GTB": _number(row.get("gp_gtb")), "GTM": _number(row.get("gp_gtm")), "ASR": _number(row.get("gp_asr")), "SSR": _number(row.get("gp_ssr")), "scoreRel": None, "scoreAbs": None, "score": None, "jmx": None, "apx": None, "apxGrade": None, "tpx": None, "tpxGrade": None, "fpx": None, "fpxGrade": None, "ratingBasedOn": None}, False))
        for row in _rows(tables.get("ff_game_player_log")):
            recording = recordings.get(_string(row.get("gi_id")))
            if not recording:
                continue
            gm_id, side = recording
            lineup = lineups[f"{gm_id}:{side}"]
            half, seconds = _half(row.get("pl_in_half")), _integer(row.get("pl_in_seconds"))
            if (player_id := _string(row.get("pl_in_p_id"))) in lineup:
                lineup[player_id]["inHalf"], lineup[player_id]["inSeconds"] = half, seconds
                if _string(row.get("pl_in_position")):
                    lineup[player_id]["pos"] = _string(row.get("pl_in_position"))
            if (player_id := _string(row.get("pl_out_p_id"))) in lineup:
                lineup[player_id]["outHalf"], lineup[player_id]["outSeconds"] = half, seconds
        for key, lineup in lineups.items():
            gm_id, side = key.split(":")
            append((f"matches/{gm_id}/recordings/{side}", {"lineup": lineup}, True))

        for row in _rows(tables.get("ff_game_card")):
            if (recording := recordings.get(_string(row.get("gi_id")))):
                gm_id, side = recording
                append((f"matches/{gm_id}/recordings/{side}/cards/{_string(row.get('c_id'))}", {"playerId": _string(row.get("gp_id")), "half": _half(row.get("gp_card_half")), "halfSeconds": _integer(row.get("gp_card_time")), "card": "R" if _string(row.get("gp_card_card")) == "R" else "Y", "createdBy": "legacy-import", "createdAt": now}, False))
        for row in _rows(tables.get("ff_game_path")):
            if (recording := recordings.get(_string(row.get("gi_id")))):
                gm_id, side, path_id = *recording, _string(row.get("gt_id"))
                ptype = "DTP" if _integer(row.get("gt_ctp")) else ("UTP" if _integer(row.get("gt_utp")) else ("STP" if _integer(row.get("gt_stp")) else "UPP"))
                append((f"matches/{gm_id}/recordings/{side}/paths/{path_id}", {"gtId": path_id, "resCode": _string(row.get("gt_res_code")), "dsp": bool(_integer(row.get("gt_csp"))), "ttp": bool(_integer(row.get("gt_ttp"))), "ptype": ptype, "recordIds": path_records[f"{gm_id}:{side}:{path_id}"]}, False))
                for record_id in path_records[f"{gm_id}:{side}:{path_id}"]:
                    append((f"matches/{gm_id}/recordings/{side}/records/{record_id}", {"legacyPathType": ptype, "legacyPathTtp": bool(_integer(row.get("gt_ttp")))}, True))
        for row in _rows(tables.get("ff_game_bap")):
            if (recording := recordings.get(_string(row.get("gi_id")))):
                gm_id, side = recording
                append((f"matches/{gm_id}/recordings/{side}/records/{_string(row.get('gr_id'))}", {"bapReason": "legacy-import"}, True))
        return items, gm_ids, record_count

MetadataRepairProgress = Callable[[int, int, dict[str, int]], None]


class LegacyMetadataRepair:
    """Repair shared metadata only; match trees, KPI, rating, and snapshots stay untouched."""

    def __init__(self, data: JpdDidData | None = None) -> None:
        self.data = data or JpdDidData()
        self.db = self.data.db

    @staticmethod
    def _merge_prefer_existing(values: list[dict[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for value in values:
            for key, candidate in value.items():
                if key not in result or result[key] is None or result[key] == "":
                    result[key] = candidate
        return result

    @staticmethod
    def _season_competitions(document: dict[str, Any]) -> set[str]:
        values: list[Any] = [document.get("leagueId")]
        for key in ("competitionIds", "leagueIds", "cupIds"):
            if isinstance(document.get(key), list):
                values.extend(document[key])
        return {str(value) for value in values if isinstance(value, str) and value}

    def _commit(self, operations: list[tuple[str, Any, dict[str, Any] | None]]) -> None:
        for offset in range(0, len(operations), 200):
            for attempt in range(1, MAX_MATCH_ATTEMPTS + 1):
                try:
                    batch = self.db.batch()
                    for operation, reference, payload in operations[offset:offset + 200]:
                        if operation == "delete":
                            batch.delete(reference)
                        else:
                            batch.set(reference, payload or {}, merge=True)
                    batch.commit(timeout=90)
                    break
                except Exception as exc:
                    if attempt == MAX_MATCH_ATTEMPTS:
                        raise BackendError(
                            f"Legacy metadata repair batch {offset // 200 + 1} failed after {attempt} attempts: {type(exc).__name__}: {exc}",
                            status_code=500,
                            code="legacy_metadata_repair_retry_exhausted",
                        ) from exc
                    time.sleep(attempt)

    def repair(self, *, on_progress: MetadataRepairProgress | None = None) -> dict[str, int]:
        league_snapshots = list(self.db.collection("leagues").stream(retry=None, timeout=30))
        team_snapshots = list(self.db.collection("teams").stream(retry=None, timeout=60))
        stadium_snapshots = list(self.db.collection("stadiums").stream(retry=None, timeout=60))
        contract_snapshots = list(self.db.collection_group("contracts").stream(retry=None, timeout=60))
        english_teams = [snapshot for snapshot in team_snapshots if snapshot.id.startswith("E-")]
        player_contracts = [
            snapshot for snapshot in contract_snapshots
            if snapshot.reference.path.split("/")[:3:2] == ["players", "contracts"]
        ]
        total = len(league_snapshots) + len(COMPETITION_TYPES) + len(team_snapshots) + len(stadium_snapshots) + len(english_teams) + len(player_contracts)
        processed = 0
        counts = {
            "leaguesConfigured": 0, "leaguesDeleted": 0,
            "teamSeasonsMerged": 0, "teamSeasonsDeleted": 0, "teamsRestored": 0,
            "stadiumHomeTeamsNormalized": 0, "teamStadiumsRestored": 0,
            "contractsNormalized": 0, "contractsDeleted": 0, "contractConflicts": 0,
            "contractCompetitionTypesAssigned": 0,
        }

        def report() -> None:
            if on_progress:
                on_progress(processed, total, dict(counts))

        report()
        league_operations: list[tuple[str, Any, dict[str, Any] | None]] = []
        existing_leagues = {snapshot.id: snapshot for snapshot in league_snapshots}
        now = datetime.now(timezone.utc)
        for league_id, competition_type in COMPETITION_TYPES.items():
            existing = existing_leagues.get(league_id)
            payload: dict[str, Any] = {
                "competitionType": competition_type, "active": True,
                "updatedAt": now, "updatedBy": "legacy-metadata-repair",
            }
            if existing is None:
                payload.update({"name": league_id, "createdAt": now, "createdBy": "legacy-metadata-repair"})
            league_operations.append(("set", self.db.document(f"leagues/{league_id}"), payload))
            counts["leaguesConfigured"] += 1
        for snapshot in league_snapshots:
            processed += 1
            if snapshot.id not in COMPETITION_TYPES:
                league_operations.append(("delete", snapshot.reference, None))
                counts["leaguesDeleted"] += 1
        self._commit(league_operations)
        processed += len(COMPETITION_TYPES)
        report()

        # Stadium documents used display names such as "Liverpool" or
        # "Spurs" in homeTeamId.  Normalize them to the actual teams/{id}
        # reference, then use that reference to fill a genuinely missing team
        # stadiumId.  The team document remains the management source of truth.
        team_ids_by_label: dict[str, str] = {}
        team_ids_by_stadium: dict[str, str] = {}
        for team_snapshot in team_snapshots:
            document = team_snapshot.to_dict() or {}
            for label in (document.get("name"), document.get("nameFull"), document.get("nameShort")):
                if key := _legacy_label_key(label):
                    team_ids_by_label[key] = team_snapshot.id
            if stadium_id := document.get("stadiumId"):
                team_ids_by_stadium[str(stadium_id)] = team_snapshot.id
        stadium_ids_by_team: dict[str, list[str]] = defaultdict(list)
        stadium_operations: list[tuple[str, Any, dict[str, Any] | None]] = []
        for stadium_snapshot in stadium_snapshots:
            document = stadium_snapshot.to_dict() or {}
            team_id = team_ids_by_stadium.get(stadium_snapshot.id) or team_ids_by_label.get(_legacy_label_key(document.get("homeTeamId")))
            if team_id:
                stadium_ids_by_team[team_id].append(stadium_snapshot.id)
                if document.get("homeTeamId") != team_id:
                    stadium_operations.append(("set", stadium_snapshot.reference, {
                        "homeTeamId": team_id, "updatedAt": now, "updatedBy": "legacy-metadata-repair",
                    }))
                    counts["stadiumHomeTeamsNormalized"] += 1
            processed += 1
        for team_snapshot in team_snapshots:
            document = team_snapshot.to_dict() or {}
            candidates = stadium_ids_by_team.get(team_snapshot.id, [])
            if not document.get("stadiumId") and len(candidates) == 1:
                stadium_operations.append(("set", team_snapshot.reference, {
                    "stadiumId": candidates[0], "updatedAt": now, "updatedBy": "legacy-metadata-repair",
                }))
                counts["teamStadiumsRestored"] += 1
            processed += 1
        self._commit(stadium_operations)
        report()

        for team_snapshot in english_teams:
            team_data = team_snapshot.to_dict() or {}
            season_snapshots = list(team_snapshot.reference.collection("seasons").stream(retry=None, timeout=30))
            groups: dict[str, list[Any]] = defaultdict(list)
            for season_snapshot in season_snapshots:
                groups[normalize_season_id(season_snapshot.id)].append(season_snapshot)
            operations: list[tuple[str, Any, dict[str, Any] | None]] = []
            for season_id, snapshots in groups.items():
                payloads = [snapshot.to_dict() or {} for snapshot in snapshots]
                canonical = next((snapshot for snapshot in snapshots if snapshot.id == season_id), None)
                ordered_payloads = ([canonical.to_dict() or {}] if canonical is not None else []) + [
                    payload for snapshot, payload in zip(snapshots, payloads)
                    if canonical is None or snapshot.id != canonical.id
                ]
                merged = self._merge_prefer_existing(ordered_payloads)
                competition_ids = sorted({competition for payload in payloads for competition in self._season_competitions(payload)})
                league_ids = [competition for competition in competition_ids if COMPETITION_TYPES.get(competition) == "league"]
                cup_ids = [competition for competition in competition_ids if COMPETITION_TYPES.get(competition) == "cup"]
                if competition_ids:
                    merged.update({
                        "competitionIds": competition_ids,
                        "leagueIds": league_ids,
                        "cupIds": cup_ids,
                        "leagueId": league_ids[0] if league_ids else competition_ids[0],
                    })
                merged.update({"updatedAt": now, "updatedBy": "legacy-metadata-repair"})
                target = team_snapshot.reference.collection("seasons").document(season_id)
                operations.append(("set", target, merged))
                if any(snapshot.id != season_id for snapshot in snapshots):
                    counts["teamSeasonsMerged"] += 1
                for snapshot in snapshots:
                    if snapshot.id != season_id:
                        operations.append(("delete", snapshot.reference, None))
                        counts["teamSeasonsDeleted"] += 1
            current_league = str(team_data.get("currentLeagueId") or "")
            if COMPETITION_TYPES.get(current_league) == "cup":
                operations.append(("set", team_snapshot.reference, {
                    "currentLeagueId": "EPL", "updatedAt": now, "updatedBy": "legacy-metadata-repair",
                }))
                counts["teamsRestored"] += 1
            self._commit(operations)
            processed += 1
            report()

        contract_groups: dict[str, list[Any]] = defaultdict(list)
        for snapshot in player_contracts:
            document = snapshot.to_dict() or {}
            path = snapshot.reference.path.split("/")
            team_id = str(document.get("teamId") or "")
            start = normalize_legacy_date(document.get("from"))
            if len(path) == 4 and team_id and start:
                contract_groups[f"players/{path[1]}/contracts/{team_id}_{start}"].append(snapshot)
            else:
                processed += 1
        contract_operations: list[tuple[str, Any, dict[str, Any] | None]] = []
        for target_path, snapshots in contract_groups.items():
            normalized_documents: list[dict[str, Any]] = []
            requires_write = False
            for snapshot in snapshots:
                document = dict(snapshot.to_dict() or {})
                normalized_from = normalize_legacy_date(document.get("from"))
                normalized_to = normalize_legacy_contract_end(document.get("to"))
                if snapshot.reference.path != target_path or document.get("from") != normalized_from or document.get("to") != normalized_to:
                    requires_write = True
                document["from"] = normalized_from
                document["to"] = normalized_to
                competition_type = COMPETITION_TYPES.get(str(document.get("leagueId") or ""))
                if competition_type and document.get("competitionType") != competition_type:
                    document["competitionType"] = competition_type
                    requires_write = True
                    counts["contractCompetitionTypesAssigned"] += 1
                normalized_documents.append(document)
            signatures = {
                # A contract belongs to a player and a team, not to one
                # competition.  EPL/UCL source rows therefore must not split
                # the same player contract into two documents.
                tuple(document.get(key) for key in ("teamId", "from", "to", "no", "pos"))
                for document in normalized_documents
            }
            if len(signatures) != 1:
                counts["contractConflicts"] += 1
                processed += len(snapshots)
                report()
                continue
            if not requires_write:
                processed += len(snapshots)
                report()
                continue
            target = self.db.document(target_path)
            canonical_index = next((index for index, snapshot in enumerate(snapshots) if snapshot.reference.path == target_path), 0)
            ordered_documents = [normalized_documents[canonical_index]] + [
                document for index, document in enumerate(normalized_documents) if index != canonical_index
            ]
            merged = self._merge_prefer_existing(ordered_documents)
            merged.update({"updatedAt": now, "updatedBy": "legacy-metadata-repair"})
            contract_operations.append(("set", target, merged))
            if any(snapshot.reference.path != target_path for snapshot in snapshots):
                counts["contractsNormalized"] += 1
            for snapshot in snapshots:
                if snapshot.reference.path != target_path:
                    contract_operations.append(("delete", snapshot.reference, None))
                    counts["contractsDeleted"] += 1
            processed += len(snapshots)
            report()
        self._commit(contract_operations)
        return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Replace legacy SQL dump matches in JPD-DID Firestore.")
    parser.add_argument("sql_file", type=Path, help="Path to a UTF-8 mysqldump file")
    args = parser.parse_args()
    try:
        result = BuildLegacyImport().import_file(args.sql_file)
    except (OSError, UnicodeDecodeError) as exc:
        parser.error(f"Cannot read SQL file: {exc}")
    print(
        f"Imported {result.matches_replaced} matches, "
        f"{result.documents_written} documents, {result.records_written} raw records."
    )


# SQL-to-Firestore parity validation for the importer above.
"""Read-only parity audit between a legacy SQL dump and its Firestore import."""





AuditProgress = Callable[[dict[str, int]], None]
AUDIT_DIRECTORY = PROJECT_ROOT / "backend" / "data" / "audit"
VOLATILE_FIELDS = {"createdAt", "updatedAt", "kpiComputedAt"}
DERIVED_RECORDING_FIELDS = {"teamRating", "ratingBasedOn", "ratingInputFingerprint", "kpiSourceFingerprint"}
DERIVED_PLAYER_STAT_FIELDS = {
    "scoreRel", "scoreAbs", "score", "jmx", "apx", "apxGrade",
    "tpx", "tpxGrade", "fpx", "fpxGrade", "ratingBasedOn",
}
MAX_AUDIT_EXAMPLES = 100
RECORDING_SUBCOLLECTIONS = ("records", "paths", "playerStats", "cards")


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        items = list(value.items())
        result = {str(key): _json_value(item) for key, item in items[:10]}
        if len(items) > 10:
            result["__truncated__"] = f"{len(items) - 10} entries omitted"
        return result
    if isinstance(value, (list, tuple)):
        result = [_json_value(item) for item in value[:10]]
        if len(value) > 10:
            result.append(f"{len(value) - 10} entries omitted")
        return result
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, datetime):
        return "datetime"
    return type(value).__name__


class AuditCollector:
    """Keep complete aggregate coverage without writing one row per repeated field."""

    def __init__(self) -> None:
        self.category_counts: Counter[str] = Counter()
        self.examples: list[dict[str, Any]] = []
        self._unexpected_paths: set[str] = set()
        self._groups: dict[tuple[str, str, str, str | None, str | None], dict[str, Any]] = {}
        self.total = 0

    @staticmethod
    def _document_shape(document_path: str) -> str:
        parts = document_path.split("/")
        if len(parts) < 4:
            return document_path
        if len(parts) == 4:
            return "matches/{gmId}/recordings/{side}"
        return f"matches/{{gmId}}/recordings/{{side}}/{parts[4]}/{{documentId}}"

    @staticmethod
    def _field_shape(field_path: str | None) -> str:
        if not field_path:
            return ""
        parts = field_path.split(".")
        if parts[0] == "lineup" and len(parts) > 1:
            parts[1] = "{playerId}"
        return ".".join(parts)

    def add(self, item: dict[str, Any]) -> None:
        self.total += 1
        category = str(item["category"])
        self.category_counts[category] += 1
        if category == "document_unexpected":
            self._unexpected_paths.add(str(item["documentPath"]))
        field_path = item.get("fieldPath")
        source = item.get("source")
        message = item.get("message")
        key = (
            category,
            self._document_shape(str(item["documentPath"])),
            self._field_shape(str(field_path) if field_path else None),
            str(source) if source else None,
            str(message) if message else None,
        )
        group = self._groups.setdefault(key, {
            "category": category,
            "documentShape": key[1],
            "fieldPath": key[2] or None,
            "source": source,
            "message": message,
            "count": 0,
            "affectedTargets": set(),
            "sample": None,
        })
        group["count"] += 1
        if item.get("gmId"):
            group["affectedTargets"].add(f"{item['gmId']}/{item.get('side') or '-'}")
        if group["sample"] is None:
            group["sample"] = item
        if len(self.examples) < MAX_AUDIT_EXAMPLES:
            self.examples.append(item)

    def groups(self) -> list[dict[str, Any]]:
        values: list[dict[str, Any]] = []
        for group in self._groups.values():
            values.append({
                **{key: value for key, value in group.items() if key != "affectedTargets"},
                "affectedTargets": sorted(group["affectedTargets"]),
            })
        return sorted(values, key=lambda item: (-int(item["count"]), str(item["category"]), str(item["fieldPath"])))

    def unexpected_paths(self) -> list[str]:
        return sorted(self._unexpected_paths)


def _schema_for_path(path: str) -> type[BaseModel] | None:
    contract = storage_contract_for_path(path)
    return contract.model if contract else None


def _recording_schema_for_path(path: str) -> type[BaseModel] | None:
    parts = path.split("/")
    return RecordingDoc if len(parts) == 4 and parts[0] == "matches" and parts[2] == "recordings" else _schema_for_path(path)


def _is_derived_field(document_path: str, field_path: tuple[str, ...]) -> bool:
    if not field_path:
        return False
    if field_path[-1] in VOLATILE_FIELDS:
        return True
    if "/recordings/" in document_path and "/playerStats/" not in document_path:
        return field_path[0] in DERIVED_RECORDING_FIELDS
    if "/playerStats/" in document_path:
        return field_path[0] in DERIVED_PLAYER_STAT_FIELDS
    return False


def _diagnostic(
    collector: AuditCollector,
    *,
    category: str,
    document_path: str,
    field_path: tuple[str, ...] = (),
    expected: Any = None,
    actual: Any = None,
    message: str | None = None,
    source: str | None = None,
) -> None:
    match = document_path.split("/")[1] if document_path.startswith("matches/") else None
    side = document_path.split("/")[3] if document_path.count("/") >= 3 and "/recordings/" in document_path else None
    item: dict[str, Any] = {
        "category": category,
        "gmId": match,
        "side": side,
        "documentPath": document_path,
    }
    if field_path:
        item["fieldPath"] = ".".join(field_path)
    scope = storage_field_scope(document_path, field_path)
    if scope != "outside-contract":
        item["contractScope"] = scope
    if source:
        item["source"] = source
    if message:
        item["message"] = message
    if category in {
        "field_missing", "field_unexpected", "value_mismatch", "type_mismatch",
        "importer_schema_mismatch", "firestore_schema_mismatch",
    }:
        item["expected"] = _json_value(expected)
        item["expectedType"] = _type_name(expected)
        item["actual"] = _json_value(actual)
        item["actualType"] = _type_name(actual)
    collector.add(item)


def _recording_key(document_path: str) -> tuple[str, str] | None:
    parts = document_path.split("/")
    if len(parts) < 4 or parts[0] != "matches" or parts[2] != "recordings":
        return None
    return parts[1], parts[3]


def _compare_values(
    expected: Any,
    actual: Any,
    *,
    document_path: str,
    field_path: tuple[str, ...],
    collector: AuditCollector,
) -> None:
    if _is_derived_field(document_path, field_path):
        return
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            _diagnostic(collector, category="type_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual)
            return
        for key in expected:
            next_path = (*field_path, key)
            if key not in actual:
                _diagnostic(collector, category="field_missing", document_path=document_path, field_path=next_path, expected=expected[key], actual=None)
            else:
                _compare_values(expected[key], actual[key], document_path=document_path, field_path=next_path, collector=collector)
        for key in actual:
            next_path = (*field_path, key)
            if key not in expected and not _is_derived_field(document_path, next_path):
                _diagnostic(collector, category="field_unexpected", document_path=document_path, field_path=next_path, expected=None, actual=actual[key])
        return
    if isinstance(expected, list):
        if not isinstance(actual, list):
            _diagnostic(collector, category="type_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual)
            return
        if len(expected) != len(actual):
            _diagnostic(collector, category="value_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual, message="array length differs")
            return
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual)):
            _compare_values(expected_item, actual_item, document_path=document_path, field_path=(*field_path, str(index)), collector=collector)
        return
    # Firestore returns DatetimeWithNanoseconds, a datetime subclass. It is
    # semantically the same value as the Python datetime emitted by the SQL
    # importer and must not be reported as a type mismatch.
    if isinstance(expected, datetime) and isinstance(actual, datetime):
        if expected != actual:
            _diagnostic(collector, category="value_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual)
    elif type(expected) is not type(actual):
        _diagnostic(collector, category="type_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual)
    elif expected != actual:
        _diagnostic(collector, category="value_mismatch", document_path=document_path, field_path=field_path, expected=expected, actual=actual)


def _validate_schema(
    model: type[BaseModel] | None,
    document: dict[str, Any],
    *,
    document_path: str,
    source: str,
    collector: AuditCollector,
) -> None:
    if model is None:
        return
    try:
        model.model_validate(document)
    except ValidationError as exc:
        category = "importer_schema_mismatch" if source == "importer" else "firestore_schema_mismatch"
        for error in exc.errors(include_url=False):
            _diagnostic(
                collector,
                category=category,
                document_path=document_path,
                field_path=tuple(str(item) for item in error["loc"]),
                expected=storage_field_expectation(document_path, tuple(str(item) for item in error["loc"])),
                actual=error.get("input"),
                message=f"{error['type']}: {error['msg']}",
                source=source,
            )


def _report_path(gm_ids: set[str]) -> Path:
    ordered = sorted(gm_ids)
    suffix = "empty" if not ordered else f"{ordered[0][-4:]}_{ordered[-1][-4:]}"
    return AUDIT_DIRECTORY / f"legacy_firestore_import_{suffix}.json"


class LegacyFirestoreImportAudit:
    """Compare importer output with Firestore without writing any document."""

    def __init__(self, data: JpdDidData | None = None) -> None:
        self.data = data or JpdDidData()

    def verify(self, sql: str, *, league_id: str = 'ALL', on_progress: AuditProgress | None = None) -> dict[str, Any]:
        expected_documents, gm_ids, record_count = BuildLegacyImport(self.data).build_expected_match_documents(sql, league_id=league_id)
        if not gm_ids:
            raise BackendError("SQL dump has no valid gm_id", status_code=422, code="legacy_games_missing")
        expected_by_match: dict[str, list[str]] = defaultdict(list)
        expected_by_recording: dict[tuple[str, str], set[str]] = defaultdict(set)
        for path in expected_documents:
            expected_by_match[path.split("/")[1]].append(path)
            if (recording_key := _recording_key(path)) is not None:
                expected_by_recording[recording_key].add(path)
        collector = AuditCollector()
        documents_compared = 0
        documents_actual = 0
        matches_processed = 0
        if on_progress:
            on_progress({"matchesTotal": len(gm_ids), "matchesProcessed": 0, "documentsTotal": len(expected_documents), "documentsCompared": 0})

        for gm_id in sorted(gm_ids):
            paths = expected_by_match[gm_id]
            actual_documents: dict[str, dict[str, Any]] = {}
            for offset in range(0, len(paths), 300):
                references = [self.data.db.document(path) for path in paths[offset:offset + 300]]
                for snapshot in self.data.db.get_all(references, retry=None, timeout=30):
                    if snapshot.exists:
                        actual_documents[snapshot.reference.path] = snapshot.to_dict() or {}

            # The SQL importer owns these collections. Enumerating them also catches
            # records stored under an unexpected document ID, rather than treating
            # them only as a missing expected document.
            for side in ("H", "A"):
                expected_recording_paths = expected_by_recording.get((gm_id, side))
                if not expected_recording_paths:
                    continue
                recording_ref = self.data.db.collection("matches").document(gm_id).collection("recordings").document(side)
                for collection_name in RECORDING_SUBCOLLECTIONS:
                    for snapshot in recording_ref.collection(collection_name).stream(retry=None, timeout=30):
                        actual_documents.setdefault(snapshot.reference.path, snapshot.to_dict() or {})
            for path in paths:
                expected = expected_documents[path]
                model = _recording_schema_for_path(path)
                _validate_schema(model, expected, document_path=path, source="importer", collector=collector)
                actual = actual_documents.get(path)
                if actual is None:
                    _diagnostic(collector, category="document_missing", document_path=path, expected=expected, actual=None)
                else:
                    _validate_schema(model, actual, document_path=path, source="firestore", collector=collector)
                    _compare_values(expected, actual, document_path=path, field_path=(), collector=collector)
                documents_compared += 1
            expected_paths = set(paths)
            for path in sorted(set(actual_documents) - expected_paths):
                _diagnostic(
                    collector,
                    category="document_unexpected",
                    document_path=path,
                    expected=None,
                    actual=actual_documents[path],
                    message="Firestore document is outside the SQL importer output",
                )
            documents_actual += len(actual_documents)
            matches_processed += 1
            if on_progress:
                on_progress({"matchesTotal": len(gm_ids), "matchesProcessed": matches_processed, "documentsTotal": len(expected_documents), "documentsCompared": documents_compared})

        summary = {
            "matches": len(gm_ids),
            "records": record_count,
            "documentsExpected": len(expected_documents),
            "documentsCompared": documents_compared,
            "documentsActual": documents_actual,
            "passed": collector.total == 0,
            "diagnostics": collector.total,
            "diagnosticGroups": len(collector.groups()),
            **dict(sorted(collector.category_counts.items())),
        }
        report = {
            "summary": summary,
            "examples": collector.examples,
            "groups": collector.groups(),
            # A repair only ever deletes these exact verifier-discovered RAW
            # document paths; it never recursively scans or touches snapshots.
            "repairPaths": collector.unexpected_paths(),
        }
        report_path = _report_path(gm_ids)
        AUDIT_DIRECTORY.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "summary": summary,
            "reportPath": str(report_path),
            "examples": collector.examples,
        }

    def repair_report(self, report_path: Path) -> dict[str, int]:
        """Delete only the unexpected RAW documents from one completed audit report."""
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BackendError(f"Cannot read legacy audit report: {report_path}", status_code=422, code="legacy_repair_report_invalid") from exc
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        paths = report.get("repairPaths")
        if not isinstance(paths, list):
            # Reports created before repairPaths existed retained up to 100
            # examples. Accept them only when that list is provably complete.
            paths = [
                item.get("documentPath")
                for item in report.get("examples", [])
                if isinstance(item, dict) and item.get("category") == "document_unexpected"
            ]
        target_paths = sorted({path for path in paths if isinstance(path, str)})
        expected_count = int(summary.get("document_unexpected", 0))
        if len(target_paths) != expected_count:
            raise BackendError(
                f"Legacy repair report is incomplete: expected {expected_count} paths, found {len(target_paths)}",
                status_code=422,
                code="legacy_repair_report_incomplete",
            )
        for path in target_paths:
            parts = path.split("/")
            if (
                len(parts) != 6
                or parts[0] != "matches"
                or parts[2] != "recordings"
                or parts[4] not in RECORDING_SUBCOLLECTIONS
                or not all(parts)
            ):
                raise BackendError(f"Refusing non-RAW repair path: {path}", status_code=422, code="legacy_repair_path_invalid")
        deleted = 0
        for offset in range(0, len(target_paths), 200):
            batch = self.data.db.batch()
            for path in target_paths[offset:offset + 200]:
                batch.delete(self.data.db.document(path))
            batch.commit(timeout=60)
            deleted += len(target_paths[offset:offset + 200])
        return {"targets": len(target_paths), "deleted": deleted}


if __name__ == "__main__":
    main()
