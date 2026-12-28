# Follow a team's visible output

Give each cluster a dedicated local directory of **projected messages**. An
adapter selects the cluster and maps only its visible assistant output. The
reader opens regular, single-link, nonhidden `*.jsonl` files directly under
that directory. It never invokes a worker.

~~~sh
python3 -BS -m cluster_arc_team.messages "$directory"
python3 -BS -m cluster_arc_team.messages "$directory" --last 30 --jsonl
python3 -BS -m cluster_arc_team.messages "$directory" -n 0 -f
~~~

The installed command is `cluster-arc-messages`. The default view includes
all history. The last example follows only additions. Press Ctrl-C to exit.
The client keeps offsets and identities in memory, discovers new files and
checks for appended records about once per second while attached. A new
invocation starts over. No cursor, lock or daemon is left behind.

## Record format

Store one UTF-8 JSON object per line, including a terminating newline.

~~~json
{"id":"a","time":"2024-04-01T10:02:03Z","role":"editor","stream":"worker","turn":2,"phase":"progress","text":"Checking the second section.\nOne reference remains."}
~~~

| Field | Meaning |
| --- | --- |
| id | Stable message identity within a stream and role. Unique across turns and carried forward unchanged across copies. Never printed. |
| time | Zoned ISO 8601 with seconds, optional 1–9 fractional digits and Z or a numeric offset. |
| stream, role | Public display labels starting with a letter, then letters, digits, dots, underscores or hyphens, up to 64 ASCII characters. |
| phase | progress, final or message when the distinction is unavailable. |
| text | One nonempty visible message. Embedded newlines stay within it. |
| segment | Optional display label for the originating run, using the same rules as role. |
| turn, step | Optional positive turn number and nonnegative source step. |

Unknown fields, duplicate keys, unsupported phases and invalid times are
rejected. A final partial line, including a split Unicode character, waits
for its newline. The default line cap is 16 MiB including the newline.
The reader skips oversized lines through the next newline. Coverage counts
go to stderr. A missing input directory makes a history read exit 1.

## Ordering and identity

History merges all sources by timestamp in UTC. Ties use stream, role,
turn and step, then stable input order. Last N applies globally to the
initial snapshot after deduplication. Each following batch is sorted
separately. A late arrival before the last displayed time gets a late flag.
There is no inference of causality or reordering of lines already printed.
A newly discovered file contributes its history too.

Copies with the same identity and content render once. Conflicting records
in one scan are withheld. If a conflict appears after output, the client
warns and does not print a replacement. Equal prose with different identities
stays separate. The reader handles file replacement and observed truncation,
but assumes append-only writers. It cannot guarantee detection of arbitrary
in-place changes or capture files removed between scans.

Human output prefixes every body line. JSON Lines output has the display
fields above, optional values as null, normalized UTC time, and a boolean
late field. Internal identities, file paths and raw rows are omitted.

## Writing an adapter

Use `cluster_arc_team.messages.options(parser)` to add display flags, then
`display(source, args)` with a callable returning a `Snapshot` of `Message`
objects. Keep a `JsonLines` projection per file if appropriate. Its accumulator
receives each complete object via `add(row)` and is recreated when the file
is replaced. Report coverage with fixed diagnostic labels and integer counts.

Bind streams to verified assignments before opening them. Select a single
authoritative output channel. Ignore mirrored events, inputs, private reasoning,
tools and raw terminal output. Never copy arbitrary source fields into labels
or diagnostics. The reader suppresses terminal redraws and common credential
patterns as a precaution. No filter can recognize every secret quoted in
free text. Only use sources and destinations authorized for the visible output.
