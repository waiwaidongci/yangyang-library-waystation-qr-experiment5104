"""First-visit cohorts and anonymous research copies.

A copy hands the research office a partition of the selected readers into
groups of three.  Every triple mixes readers who found a seat with readers who
did not, and a reader's triple is fixed for the whole publication experiment so
later copies stay consistent with earlier ones.  The copy itself only carries,
per group, the distinct zones, the distinct whole hours, and the located /
not-located counts taken from each reader's first card.  Reader-to-group
assignments stay with the service and are resolved by submission identifier.

Submitted copies are also appended to a sidecar ledger next to the database.
The ledger is what keeps a delivered copy valid when the service is restored in
place from an older database backup: the research office's copy is standalone,
and the original submission identifier still resolves to the grouping recorded
when the copy was handed over.
"""
from functools import lru_cache
import fcntl
import json
import os
from pathlib import Path
import re

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import editions, events, strategy

FOUND = strategy.LABELS[0]
GROUP_SIZE = 3
MAX_READERS = 12
LATE_WINDOW = 2 * strategy.WINDOW
HOUR_SECONDS = 3600
SUBMISSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')
READER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS research_submission(
        submission TEXT PRIMARY KEY, scope TEXT NOT NULL, epoch INTEGER NOT NULL,
        at INTEGER NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS research_group(
        scope TEXT NOT NULL, epoch INTEGER NOT NULL, grp INTEGER NOT NULL,
        submission TEXT NOT NULL REFERENCES research_submission(submission),
        zones TEXT NOT NULL, hours TEXT NOT NULL,
        located INTEGER NOT NULL, not_located INTEGER NOT NULL,
        PRIMARY KEY(scope, epoch, grp)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS research_member(
        scope TEXT NOT NULL, epoch INTEGER NOT NULL, reader TEXT NOT NULL,
        grp INTEGER NOT NULL,
        PRIMARY KEY(scope, epoch, reader),
        FOREIGN KEY(scope, epoch, grp) REFERENCES research_group(scope, epoch, grp)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS research_copy_group(
        submission TEXT NOT NULL REFERENCES research_submission(submission),
        scope TEXT NOT NULL, epoch INTEGER NOT NULL, grp INTEGER NOT NULL,
        PRIMARY KEY(submission, grp),
        FOREIGN KEY(scope, epoch, grp) REFERENCES research_group(scope, epoch, grp)
    )''')


def submission_identifier(value):
    if not isinstance(value, str) or not SUBMISSION.fullmatch(value):
        raise ValueError('submission must be a 1–128 character identifier')
    return value


def reader_identifier(value):
    if not isinstance(value, str) or not READER.fullmatch(value):
        raise ValueError('Reader identifiers must be 1–128 characters')
    return value


def database_file(db):
    for row in db.execute('PRAGMA database_list'):
        if row[1] == 'main':
            return row[2] or ''
    return ''


def ledger_for(path):
    if not path:
        return CopyLedger(None)
    return CopyLedger(str(Path(path).resolve()) + '.research.jsonl')


class CopyLedger:
    """Append-only durable log of private copy records, independent of backups."""

    def __init__(self, path):
        self.path = Path(path) if path else None

    def records(self):
        if self.path is None or not self.path.exists():
            return []
        with self.path.open('rb') as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
            try:
                raw = stream.read()
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        records = []
        for line in raw.splitlines():
            if line.strip():
                records.append(json.loads(line))
        return records

    def append(self, record):
        if self.path is None:
            return
        line = (encode(record) + '\n').encode('utf-8')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            os.write(descriptor, line)
            os.fsync(descriptor)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def known_records(db, ledger):
    """Ledger entries and relational rows, keyed by submission identifier.

    The ledger is authoritative: a copy delivered before the live database was
    restored from an older backup must stay readable and unchanged.  A backup
    taken before this feature existed has no copy table at all; the ledger, if
    any, still answers.
    """
    records = {}
    for record in ledger.records():
        records[record['submission']] = record
    try:
        rows = list(db.execute('SELECT submission, body FROM research_submission'))
    except Exception:
        rows = []
    for row in rows:
        records.setdefault(row['submission'], json.loads(row['body']))
    return records


def current_ledger(db):
    return ledger_for(database_file(db))


def groups_for(records, scope, epoch):
    groups = {}
    for record in records.values():
        if record['scope'] != scope or record['epoch'] != epoch:
            continue
        for group in record['groups']:
            groups[group['group']] = group
    return groups


def located(card):
    return card['label'] == FOUND


def hour_of(card):
    return card['at'] // HOUR_SECONDS


def triple_group(number, members, cards):
    zones = sorted({cards[reader]['segment'] for reader in members})
    hours = sorted({hour_of(cards[reader]) for reader in members})
    found = sum(1 for reader in members if located(cards[reader]))
    return {'group': number, 'zones': zones, 'hours': hours,
            'located': found, 'not_located': GROUP_SIZE - found,
            'readers': list(members)}


def choose_triples(readers, cards):
    """Best legal partition of fresh readers, preferring zone clarity.

    The score is (readers in zone-homogeneous groups, readers in
    hour-homogeneous groups), compared lexicographically.  The result is
    Pareto-optimal: no legal partition can clarify one side without giving up
    people on the other.
    """
    count = len(readers)
    legal = {}
    for first in range(count):
        for second in range(first + 1, count):
            for third in range(second + 1, count):
                members = (first, second, third)
                found = sum(1 for index in members if located(cards[readers[index]]))
                if not 0 < found < GROUP_SIZE:
                    continue
                zones = {cards[readers[index]]['segment'] for index in members}
                hours = {hour_of(cards[readers[index]]) for index in members}
                legal[members] = (int(len(zones) == 1), int(len(hours) == 1))

    @lru_cache(maxsize=None)
    def solve(mask):
        if mask == 0:
            return 0, 0, ()
        first = (mask & -mask).bit_length() - 1
        remaining = [index for index in range(first + 1, count) if mask & (1 << index)]
        best = None
        for left in range(len(remaining)):
            for right in range(left + 1, len(remaining)):
                triple = (first, remaining[left], remaining[right])
                flags = legal.get(triple)
                if flags is None:
                    continue
                cleared = mask & ~(1 << triple[0]) & ~(1 << triple[1]) & ~(1 << triple[2])
                rest = solve(cleared)
                if rest is None:
                    continue
                candidate = (rest[0] + GROUP_SIZE * flags[0],
                             rest[1] + GROUP_SIZE * flags[1], (triple,) + rest[2])
                if best is None or candidate[:2] > best[:2]:
                    best = candidate
        return best

    solution = solve((1 << count) - 1)
    if solution is None:
        raise ServiceError(409, 'unpartitionable_batch',
                           'The selected readers cannot be split into mixed-outcome triples')
    return [(readers[first], readers[second], readers[third])
            for first, second, third in solution[2]]


def plan_groups(cards, existing, expanded):
    """Split the expanded selection into stable triples, reusing earlier groups.

    A reader already placed in a triple keeps that triple for every later copy,
    because the research office compares copies side by side: within each copy a
    triple is present whole or absent whole.  Circling only part of a known
    triple therefore pulls in the other companions rather than splitting it.
    """
    membership = {reader: grp for grp, group in existing.items() for reader in group['readers']}
    chosen = set()
    fresh = []
    for reader in sorted(expanded):
        grp = membership.get(reader)
        if grp is None:
            fresh.append(reader)
        else:
            chosen.add(grp)
    if len(fresh) % GROUP_SIZE:
        raise ServiceError(409, 'unpartitionable_batch',
                           'The selected readers cannot be split into mixed-outcome triples')
    number = max(existing) + 1 if existing else 1
    groups = [dict(existing[grp], readers=list(existing[grp]['readers'])) for grp in sorted(chosen)]
    for members in choose_triples(fresh, cards):
        groups.append(triple_group(number, members, cards))
        number += 1
    return groups


def clarity(groups):
    zone = sum(len(group['readers']) for group in groups if len(group['zones']) == 1)
    hour = sum(len(group['readers']) for group in groups if len(group['hours']) == 1)
    return zone, hour


def assignments_of(groups):
    return {reader: group['group'] for group in groups for reader in group['readers']}


def public_copy(record):
    groups = [{name: group[name] for name in ('group', 'zones', 'hours', 'located', 'not_located')}
              for group in record['groups']]
    return {'submission': record['submission'], 'groups': groups}


def describe(record, *, created=None):
    """Operator view: anonymous copy plus the private reader-to-group map."""
    copy = public_copy(record)
    groups = record['groups']
    assignments = assignments_of(groups)
    zone_view, hour_view = record['zone_view'], record['hour_view']
    result = {'submission': record['submission'], 'scope': record['scope'],
              'epoch': record['epoch'], 'at': record['at'],
              'groups': copy['groups'], 'copy': copy, 'assignments': assignments,
              'members': {str(group['group']): list(group['readers']) for group in groups},
              'readers': len(assignments),
              'located': sum(group['located'] for group in groups),
              'not_located': sum(group['not_located'] for group in groups),
              'clarity': {'zone': zone_view, 'hour': hour_view},
              'zone_readers': zone_view, 'hour_readers': hour_view}
    if created is not None:
        result['created'] = created
    return result


def mirror(db, record):
    """Copy the ledger record into relational tables for inspection."""
    try:
        db.execute('''INSERT OR IGNORE INTO research_submission(submission,scope,epoch,at,digest,body)
            VALUES(?,?,?,?,?,?)''', (record['submission'], record['scope'], record['epoch'],
                                     record['at'], record['digest'], encode(record)))
    except Exception:
        # A snapshot restored from before this feature has no copy tables; the
        # ledger remains the durable record and reading still works.
        return
    for group in record['groups']:
        db.execute('''INSERT OR IGNORE INTO research_group
            (scope,epoch,grp,submission,zones,hours,located,not_located)
            VALUES(?,?,?,?,?,?,?,?)''', (record['scope'], record['epoch'], group['group'],
                                         record['submission'], encode(group['zones']),
                                         encode(group['hours']), group['located'],
                                         group['not_located']))
        for reader in group['readers']:
            db.execute('INSERT OR IGNORE INTO research_member(scope,epoch,reader,grp) VALUES(?,?,?,?)',
                       (record['scope'], record['epoch'], reader, group['group']))
        db.execute('INSERT OR IGNORE INTO research_copy_group(submission,scope,epoch,grp) VALUES(?,?,?,?)',
                   (record['submission'], record['scope'], record['epoch'], group['group']))


def epoch_of(db, data):
    if 'epoch' in data:
        epoch = editions.integer(data['epoch'], 'epoch', 1)
        if db.execute('SELECT 1 FROM transition WHERE epoch=?', (epoch,)).fetchone() is None:
            raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
        return epoch
    return editions.active(db)['epoch']


def requested_readers(data):
    for name in ('readers', 'batch', 'members', 'subjects'):
        if name in data:
            values = data[name]
            if not isinstance(values, list) or not values:
                raise ValueError('readers must be a nonempty list of identifiers')
            clean = [reader_identifier(value) for value in values]
            if len(clean) != len(set(clean)):
                raise ValueError('readers must be unique')
            return clean
    return None


def selected_cards(db, scope, epoch, at, requested, existing):
    """First-visit cards for the circled readers plus their known companions."""
    cards = events.first_receipts(db, scope, epoch, at)
    selected = set(cards) if requested is None else set(requested)
    missing = sorted(selected - set(cards))
    if missing:
        raise ServiceError(409, 'unknown_reader',
                           'A selected reader has no first card issued by the cutoff')
    membership = {reader: grp for grp, group in existing.items() for reader in group['readers']}
    expanded = set(selected)
    for reader in selected:
        grp = membership.get(reader)
        if grp is not None:
            expanded.update(existing[grp]['readers'])
    absent = sorted(reader for reader in expanded if reader not in cards)
    if absent:
        raise ServiceError(409, 'inconsistent_batch',
                           'A known triple has companions without a first card for this experiment')
    if len(expanded) > MAX_READERS:
        raise ValueError(f'A copy covers at most {MAX_READERS} readers')
    return cards, expanded


def require_answers(cards, expanded, at):
    pending = [reader for reader in expanded if cards[reader]['label'] is None]
    if not pending:
        return
    waiting = any(at < cards[reader]['at'] + LATE_WINDOW for reader in pending)
    if waiting:
        raise ServiceError(409, 'first_visit_pending',
                           'First-visit feedback is still inside the late window; retry later')
    raise ServiceError(409, 'first_visit_missing',
                       'First-visit feedback was not delivered before the late window closed')


def submit(db, data, policy):
    submission = submission_identifier(data['submission'])
    scope = editions.identifier(data['scope'], 'scope')
    at = editions.integer(data['at'], 'at')
    requested = requested_readers(data)
    epoch = epoch_of(db, data)
    digest = payload_hash({'scope': scope, 'epoch': epoch, 'at': at,
                           'readers': sorted(requested) if requested is not None else None})
    ledger = current_ledger(db)
    records = known_records(db, ledger)
    previous = records.get(submission)
    if previous is not None:
        if previous['digest'] != digest:
            raise ServiceError(409, 'submission_conflict',
                               'Submission identifier was used for different input')
        mirror(db, previous)
        return describe(previous, created=False)
    existing = groups_for(records, scope, epoch)
    cards, expanded = selected_cards(db, scope, epoch, at, requested, existing)
    if not expanded:
        raise ServiceError(409, 'empty_batch', 'No reader has a first card by the cutoff')
    require_answers(cards, expanded, at)
    groups = plan_groups(cards, existing, expanded)
    zone, hour = clarity(groups)
    record = {'submission': submission, 'scope': scope, 'epoch': epoch, 'at': at,
              'digest': digest, 'groups': groups, 'zone_view': zone, 'hour_view': hour}
    mirror(db, record)
    # The ledger is the durable delivery point: a copy recorded here stays
    # readable even if the live database is later restored from an older backup.
    ledger.append(record)
    return describe(record, created=True)


def read(db, data):
    submission = submission_identifier(data['submission'])
    records = known_records(db, current_ledger(db))
    record = records.get(submission)
    if record is None:
        raise ServiceError(404, 'unknown_submission', 'Submission does not exist')
    return describe(record)
