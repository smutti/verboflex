# Approval commits and pull requests

An optional product workflow saves each approved translation to an existing working
branch in Bitbucket. Saving a draft still only saves it in VerboFlex. Approval
records an immutable snapshot and queues a separate commit. Later drafts or
approvals do not replace earlier queued snapshots.

In **Publish translations**, users see each approval, its queue status and the resulting
commit link. **Create pull request** is a separate, explicit action. It becomes
available after all queued commits finish. An open PR automatically includes later
commits on the same working branch. Merging remains a Bitbucket action.

The publication summary keeps the open PR link, the first blocked change and the
number of pending changes visible on every history page. New approvals join the
open PR once their commits reach Bitbucket. Editing and approving a translation
are separate from merging it. An approval whose mapping or selected catalog value
has become incompatible requires review. The panel identifies the affected change;
a compatible import alone does not invalidate the frozen approval.

When Bitbucket temporarily limits requests, **Publish translations** shows when
VerboFlex will try again. Celery saves that deadline in the database and resumes
the same queue in order, even after a restart. Background checks of older
changes on that branch wait for publication to resume. The first delay is one minute.
Repeated limits double the delay up to fifteen minutes, or longer if Bitbucket
specifies a later time. After a rejected request the worker rechecks permissions
and prepares the change again. If Bitbucket accepted a commit or PR before
limiting verification, the worker checks the existing result by reading it.
Once the changes are saved, the reviewer can choose **Create pull request**.
A confirmed PR request also resumes automatically if Bitbucket pauses it.

## Configuration

Under **Product configuration → Approval branches → Pull request reviewer**, enter
the reviewer’s name and paste the link from their avatar in a Bitbucket pull
request. VerboFlex accepts the Bitbucket profile link containing the account UUID
or the UUID itself. The name appears on the publication confirmation screen.
Choose a person with repository access other than the account opening the PR.
**Save reviewer** applies to all translation sources in the project, including
the reviewed change-set workflow. An administrator can change this setting
independently of the branch configuration.

Existing projects start with the reviewer unset. Editing, approvals and commits
can continue. Opening a new PR requires a reviewer. The worker sends the configured
Bitbucket account when creating a PR and checks the returned assignment. If
Bitbucket opens the PR without that reviewer, add the person in Bitbucket and
check the existing PR again. Updating the project setting leaves open PRs as they are.

In **Product configuration → Approval branches**, an administrator selects a
published translation source, its **Working branch** and its **PR destination**,
then chooses **Enable approval commits**. Branch names are configurable for every
product; no repository name or branch name is built into the workflow. The import
branch is suggested as the PR destination, independently of the working branch.

The same database-only action is available through
`PUT /api/v1/products/{product_id}/branch-workflow`:

```json
{
  "mapping_id": "<active mapping UUID>",
  "work_branch": "feature/verboflex",
  "target_branch": "master"
}
```

Both branches must already exist. The working branch must differ from the PR
destination, but it can also be the import branch. To review translations before
merging them, import from the working branch and select the stable/release branch
as the PR destination. Reimporting matching approved values does not require
reconciliation or mark them as integrated: the **Awaiting target** badge remains
until a background check verifies the values on the PR destination. Coverage and
search exclude imports from repository/branch identities removed from the active
configuration; unchanged identities can retain their last successful baseline.
With a separate code/translation mapping, only the
translation repository is written. The code repository remains an import source.
Each translation source can have its own workflow. With multiple sources, configure
each before approving its changes; **Change sets** lets users select the repository
branch and its history. A repository working branch cannot be shared by two
workflows. Branch configuration with recorded jobs is immutable, preserving the
meaning of retained intents and history. After replacing an import source, an
administrator can re-enable its unused, inactive workflow on the new mapping in
the same product, with the same repository, working branch and PR destination.
The change is audited; workflows with any job or retained file state cannot be
reassigned. Publishing a new configuration revision with the
same repository/import-branch identity retains the existing workflow; newly approved
changes use the newly imported source. A removed source retains read-only history.
Existing change sets must be completed before enabling it. Existing approvals are
not sent retroactively; the workflow starts with the next approval. Products
without this configuration keep the existing reviewed change-set workflow.

