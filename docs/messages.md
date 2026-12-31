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

Alongside visible progress and finals, the viewer labels journaled routes such as
`poem/lead  -> writer  assignment` and `poem/writer  -> lead  reply`. A route
means the harness recorded the handoff. It does not prove the recipient read it.
`--role` matches either end. Use `--handoffs` for just the exchanges or
`--no-handoffs` for the original progress and final records. Filtering precedes
the global `-n` limit.

Teams show dispatches, issued tasks, lead notes to active workers, returns, stops
and review submissions. Only the task inside a matching worker packet is shown.
An unknown packet format gets a placeholder. Desk questions stay private unless
a trusted integration can identify a routed assignment and its matching reply.
Ordinary operator questions, steering, internal instructions and raw traces are
never used as handoff text. The same precautions against terminal controls and
possible credentials apply to all visible text. No filter finds every secret.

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

The terminal renders Markdown headings, inline emphasis and code, hanging
lists, indented and fenced code, and pipe tables with a header separator.
Narrow tables wrap their cells or become labeled records. Long hashes, paths
and code lines wrap without shortening. An unfinished fence ends at the message
boundary. Formatting never carries over to the next speaker.

`--plain` keeps the original line breaks, Markdown and tabs without styles or
wrapping. Body indentation and the blank line below the heading remain. This
is also the default for a pipe or file. Use it to copy a long command.
`--color auto` uses the terminal and `TERM`. `--color never` disables styles.
A nonempty `NO_COLOR` overrides even `--color always`.

Use `--json` for programs. It has the fields of the [record format](#record-format) without the
ID, optional values as null, normalized UTC time with nine fractional digits, the complete text
and a boolean late field. Only routed rows add `sender` (equal to `role`),
`recipient` and `handoff`. JSON is never wrapped or colored.

## Streaming over SSH

From a local terminal, allocate a remote terminal so resizing the window
changes the width for the next entry. Earlier entries stay in scrollback.

```text
ssh -t host 'cluster-arc messages poem --follow -n 20'
```

Without a terminal, request a width and color explicitly.

```text
ssh host 'cluster-arc messages poem --follow -n 20 --width 120 --color always'
```

Automatic sizing leaves one column free for terminal wrapping. `--width`
sets the total column budget, including indentation (minimum 6). An unknown
terminal size or forced color over a pipe defaults to 100 columns. `--plain`
and `--json` ignore the width. Terminal fonts can disagree on some Unicode
character widths.

An authorized job owner can use a separate, compatible reader without
upgrading the job. From a trusted source directory, run
`python3 -EBS -m cluster_arc messages /path/to/job -n 20 -f`. The reader
opens the journal read-only, checks its chain and uses the existing visible
projections. It needs the same event and packet formats. It never loads the
job adapter or takes a driver lock. Leave journal recovery to the owning
runtime. Use the site's authorized viewer for site-specific desk routing.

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
