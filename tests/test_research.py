"""First-visit headcounts and anonymous research copies."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import research, strategy, workflow
from service.errors import ServiceError
from service import maintenance, snapshot

ZONES = ('z1', 'z2', 'z3')
HOURS = (0, 1, 2)
LABELS = strategy.LABELS


class Batch:
    """A publication experiment with distinct readers and reproducible cards."""

    def __init__(self, case, path=None):
        self.directory = TemporaryDirectory()
        case.addCleanup(self.directory.cleanup)
        self.path = Path(path or self.directory.name) / 'batch.sqlite3'
        self.app = self.start()

    def start(self):
        return Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS, readers=workflow.READ_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def stage(self, epoch=0, at=0):
        self.call('stage-qr-prompts', {
            'name': 'trial', 'baseline': 'plain-board', 'ttl': 90, 'holdout_bp': 0,
            'entries': [
                {'key': 'plain-board', 'label': 'plain board', 'zones': list(ZONES),
                 'capacities': 20, 'needs_camera': False},
                {'key': 'scan-here', 'label': 'scan here', 'zones': list(ZONES),
                 'capacities': 20, 'needs_camera': False},
            ]})
        self.call('activate-qr-experiment', {'edition': 1, 'epoch': epoch, 'at': at})
        for key in ('plain-board', 'scan-here'):
            self.call('bind-prompt-monitor', {'scope': 's', 'key': key, 'expected_generation': 0, 'at': at})
            self.call('import-prompt-counters', {'scope': 's', 'key': key, 'generation': 1, 'sequence': 1,
                                                'schema': 1, 'at': at, 'payload': {'served': 1}})

    def card(self, receipt, reader, at, label=None, zone='z1', received=None):
        issued = self.call('assign-stop-qr-prompt', {
            'scope': 's', 'at': at, 'receipt': receipt, 'zone': zone, 'reader': reader,
            'family': 'visits', 'camera': False, 'spaces': 1})
        self.assert_selected(issued)
        if label is not None:
            self.call('record-qr-visit', {'receipt': receipt, 'event': 'event-' + receipt, 'at': at + 1,
                                          'received': at + 2 if received is None else received,
                                          'label': label})
        return issued

    @staticmethod
    def assert_selected(issued):
        if issued['selected'] is None:
            raise AssertionError('Card was not issued')

    def first_visits(self, at=9000):
        return self.call('read-first-visits', {'scope': 's', 'epoch': 1, 'at': at})

    def summary(self, at=9000):
        return self.call('read-feedback-summary', {'scope': 's', 'epoch': 1, 'at': at})

    def submit(self, submission, at=9000, **extra):
        return self.call('submit-research-copy',
                         {'submission': submission, 'scope': 's', 'epoch': 1, 'at': at, **extra})

    def read_copy(self, submission):
        return self.call('read-research-copy', {'submission': submission})

    def nine_readers(self):
        """Nine readers, three per zone and per hour; three found a seat."""
        reader = 0
        for hour in HOURS:
            for zone in ZONES:
                label = LABELS[0] if reader in (0, 4, 8) else LABELS[1 + reader % 2]
                self.card(f'c{reader}', f'r{reader}', hour * research.HOUR_SECONDS + 100, label, zone)
                reader += 1


class FirstVisitTests(unittest.TestCase):
    def setUp(self):
        self.batch = Batch(self)
        self.batch.stage()

    def test_repeat_cards_count_once_for_the_reader(self):
        batch = self.batch
        batch.nine_readers()
        for repeat in range(1, 4):
            batch.card(f'again-{repeat}', 'r0', 5000 + repeat * 10, LABELS[0])
        summary = batch.summary()
        self.assertEqual((summary['readers'], summary['located'], summary['not_located'], summary['pending']),
                         (9, 3, 6, 0))
        # The per-card audit is untouched: twelve replies and six successes.
        labels = {label: summary['totals'][0]['counts'][label] for label in LABELS}
        self.assertEqual(sum(labels.values()), 12)
        self.assertEqual(labels[LABELS[0]], 6)
        self.assertEqual(summary['first_visits']['items'][0]['readers'], 3)

    def test_first_card_wins_even_when_ties_share_a_second(self):
        batch = self.batch
        batch.card('later', 'quiet', 140, LABELS[1])
        batch.card('earlier', 'quiet', 140, LABELS[0])
        self.assertEqual(batch.first_visits()['located'], 0)
        self.assertEqual(batch.first_visits()['not_located'], 1)

    def test_pending_first_card_keeps_the_batch_waiting(self):
        batch = self.batch
        batch.card('quiet', 'quiet', 100)
        batch.card('found', 'found', 110, LABELS[0])
        with self.assertRaises(ServiceError) as raised:
            batch.submit('waiting', at=100 + research.LATE_WINDOW - 1)
        self.assertEqual(raised.exception.code, 'first_visit_pending')
        with self.assertRaises(ServiceError) as closed:
            batch.submit('closed', at=100 + research.LATE_WINDOW)
        self.assertEqual(closed.exception.code, 'first_visit_missing')

    def test_late_first_visit_delivered_inside_the_window_completes_the_batch(self):
        batch = self.batch
        batch.card('quiet', 'quiet', 100)
        batch.card('found', 'found', 110, LABELS[0])
        batch.call('record-qr-visit', {'receipt': 'quiet', 'event': 'late-quiet', 'at': 101,
                                       'received': 100 + research.LATE_WINDOW - 1, 'label': LABELS[1]})
        self.assertEqual(batch.first_visits(at=100 + research.LATE_WINDOW)['pending'], 0)
        with self.assertRaises(ServiceError) as raised:
            batch.submit('incomplete', at=100 + research.LATE_WINDOW - 10)
        self.assertEqual(raised.exception.code, 'first_visit_pending')


class ResearchCopyTests(unittest.TestCase):
    def setUp(self):
        self.batch = Batch(self)
        self.batch.stage()
        self.batch.nine_readers()

    def test_anonymous_copy_has_only_groups_zones_hours_and_counts(self):
        result = self.batch.submit('research-1')
        copy = result['copy']
        self.assertEqual(set(copy), {'submission', 'groups'})
        for group in copy['groups']:
            self.assertEqual(set(group), {'group', 'zones', 'hours', 'located', 'not_located'})
            self.assertEqual(group['located'] + group['not_located'], research.GROUP_SIZE)
            self.assertTrue(0 < group['located'] < research.GROUP_SIZE)
        for text in json.dumps(copy):
            self.assertNotIn('r0', text)

    def test_every_reader_belongs_to_exactly_one_mixed_group(self):
        result = self.batch.submit('research-1')
        assignments = result['assignments']
        self.assertEqual(sorted(assignments), [f'r{index}' for index in range(9)])
        self.assertEqual(len(result['copy']['groups']), 3)
        for group in result['copy']['groups']:
            self.assertEqual(group['located'] + group['not_located'], 3)

    def test_zone_clarity_is_preferred_without_losing_hours(self):
        result = self.batch.submit('research-1')
        self.assertEqual(result['clarity'], {'zone': 9, 'hour': 0})
        self.assertEqual(sorted(group['zones'] for group in result['copy']['groups']), [['z1'], ['z2'], ['z3']])

    def test_retry_returns_the_same_copy_without_adding_one(self):
        first = self.batch.submit('research-1')
        again = self.batch.submit('research-1')
        self.assertTrue(first['created'])
        self.assertFalse(again['created'])
        self.assertEqual(first['copy'], again['copy'])
        with self.batch.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM research_submission').fetchone()[0], 1)
        with self.assertRaises(ServiceError) as conflict:
            self.batch.submit('research-1', readers=['r0', 'r1', 'r2'])
        self.assertEqual(conflict.exception.code, 'submission_conflict')

    def test_copy_can_be_read_by_submission_identifier(self):
        result = self.batch.submit('research-1')
        stored = self.batch.read_copy('research-1')
        self.assertEqual(stored['copy'], result['copy'])
        self.assertEqual(stored['assignments'], result['assignments'])
        with self.assertRaises(ServiceError) as missing:
            self.batch.read_copy('never-submitted')
        self.assertEqual(missing.exception.code, 'unknown_submission')

    def test_later_copy_keeps_earlier_groups_whole(self):
        first = self.batch.submit('research-1')
        for index in range(3):
            self.batch.card(f'tail-{index}', f't{index}', 7000 + index,
                            LABELS[0] if index == 0 else LABELS[1])
        second = self.batch.submit('research-2', readers=[f'r{index}' for index in range(3)]
                                   + [f't{index}' for index in range(3)])
        for group in first['copy']['groups']:
            members = [reader for reader, number in first['assignments'].items() if number == group['group']]
            if not set(members) <= set(second['assignments']):
                continue
            self.assertEqual(len({second['assignments'][reader] for reader in members}), 1)
        for reader, group in first['assignments'].items():
            if reader in second['assignments']:
                self.assertEqual(second['assignments'][reader], group)

    def test_an_impossible_selection_is_refused(self):
        # Ten readers who all found a seat can never form mixed triples.
        batch = Batch(self)
        batch.stage()
        for index in range(9):
            batch.card(f'ok-{index}', f'ok{index}', 100 + index, LABELS[0])
        with self.assertRaises(ServiceError) as raised:
            batch.submit('all-found')
        self.assertEqual(raised.exception.code, 'unpartitionable_batch')
        self.assertEqual(batch.read_copy_or_none('all-found'), None)


class ConcurrentSubmissionTests(unittest.TestCase):
    def test_two_submissions_share_groups_consistently(self):
        from concurrent.futures import ThreadPoolExecutor
        batch = Batch(self)
        batch.stage()
        batch.nine_readers()
        circles = {'left': [f'r{index}' for index in range(3, 9)],
                   'right': [f'r{index}' for index in range(0, 6)]}
        with ThreadPoolExecutor(2) as pool:
            results = dict(zip(circles, pool.map(lambda name: batch.submit(name, readers=circles[name]),
                                                 circles)))
        left, right = (result['assignments'] for result in results.values())
        for reader in set(left) & set(right):
            self.assertEqual(left[reader], right[reader])
        for result in results.values():
            for group in result['copy']['groups']:
                self.assertTrue(0 < group['located'] < research.GROUP_SIZE)

    def test_parallel_retries_deliver_one_copy(self):
        from concurrent.futures import ThreadPoolExecutor
        batch = Batch(self)
        batch.stage()
        batch.nine_readers()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: batch.submit('same'), range(4)))
        self.assertEqual(sum(result['created'] for result in results), 1)
        self.assertEqual(len({tuple(sorted(result['assignments'].items())) for result in results}), 1)


class RestoreTests(unittest.TestCase):
    def test_copy_survives_restoring_an_older_backup_in_place(self):
        batch = Batch(self)
        batch.stage()
        batch.nine_readers()
        backup = Path(batch.directory.name) / 'older.sqlite3'
        snapshot.create(batch.path, backup)
        delivered = batch.submit('kept')
        batch.path.unlink()
        backup.replace(batch.path)
        restored = batch.start()
        read = restored.dispatch('read-research-copy', {'submission': 'kept'})[0]
        self.assertEqual(read['copy'], delivered['copy'])
        retried = restored.dispatch('submit-research-copy', {'submission': 'kept', 'scope': 's',
                                                             'epoch': 1, 'at': 9000})[0]
        self.assertFalse(retried['created'])
        self.assertEqual(retried['assignments'], delivered['assignments'])
        timeline = restored.dispatch('read-feedback-timeline', {'receipt': 'c0'})[0]
        self.assertEqual(timeline['timeline']['label'], LABELS[0])


class LatencyTests(unittest.TestCase):
    def test_headcount_reads_stay_fast_while_copies_are_submitted(self):
        import statistics
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        batch = Batch(self)
        batch.stage()
        batch.nine_readers()
        readers = [batch.start() for _ in range(4)]

        def query(local):
            start = time.perf_counter()
            local.dispatch('read-first-visits', {'scope': 's', 'epoch': 1, 'at': 9000})
            return time.perf_counter() - start
        for local in readers:
            query(local)
        stop = threading.Event()
        submitted = []

        def submit():
            index = 0
            while not stop.is_set():
                batch.submit(f'sub-{index}', at=9000)
                submitted.append(index)
                index += 1

        worker = threading.Thread(target=submit)
        worker.start()
        try:
            with ThreadPoolExecutor(4) as pool:
                timings = sorted(pool.map(lambda index: query(readers[index % 4]), range(200)))
        finally:
            stop.set()
            worker.join()
        self.assertGreater(len(submitted), 1)
        p95 = timings[int(len(timings) * 0.95) - 1]
        self.assertLess(p95, 0.150, f'p95 {p95 * 1000:.1f}ms, median {statistics.median(timings) * 1000:.1f}ms')


class BackupEntryTests(unittest.TestCase):
    def test_snapshot_command_can_hand_out_a_copy(self):
        batch = Batch(self)
        batch.stage()
        batch.nine_readers()
        delivered = batch.submit('via-backup')
        target = Path(batch.directory.name) / 'backup.sqlite3'
        args = type('Args', (), {'command': 'snapshot', 'db': batch.path, 'target': target,
                                 'research_copy': 'via-backup'})()
        manifest = maintenance.execute(args)
        self.assertTrue(manifest['valid'])
        self.assertEqual(manifest['research_copy']['copy'], delivered['copy'])
        args.research_copy = 'missing'
        args.target = Path(batch.directory.name) / 'second.sqlite3'
        with self.assertRaises(ServiceError) as raised:
            maintenance.execute(args)
        self.assertEqual(raised.exception.code, 'unknown_submission')


def read_copy_or_none(self, submission):
    try:
        return self.read_copy(submission)
    except ServiceError:
        return None


Batch.read_copy_or_none = read_copy_or_none


if __name__ == '__main__':
    unittest.main()