## Execution and recovery

Approval and its outbox row commit in one database transaction. Celery dispatches
pending rows every ten seconds and serializes effects per working branch. The
dispatcher considers only the first unfinished job per workflow, so a blocked backlog
does not prevent other products from progressing. Explicit recovery is eligible for
the next dispatch immediately. Each commit includes a stable operation ID and
content manifest. Provider reads and
writes never run inside HTTP handlers. The API enforces current product roles;
workers recheck membership, product configuration, import identity and constraints
before sending. A reviewer can request the PR or retry a blocked operation.

The renderer preserves the original localization structure and accumulates
approved edits against their imported file baseline. For formats other than Qt and
shared MOKO it checks the last verified working-file bytes before appending a commit.
An incompatible change to a managed file or configuration can block an operation
for review; the worker never force-pushes or resets the branch. A successful new
import of the same mapping does not invalidate a queued approval solely because
its execution ID changed. Current permissions, mapping identity and key constraints
remain mandatory, and the approval retains its original immutable source proof.
Unrelated files are not included in the commit.

Qt approvals are compared with the current working branch by message identity,
language and selector. Compatible rebases preserve unrelated entries and source
location changes. Already-present approved text records the observed commit without
an empty commit; a new approved entry is inserted only when its identity is absent.
A conflicting selected text, missing existing entry, ambiguous identity or changed
message structure still blocks publication. Consecutive approvals can replace their
own preceding committed value. Historical edits to other entries are never replayed.
These checks use the immutable branch head and the provider's expected-parent guard,
so concurrent changes cannot be overwritten.

Shared MOKO translation catalogs can contain duplicate keys belonging to other
products. Editing a unique key preserves those unrelated occurrences byte for
byte, including comments, CDATA and whitespace. Selecting a duplicated resource
still fails, even with an exact imported locator. Canonical import rules remain
unchanged. Unsupported source structures are reported as preparation failures:
no commit has been sent, and **Check and retry** can prepare the same approval
again after the problem is resolved.

For shared MOKO catalogs the worker checks each selected value against its
approved import or its last verified edit. It preserves intervening changes to
other keys, comments and formatting. If the approved replacement is already
present with equivalent structure, the worker records the observed revision.
Insertions require a missing entry or a unique, structurally matching existing
entry with the approved value. An ambiguous or conflicting target requires
review. Formats other than Qt and shared MOKO retain the whole-file checks.

After a rebase, a second publication request can refer to the source of an
earlier merged PR. **Check and retry** first looks for the requested PR's own
receipt. If Bitbucket cannot find it, the worker can recognize the earlier
merge after verifying its original marker, repository, branches and source
commit. The working and destination heads must agree, and every intervening
committed approval must be present on the destination. VerboFlex then records
the verified destination and links the existing merged PR. Later approvals
continue through the ordinary serial queue. A missing value or uncertain
provider response leaves the request pending review.

The send intent is persisted before each network mutation. Duplicate deliveries
cannot create another commit. After an uncertain response, **Check and retry**
only reconciles that exact intent; it does not resend an unverified mutation.
An unresolved operation stops later commits and PR creation. The approval snapshot,
commit receipt and content-free audit events remain available for investigation.
Open PR state is refreshed in the background, normally once every 15 minutes.

The strings workspace shows **Pending** for a saved change awaiting approval.
After approval it shows **Approved**, plus **Awaiting <target branch>** when approval
commits are enabled. A commit on the working branch does not clear that indicator.
Celery checks the current approved version against the configured target branch,
normally once every 15 minutes. It compares every selected key, language and selector at
one immutable target commit; missing, ambiguous or different values remain awaiting
integration. This also supports manual merges, squash merges and a target branch
different from the import branch. Checking never creates a commit or a PR.

