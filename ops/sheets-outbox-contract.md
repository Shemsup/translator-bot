# Sheets delivery prototype

This code is used only by synthetic fixtures. The LINE handler and LaunchAgent
do not read or write this outbox. The deployed Apps Script has not been verified
to implement the contract below.

- A text event uses the same HMAC of the channel identity and LINE
  `webhookEventId` every time LINE delivers that event. The dedicated HMAC key
  must stay stable across restarts. Two events with identical text still use
  different keys.
- The local outbox keeps the key, expiry, event timestamp, mode, original text
  and translation. It accepts at most 100 pending rows or 2 MiB of serialized
  pending payload, whichever comes first. It stores no reply tokens, images,
  webhook bodies, or credentials. The directory and database must be private
  to the runtime account. The byte cap applies to pending payload, excluding
  SQLite overhead.
- The sender calls `log_chat_idempotent` with `key` and `entry`. While
  holding one script lock, the receiver looks for the key in the destination
  sheet and writes the key and row together if absent. It flushes the write
  before returning `{key, status: "saved"}`. A matching row already present
  returns `{key, status: "duplicate"}`. A same-key mismatch returns a conflict.
  A timeout after the write is safe to retry against this contract.
- A scheduled fixture tick attempts the same key at most three times, waiting
  one and two seconds between unconfirmed attempts. After three failed
  attempts the row waits another 30 seconds, including across restart,
  so other rows can proceed. A conflict blocks that
  row from further automatic delivery until expiry, allowing later rows to
  proceed. An expired row never starts another attempt, and a late response
  cannot restore a deleted payload.
- Only a matching acknowledgement deletes the local payload. A local receipt
  retains the key until expiry. After expiry the row is ineligible for
  delivery, including after restart. Startup, queue activity and scheduled
  calls to `delivery_tick()` remove expired payload. When the
  Mac is off, removal happens at the next startup. Expired and rejected
  admissions must be counted separately from confirmed writes.
- Crash before the SQLite commit, full capacity, expiry without confirmation,
  and storage loss remain possible. Before deployment, confirm the correct
  Apps Script source and owner, retention/backup policy, any required legacy
  sheet columns, periodic purge and bounded retry scheduling. Test against an
  isolated spreadsheet with synthetic data before enabling real traffic.
