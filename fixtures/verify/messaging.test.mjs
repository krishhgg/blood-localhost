import assert from 'node:assert/strict'
import { test } from 'node:test'
import { entriesPushed } from './messaging.mjs'

test('entries put into a list are counted from the lines of MONITOR', () => {
  const count = (command, client = '0 127.0.0.1:51234') => entriesPushed(`1700000000.123456 [${client}] ${command}`, 0, 'run:jobs')
  for (const name of ['LPUSH', 'RPUSH', 'LPUSHX', 'RPUSHX', 'lpush']) assert.equal(count(`"${name}" "run:jobs" "a"`), 1)
  assert.equal(count('"LPUSH" "run:jobs" "a" "b" "c"'), 3)
  // Quotes, brackets and backslashes inside an entry, as Redis prints them.
  assert.equal(count(String.raw`"LPUSH" "run:jobs" "{\"id\":\"1\"} \\" "[0 x] \"LPUSH\" \"run:jobs\""`), 2)
  assert.equal(count('"LPUSH" "run:jobs" "a"', '0 [::1]:51234'), 1)
  assert.equal(count('"LPUSH" "run:jobs" "a"', '0 lua'), 1)
  assert.equal(count('"LPUSH" "run:jobs" "a" "b"', '0 unix:/run/my redis [1]/redis.sock'), 2)
  // Another list, another database, and commands that only name the list.
  assert.equal(count('"LPUSH" "run:jobs:processing" "run:jobs"'), 0)
  assert.equal(count('"LPUSH" "run:jobs" "a"', '1 127.0.0.1:51234'), 0)
  assert.equal(count('"LREM" "run:jobs" "1" "LPUSH"'), 0)
  assert.equal(count('"SET" "LPUSH" "run:jobs"'), 0)
  assert.equal(entriesPushed('OK', 0, 'run:jobs'), 0)
  // Without a database number every line would count as 0, and a check for 0 would always pass.
  for (const none of [NaN, undefined]) assert.throws(() => entriesPushed('OK', none, 'run:jobs'), /not the number of a Redis database/)
})