Once all approved values are verified on the target, the workspace removes the
badges and change highlighting. History and the approved snapshot remain available.
A later edit starts a new pending version; an older approval's check cannot clear
it. Re-importing the matching text does not raise a false reconciliation warning.
A verified removal or reversal on the target restores the awaiting indicator.
Transient provider failures retain the last verified observation and retry on a
later check. Visible first-page results refresh every 30 seconds while awaiting
integration, except while an editor is open; longer result lists update on reload.

When a product has more than one workflow, an explicit PR request must include
`workflow_id` in `POST /products/{product_id}/branch-workflow/pull-request`.
The history endpoint accepts the same query parameter. The API rejects an ambiguous
PR request instead of choosing a destination. Neither configuration, approval nor
background polling opens a PR. The translation detail explains approval commits
and links to their history instead of offering the legacy submission action.

## Qt XML approval output

Qt TS publication writes quotation marks and apostrophes in translation text as
`&quot;` and `&apos;`. The displayed characters remain unchanged; existing entity
text is not escaped twice. Selected quoted CDATA is converted to ordinary escaped
XML text, since entity references inside CDATA would be displayed literally.
Source messages, unrelated translations, attributes, formatting and file layout
are preserved.

Approving a complete Qt message removes its `type="unfinished"` attribute, including
when its approved text already matches the working branch. Plural and length-variant
messages are finished only when all their forms are selected by the approval.
Draft rendering does not mark a message finished, and obsolete/vanished messages
remain protected. The worker accepts this expected status transition on subsequent
approvals and recognizes an already finalized value without creating an empty commit.

These rules apply both to approval-branch commits and approved write-back submissions.
They do not grant publication permission or move repository work out of Celery.

## Verification

`test_branch_workflow.py` covers both imported edits and new translations,
consecutive approvals, concurrent duplicate approvals and deliveries, worker crashes,
commit and PR timeouts, external changes, permission revocation, long paths,
multiple translation sources, equivalent configuration publication and explicit PR
creation. The API tests exercise configuration, product
visibility, publication roles, duplicate requests and the legacy submission boundary.

The built-stack browser test uses only synthetic repositories and the TLS Bitbucket
fixture. It configures branches through the browser and verifies actual worker
dispatch, separate commits on `feature/verboflex`, duplicate approval rejection,
zero PRs until the explicit browser action, then exactly one PR to `master`, and
the interface at 320 pixels and 200% zoom. Other branch names are covered by the
unit and integration tests.

The smoke also imports Kotlin/Java keys with a separate shared MOKO catalog,
approves a unique base-language key twice, and checks two sequential commits,
exact preservation of unrelated duplicate resources and zero PRs. Synthetic
writer tests additionally reject ambiguous targets, stale locators and
unsupported content following a duplicate.
The shared catalog smoke also starts from an existing branch with different
unrelated entries, preserves those differences across approvals, and verifies
that a later unrelated XML edit survives the next approval. An external change to
the selected title blocks publication and leaves the provider commit count unchanged.

```sh
BRANCH_WORKFLOW_SMOKE_ONLY=1 PHASE8_HTTP_SETUP=1 \
  PHASE7_EVIDENCE_DIR=/tmp/verboflex-approval-branches bash tools/phase7_smoke.sh
```

The same scenario also runs at the end of the complete application smoke.

Reapproving text that is already present on the working branch does not create
an empty commit. The worker first verifies the complete rendered files against
the immutable branch head, then records that existing commit and releases the
serial queue. Later drafts remain unpublished. External file changes still block
the operation, and uncertain sends still require read-only reconciliation.

Background PR and target-content observations run no more than once every 15 minutes
per job. A provider rate-limit response delays that observation for one hour,
preserving the last verified result. New approvals and explicit PR requests still
enter the worker queue immediately. This prevents observation traffic from
continually exhausting the shared provider budget needed by imports.

