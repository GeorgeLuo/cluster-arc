# Follow what the agents say

```sh
cluster-arc example team > plan.json
echo "Write poem.txt, four lines about the sea." > goal.md
cluster-arc create poem --plan plan.json --goal goal.md --adapter demo
cluster-arc run poem
cluster-arc messages poem -n 5
cluster-arc messages poem --role arbiter --role lead
cluster-arc messages poem --handoffs --role writer
cluster-arc messages poem --json
```

`messages` merges the visible progress and final answers of every role by time. Add
`--follow` to keep reading, also for roles that join later. `-n 0 --follow` shows only what
is new. Press Ctrl-C to leave. The viewer cannot start, steer or slow down anything, so any
number of people can watch.

When one agent hands something to another, the heading shows both, such as
`poem/lead  -> writer  assignment` and `poem/writer  -> lead  reply`. That covers dispatches, tasks,
notes from the lead to a busy worker, reports, stops and results that go to the arbiter. It means
that the journal has the handoff, and not that the other agent has read it. `--handoffs` shows
nothing else. `--no-handoffs` shows every answer as it was written instead. `--role` finds a role at
either end. All filters apply before `-n` counts.

**Your questions, notes and steers are not shown**, and neither are the goal, the instructions, tools
or hidden reasoning. Only a dispatch or approval that you write in the seat of the arbiter is.
`cluster-arc notes JOB` has your notes. A message that contains control characters or something that
looks like a secret is withheld. No filter finds every secret, so an adapter must only pass on what
may be seen.

## Download a conversation

`export` takes one read-only snapshot of a team, desk or flow, running or
finished. With the example above, these commands print it, save a file,
then check that a split download has exactly the same bytes.

```sh
cluster-arc export poem
cluster-arc export poem --output poem.txt
cluster-arc export poem -o poem-parts --part-size 1KiB
cat poem-parts/pt-*.txt | cmp - poem.txt
```

For a remote job, run this on your laptop. Use SSH without a terminal
so the connection preserves the original UTF-8 bytes and line endings.

```text
umask 077
ssh -T host 'cluster-arc export poem' > poem.txt
ssh -T host 'cluster-arc export poem --start 2025-02-01T09:00:00-05:00 --end 2025-02-01T15:00:00Z' > hour.txt
```

Both bounds are optional. Give ISO 8601 times with seconds, up to nine
fractional digits and either `Z` or an explicit `±HH:MM` offset. The first
instant counts and the last one does not. The example covers one hour.
A reversed range is an error. Equal bounds give an empty download.

To retrieve individual parts from one snapshot, choose a new directory
on the host and a fresh local folder.

```text
ssh -T host 'cluster-arc export poem -o poem-parts --part-size 8MiB'
local_dir=$(mktemp -d)
scp -r host:poem-parts "$local_dir/"
cat "$local_dir"/poem-parts/pt-*.txt > "$local_dir/poem.txt"
```

* `--output` (`-o`) creates a private file, or a private directory with
  `--part-size`. Choose a new path outside the job and its work directory.
  Existing destinations are refused. Shell redirection can overwrite an
  existing local file, so choose a new name there too.
* The size is an integer byte limit including headings and newlines.
  `KB`, `MB`, `GB` use powers of 1000 and `KiB`, `MiB`, `GiB` powers of 1024.
  The minimum is four bytes. Even one long message can span files.
  Each part is valid UTF-8. Names start at `pt-01.txt` and widen together
  to keep filename order. An empty result gives zero bytes, or one empty part.
* Only the conversation goes to standard output. It uses the same UTC
  order, ties, routes and visibility rules as `messages`. Headings start in
  column one. Nonempty body lines have four extra spaces, preserving code,
  tabs and blank lines without color or wrapping. Coverage warnings go to
  standard error. A live scan includes complete records as observed in each
  stream. It does not wait for a partial line or the end of the job.
* Export checks the whole journal for withdrawals before filtering by time.
  It omits canceled assignments, cleared instructions and retracted returns.
  A handoff records routing, not confirmed receipt. Keep the download private.
  The reader uses only the job's visible projection and never imports its adapter.

For a single SSH transfer of numbered parts, omit `-o`. Redirect the binary
tar stream to a fresh file. Extract it only after the command succeeds.

```text
umask 077
folder=$(mktemp -d)
ssh -T host 'cluster-arc export poem --part-size 8MiB' > "$folder/download.tar" &&
  tar -xf "$folder/download.tar" -C "$folder" &&
  cat "$folder"/pt-*.txt > "$folder/poem.txt"
```

The archive supports at most 9,999 parts of up to 64 MiB each. Narrow the
range or write parts on the host for larger jobs. Use `--check` without
`-o` to print one JSON summary with the journal sequence, number of messages,
parts, coverage issues and SHA-256 and byte counts for both joined text
and the transfer. This reads the same projection without printing any body.
Each invocation observes the job anew. Compare hashes at a stable boundary.

