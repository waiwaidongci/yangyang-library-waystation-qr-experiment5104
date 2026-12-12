"""Register and execute backup commands without opening the live service."""
import argparse
import json
from pathlib import Path
import sqlite3

from .domain import research
from .errors import ServiceError
from .snapshot import create
from .snapshot_report import inspect


def digest_arg(value):
    normalized = value.lower()
    if len(normalized) != 64 or any(character not in '0123456789abcdef' for character in normalized):
        raise argparse.ArgumentTypeError('Use a full 64-character SHA-256 digest')
    return normalized


def register(commands):
    backup = commands.add_parser('snapshot', help='Write a consistent SQLite backup to a new file')
    backup.add_argument('target', help='New snapshot file within an existing directory')
    backup.add_argument('--research-copy', metavar='SUBMISSION',
                        help='Also hand the research office the anonymous copy for this submission')
    verify = commands.add_parser('inspect-snapshot', help='Verify a backup and report table row counts')
    verify.add_argument('file', help='Path to a standalone snapshot')
    verify.add_argument('--sha256', type=digest_arg, help='Expected SHA-256')


def research_manifest(live, submission):
    """Read one delivered copy even when the live database was rolled back."""
    live = Path(live).resolve(strict=True)
    with sqlite3.connect(live.as_uri() + '?mode=ro', uri=True, timeout=5) as db:
        db.row_factory = sqlite3.Row
        records = research.known_records(db, research.ledger_for(live))
    record = records.get(research.submission_identifier(submission))
    if record is None:
        raise ServiceError(404, 'unknown_submission', 'Submission does not exist')
    return research.describe(record)


def execute(args):
    try:
        if args.command == 'snapshot':
            manifest = inspect(create(args.db, args.target))
            if args.research_copy is not None:
                manifest['research_copy'] = research_manifest(args.db, args.research_copy)
            return manifest
        if args.command == 'inspect-snapshot':
            return inspect(args.file, expected_digest=args.sha256)
    except FileExistsError as exc:
        raise ServiceError(409, 'snapshot_exists', str(exc)) from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ServiceError(422, 'snapshot_unavailable', str(exc)) from exc
    raise ValueError('Unknown maintenance command')
