# Replication

mcp-memory-bridge can keep read-only followers in sync with a leader by
shipping its hash-chained event log. This page explains how that works, what
it guarantees, and how it would extend to automatic failover with Raft.

## Why the event log is the unit of replication

Every change to the store is already an event in a hash chain: each event
records the hash of its predecessor, and replaying the events from the
baseline rebuilds every fact, embedding, and expiry exactly. That makes the
log a natural replication stream (the same idea as a database's write-ahead
log or Kafka's commit log):

- a follower needs only the events after its own head, so sync is
  incremental;
- the predecessor hash on each event lets the follower reject anything that
  does not continue its chain, so a fork is detected instead of silently
  merged;
- the follower rebuilds its tables by replay and never copies the leader's
  tables, so a corrupted leader table cannot spread to followers unnoticed.

## Protocol

The leader is an HTTP-mode server. Two endpoints sit behind the same bearer
authentication as the MCP endpoint and need a credential with the
`replicate` scope (shared-token servers allow any caller):

| Endpoint | Returns |
|---|---|
| `GET /replication/snapshot` | a verified full backup (ZIP), used once to bootstrap |
| `GET /replication/events?after_id=N&head=H&limit=L` | up to `L` events after `N`, if `H` is the hash of event `N` on the leader's chain |

A follower runs:

```sh
export MCP_REPLICATION_TOKEN=...   # a credential with scopes ["read", "replicate"]
mcp-memory-admin follow http://leader:8000/mcp follower.db
```

1. **Bootstrap.** If `follower.db` does not exist, the follower downloads
   the snapshot and restores it with the normal restore path, which checks
   the archive checksum, the whole chain, and a full replay.
2. **Catch up.** It sends its last event id and hash. The leader answers
   `409` unless that hash is on its own chain, then returns the next batch,
   read in one snapshot transaction.
3. **Apply.** Under `BEGIN IMMEDIATE` the follower checks that its position
   has not moved, then calls `recovery.apply_events`. That is the same code
   incremental restore uses: every event must name its predecessor's hash,
   the chain is re-verified, and the live tables are rebuilt by replay.
4. **Repeat** every `--interval` seconds (`--once` stops at the leader's
   current head).

Serve reads from a follower with `MCP_READ_ONLY=1 mcp-memory-bridge
follower.db`. A replica refuses writes and never logs reads, because any
local event would fork its chain from the leader's.

### Compaction

Compaction is itself an event: a new baseline that records the head it
replaced (`compacted_from`). A follower at exactly that head applies it like
any other event, after checking that its snapshot equals the follower's own
replayed state, and then deletes the replaced events just as the leader did.
A follower that was further behind cannot catch up, because the events it
needs no longer exist; the leader answers `409` and the follower must be
rebuilt from a fresh snapshot.

## Guarantees and limits

- **Single leader, asynchronous.** Writes go only to the leader. A follower
  lags by up to one poll interval plus transfer time, so reads from it are
  eventually consistent, not linearizable.
- **Integrity, not availability.** A follower stops rather than accept a
  diverged log. It does not take over if the leader fails.
- **Durability window.** An event acknowledged by the leader is on no
  follower until the next poll. Losing the leader's disk loses that window.
- **Whole-store streams.** The stream contains every namespace, which is why
  a namespace-bound credential cannot have the `replicate` scope.
- **Cost per batch.** Each applied batch re-verifies the chain and rebuilds
  the live tables by replay. That is simple and safe, but it is linear in
  the store's size; incremental application is a possible optimization.

## Toward Raft: automatic failover

The follower protocol already provides log shipping with a consistency check
on each append. Raft adds what is missing: choosing a leader automatically
and making a write durable on a majority before acknowledging it. A sketch
of how this code base would grow into it:

1. **Terms and election.** Each node stores a `current_term` and
   `voted_for`. A follower that hears nothing from the leader within a
   randomized election timeout becomes a candidate, increments the term,
   and requests votes. A node grants its vote only if the candidate's log
   is at least as up to date as its own (compare the last event's term,
   then its id).
2. **Terms in the log.** Each event gains a `term` field, included in the
   hash. The existing predecessor check (`prev_hash`) plays the role of
   Raft's `prevLogIndex`/`prevLogTerm` consistency check.
3. **AppendEntries instead of polling.** The leader pushes events and
   heartbeats to followers. Unlike today, a follower that finds a conflict
   truncates its uncommitted suffix and accepts the leader's entries,
   because in Raft a committed prefix can never conflict.
4. **Commit index.** The leader applies an event to its live tables, and
   acknowledges the tool call, only after a majority has stored it. The
   tables then hold only committed state, so reads from the leader are
   linearizable when it confirms leadership first (a read index or lease).
5. **Snapshots.** Compaction maps directly onto Raft's InstallSnapshot: the
   compaction baseline is the snapshot, and `compacted_from` is the last
   included index and term.

Election safety and leader completeness depend on details (persisting the
term and vote before replying, randomized timeouts, majority quorums) that
deserve their own design, test harness, and fault-injection tests. That is
why this release ships the verified log-shipping layer rather than a partial
consensus implementation.
