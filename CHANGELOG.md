# Changelog

## Unreleased

- The indexer keeps only the last `MAX_REORG_DEPTH` block hashes, the deepest a rollback ever
  reads, and deletes older rows after each pass that indexed something. Before this,
  `indexed_blocks` grew with the chain. On an existing database the first such pass deletes the
  backlog in one go.
- Catch-up through log ranges checks that each log's block hash matches the block header it
  is stored with. The two come from separate calls, which after a failover can be answered by
  nodes on different branches; the pass now stops and retries instead of filing events under
  the wrong hash.
- Sign-in deletes expired challenges when a new challenge is made, and expired sessions when a
  new session starts. Challenges are created without authentication, so before this the table
  grew with every request forever.

## 2026-11-09

- Reorg records list the wallets whose events were removed (`wallets_affected`), in
  `/vault/reorgs` and the assistant's reorg tool, so "did that reorg touch my balance?" has an
  answer. Found by asking the assistant exactly that after a real fork on a local chain.
- `make assistant-eval`: checks the assistant's answers with a real model against the live
  indexed data. Opus 5.5 and Sonnet 5.5 both pass 8 of 8.
- Security policy.

## MVP

Staking vault and token, reorg-safe indexer with RPC failover, reconciliation, transaction
queue, Sign-In with Ethereum, metrics and alerts, and the read-only assistant.
