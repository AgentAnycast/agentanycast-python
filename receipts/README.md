# Keep a submission receipt at an existing A2A service

Use native deduplication first if the service already binds operation IDs to the authenticated subject and exact intent. This optional plugin was exercised with a standard a2a-sdk 1.4.1 client and non-streaming SendMessage. Streaming submissions are unsupported.

Build from the complete Python repository in a disposable environment. The wheel shares source with the SDK. Check new dependencies against the original lock before deployment.

```sh
python -m pip wheel --no-deps ./receipts -w ./dist
python -m pip install ./dist/agentanycast_receipts-0.1.0a1-py3-none-any.whl
python -m pip check
```

Supply your own policy and task store. Derive the subject from authentication. Never trust a subject asserted by the client.

```python
from a2a.plugins import sequential
from a2a.utils.task import apply_history_length
from agentanycast_receipts import A2ASubmissionReceipts, AuthorizedIntent


async def authorize(params, context):
    grant = await policy.require_current_grant(params, context)
    return AuthorizedIntent(
        grant.stable_subject,
        context.tenant,
        grant.capability,
        grant.contract_version,
        grant.effective_constraints,
    )


async def lookup(query, context):
    await policy.require_read(query.id, context)
    task = await store.get(query.id, context)
    return apply_history_length(task, query) if task else None


receipts = A2ASubmissionReceipts(
    private_directory / "receipts.db",
    service_id=stable_service_id,
    authorize=authorize,
    get_task=lookup,
    retry_window_seconds=300,
)
```

Pass `plugins=sequential(receipts)` to DefaultRequestHandlerV2. Keep existing authorization and audit checks on every replay.

## Operating limits

- Connect every write path to one local SQLite database in a private service directory with one stable service ID. Multiple hosts need a consistent service-owned store. Authorize every task read.
- Fit the retry window to execution time, network delay and task retention. Changed input, expiration or withdrawal blocks reuse. A match returns the current readable task. Direct replies cannot be recovered from this mapping. If a crash leaves no mapping, consult the service before attempting more work.
- Schedule `receipts.expire()` and monitor disk growth. Digests of old IDs remain to prevent reuse. External jobs need independent reconciliation because their effects can precede the receipt commit.
- Stop writes and drain before backup. Restore receipts, tasks, artifacts and authorization together with one active writer. Check revocations and newer operations before enabling retries. Never reset a missing database to bypass a rejection.
- To remove, disable retries, reconcile outstanding requests, stop writes and back up. Restore the previous handler with old IDs still blocked, then retire the dedicated environment.
