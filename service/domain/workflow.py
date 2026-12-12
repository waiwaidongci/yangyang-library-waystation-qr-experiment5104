"""Wire the operator's actions to publication, input, and exposure transactions."""
from . import dispatch, editions, events, live_sources, research, strategy


def configure(db):
    editions.configure(db)
    live_sources.configure(db)
    dispatch.configure(db)
    events.configure(db)
    research.configure(db)


def publish(db, data):
    return editions.move(db, data, dispatch.gate if strategy.SHADOW else None)


def diagnose(db, data):
    args = dispatch.parse(data, strategy)
    active = editions.active(db)
    findings = []
    clear = []
    for key, record in active['entries'].items():
        observed = live_sources.view(db, args['scope'], key, args['at'], active['ttl'])
        causes = strategy.invariant(record, observed, args['input'])
        if causes:
            findings.append({'key': key, 'causes': causes, 'state': observed['state'],
                             'generation': observed['generation'], 'sequence': observed.get('sequence'),
                             'observed_at': observed.get('observed_at')})
        else:
            clear.append(key)
    return {'edition': active['edition'], 'epoch': active['epoch'], 'scope': args['scope'],
            'at': args['at'], 'findings': findings, 'clear': clear,
            'violations': sum(len(row['causes']) for row in findings)}


def source_view(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    at = editions.integer(data['at'], 'at')
    active = editions.active(db)
    return {'epoch': active['epoch'], 'edition': active['edition'], 'scope': scope,
            'sources': {key: live_sources.view(db, scope, key, at, active['ttl']) for key in active['entries']}}


ACTIONS = {
    strategy.ACTIONS['stage']: lambda db, data: editions.stage(db, data, strategy),
    strategy.ACTIONS['publish']: publish,
    strategy.ACTIONS['bind']: live_sources.binding,
    strategy.ACTIONS['observe']: lambda db, data: live_sources.ingest(db, data, strategy),
    strategy.ACTIONS['decide']: lambda db, data: dispatch.run(db, data, strategy),
    strategy.ACTIONS['feedback']: lambda db, data: events.attribute(db, data, strategy),
    'diagnose-current-inputs': diagnose,
    'active-edition': lambda db, data: editions.active(db),
    'edition-history': editions.history,
    'edition-changes': editions.changes,
    'activation-at': editions.by_time,
    'edition-quarantine': editions.quarantine,
    'restore-edition': lambda db, data: editions.move(db, data, restore=True),
    'inspect-source': live_sources.report,
    'inspect-frame': live_sources.frame,
    'source-readiness': lambda db, data: live_sources.readiness(db, data, editions.active(db)),
    'observe-scope': source_view,
    'decision-preview': lambda db, data: strategy.preview(data),
    'read-decision-receipt': dispatch.review,
    'compare-receipt-inputs': dispatch.changes_since_receipt,
    'read-feedback-timeline': events.timeline,
    'read-feedback-summary': lambda db, data: events.summary(db, data, strategy),
    'read-first-visits': lambda db, data: events.first_visit_summary(db, data, strategy),
    'unresolved-feedback': lambda db, data: events.unresolved(db, data, strategy),
    'sample-outcomes': lambda db, data: events.sample(db, data, strategy),
    'submit-research-copy': lambda db, data: research.submit(db, data, strategy),
    'read-research-copy': research.read,
}
if strategy.SHADOW:
    ACTIONS['mirror-search-query'] = lambda db, data: dispatch.mirror(db, data, strategy)

REPLAY_ACTIONS = {strategy.ACTIONS[action] for action in ('stage', 'publish', 'bind', 'observe', 'feedback')}

# Pure reads: they take a WAL snapshot and do not append a mutation audit row.
# The demo's `sample-outcomes` step and the other older read actions keep
# recording audit rows.
READ_ACTIONS = {'read-feedback-summary', 'read-first-visits', 'read-research-copy'}


def build(path):
    """Application wired with this service's actions, retries and pure reads."""
    from ..application import Application
    return Application(path, configure, ACTIONS, REPLAY_ACTIONS, readers=READ_ACTIONS)