## Approve all new-entry drafts

Reviewers can select **Approve all drafts** beside **New entries** in the strings
workspace. The confirmation shows the server-side project total and counts by
language, including entries beyond the first page. This action covers draft new
keys/translations, not rejected entries or existing-value proposals. Saved texts
and the configured base language are preserved. The maximum is 5,000 drafts.

The preview binds the exact draft versions and current sources. Confirmation
creates a durable operation; Celery performs the same validation as single-entry
approval, rechecks reviewer authority, and atomically approves the selection with
one immutable commit job per mapped source. If any draft changed or fails
validation, all approvals roll back and the interface identifies the problem.
Correct it and confirm a fresh preview to retry. No pull request is opened.
Products without approval branches retain local approvals for the existing
change-set workflow. Delivery failures remain visible in **Approval commits**.

The operation continues after navigating away. Reloading discovers its status
from the server. Duplicate confirmations reuse their operation ID; simultaneous
operations for one product are rejected. A database row lock prevents concurrent
workers from processing the same selection. A worker crash rolls back approvals
and leaves the queued request available to the durable ten-second dispatcher.
HTTP only previews and records requests; repository work stays in Celery.

API: `GET /api/v1/products/{product_id}/authoring/approval-preview` and
`PUT /api/v1/products/{product_id}/authoring/approvals/{request_id}` with
`{ "fingerprint": "<preview fingerprint>" }`. The latter returns 202 with durable
status. Preview and confirmation both require current product review permission.


## Catalog refresh after commits

A verified working-branch commit records a durable catalog-refresh receipt in the
same database transaction. The Celery dispatcher coalesces pending commits for a
workflow into one normal import, after queued branch writes finish. This applies
only when the configured translation import source is already the working branch;
it never changes a source branch or the project's base language. Existing historical
commits are not automatically backfilled when the feature is deployed.

The normal import permission, connection and source-confirmation checks still apply.
A broker failure is retried from the recorded execution without another commit.
A failed import leaves saved entries visible and offers **Update catalog**.
Successful imports consume only additions that exactly match repository values;
unmatched drafts retain their text and normal source-change checks. Source changes
may require reopening and saving those drafts before another approval.

**New entries** identifies the last bulk approval as historical and reports actual
branch delivery and catalog-refresh state. A completed batch is not presented as
new work still queued. **Change sets** reports catalog progress for individual jobs.
Refresh never approves drafts or opens a pull request. The strings workspace refreshes
small visible result sets while approved additions await import, without replacing
an open editor. Saved changes also refresh the current search immediately.

## Bounded background queue

The database outbox remains the durable source of truth. Redis dispatch leases
coalesce repeated messages for the same branch or bulk-approval job while it
waits or runs.
Completion releases only its own lease. A failed send releases the lease; a
crashed producer/worker or lost broker message recovers after the ten-minute
lease expires (extended beyond the configured hard time limit for longer jobs).
Messages expire with their leases, and the dispatcher retries
pending database jobs without losing approvals. Periodic scheduler triggers use
a one-minute lease and expiry, so stale ticks do not replay obsolete sweeps.

New publication jobs and the dispatchers that discover them use priority 0;
history observations and other periodic sweeps use priority 9 on the Redis queue. Worker prefetch is one. Pending publications are
selected before history checks, and a runnable publication pauses history observations across workflows sharing
the provider connection. A permanently blocked predecessor does not freeze
unrelated history checks. Workers recheck this condition before provider I/O. Branch tasks use the configured import task
time limits, bounding an individual stalled provider request sequence.

Workers recheck the 15-minute observation interval under the database row lock,
including messages queued before a previous check finished. An observation that
receives a provider rate limit retains its receipt and pauses sibling background
checks for that workflow for one hour. This cooldown does not prevent publishing
new approvals; publication retains its own persisted provider retry policy.
These checks only update verified target/PR observations and never infer target
integration from a working-branch commit.