## Find a job by name

Use a private directory of jobs. `create` and `duplicate` accept `--name`.
Use `register` to name an existing job, including a job created before an
interrupted registration. Confirm the directory before repeating a command.

```text
cluster-arc register jobs/poem Example_1
cluster-arc list jobs
cluster-arc export Example_1 --catalog jobs --check
cluster-arc messages Example_1 --catalog jobs --follow
```

Names are exact, start with an ASCII letter and allow letters, digits,
underscores, dots and hyphens, up to 64 characters. Only direct children with
a matching opening receipt qualify. Copies and case-insensitive collisions
make a selection ambiguous. The same registration is safe to repeat.
Registration does not start a driver or change who can read a job. A name
cannot replace another registration. Without `--catalog`, use paths as before.

## Reading the output

Each entry is a heading, a blank line and an indented message. Another blank
line separates entries. This synthetic example shows a 72-column terminal.

```text
2024-04-01 10:02:03Z  worker/editor  progress  turn 2  step 4

    Checking the second section. The outline promises three examples
    but the draft contains two.
    One reference remains.

2024-04-01 10:02:07.250Z  worker/reviewer  FINAL  segment notes  turn 2

    Approved with two changes:
    - Move the glossary ahead of the index so that readers meet each
      term before they need it.
    - Restore the caption.

2024-04-01 10:01:58Z  archive/librarian  message  LATE

    The source list is ready.
```

The heading gives the full UTC date and time, stream/role, phase, then any
segment, turn and step. Times show 0, 3, 6 or 9 fractional digits, whichever
is the shortest exact form. `FINAL` and `LATE` are capitalized so they stand
out without color. `LATE` marks an arrival older than one already displayed.

Headings start in the first column. Each sender keeps its color for the
session. The palette repeats after four senders. Message bodies stay four
spaces in, even when they contain headings of their own.

A terminal shows Markdown the way it is meant, with headings, emphasis, lists,
code and tables. A table that is too wide becomes a list of its rows. Long
paths and lines of code wrap, and nothing is shortened.

`--plain` prints the original text, with its Markdown and without wrapping. Use
it to copy a long command. A pipe or a file gets the same by default. Color
follows the terminal. `--color never` turns it off, and so does the variable
`NO_COLOR`, even with `--color always`.

Use `--json` for programs. It has the fields of the [record format](#record-format) without the
ID, optional values as null, normalized UTC time with nine fractional digits, the complete text
and a boolean late field. Only routed rows add `sender` (equal to `role`),
`recipient` and `handoff`. JSON is never wrapped or colored.

## Over SSH

Ask for a remote terminal. New entries then fit the window, also after you resize it.

```text
ssh -t host 'cluster-arc messages poem --follow -n 20'
```

Without one, say how wide the output should be and whether you want color. The width includes the
indentation and is 100 if you only ask for color.

```text
ssh host 'cluster-arc messages poem --follow -n 20 --width 120 --color always'
```

The viewer only reads. It needs neither the adapter nor the version that a job is pinned to, as long
as it knows the events. From a checkout, run `python3 -EBS -m cluster_arc messages JOB`. If SQLite
reports that the journal needs recovery, the job owner can run `cluster-arc status JOB` to let
SQLite recover it. For other read-only errors, check the database path and access to the file
and its directory.

## Ordering and repeats

Messages are sorted by time across all roles, and ties by stream, role, turn and step. A
message that arrives after a later one was already shown is marked `LATE`. Nothing that has
been printed is reordered. Copies of the same message are shown once. If two records claim
the same ID with different content, neither is shown, or only the one that was already
printed. Such conflicts are counted on standard error.

An incomplete last line waits for the rest of it. Lines over 16 MiB are skipped and counted.

## Record format

`messages` also reads any directory of `.jsonl` files in this format, one JSON object on
each line. That makes it useful for agents that do not run under the harness.

```json
{"id":"a","time":"2024-04-01T10:02:03Z","role":"editor","stream":"worker","turn":2,"phase":"progress","text":"Checking the second section.\nOne reference remains."}
```

| Field | Meaning |
| --- | --- |
| `id` | Identity of the message within its stream and role. Never printed. |
| `time` | ISO 8601 with seconds, up to nine decimals and a time zone. |
| `stream`, `role` | Labels of up to 64 letters, digits, dots, underscores or hyphens, starting with a letter. |
| `phase` | `progress`, `final`, or `message` if you cannot tell. |
| `text` | One visible message. Line breaks are kept. |
| `segment`, `turn`, `step` | Optional label, positive turn number and step number. |

Rows with unknown or repeated fields are rejected. Only point the viewer at files that hold
nothing but messages you may show.
