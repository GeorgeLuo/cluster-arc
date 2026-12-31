# Watch and control on one screen

```console
$ cluster-arc tui               # all jobs in this directory
$ cluster-arc tui ~/jobs        # all jobs in another one
$ cluster-arc tui release-notes # one job
```

The first screen lists the jobs, says what each of them is doing, and marks those that need you.
Open one to see its roles and everything they say, live, and to do what the job waits for.

```text
 release-notes   team   held   round 1                      1 other needs you   10:02:09Z
 checker turn 1 is held: The program exited 1. Use settle, retry or drop
  everyone                     |  messages   notes   log
  arbiter   idle               | 10:01:12  arbiter -> lead  dispatch  round 0  turn 1
  lead      waits for 2        |   Write the release notes. Check every link.
! checker   turn 1, held       |
* writer    turn 1, 1m04s      | 10:01:58  lead -> writer  assignment  round 1  turn 1
                               |   Write the notes. Keep each item to one line.
                               |
example-builder                | 10:02:03  writer  Two sections are still missing.
turn 1, attempt 1              |
Enter actions   ? help   q back   Up/Down role   Tab messages, notes, log   PgUp/PgDn scroll
```

**Looking changes nothing.** You can open this window, move around in it and leave it without any
effect on a job. It writes nothing there, does not load the adapter, and starts neither a driver nor
an agent. Jobs go on when you leave, and any number of windows can watch the same one.

## Find your way

| Key | What it does |
| --- | --- |
| Up, Down | Choose a job, or a role. The right side then only shows what this role said and was told. |
| Enter | Open the job, or the [menu of actions](#act-on-a-job) for the role. |
| Tab | Change the right side: messages, then your notes and questions, then the log of events. |
| Page Up, Page Down, Home, End | Scroll. At the end it follows what is new. `b`, Space, `k` and `j` work too. |
| `z` | Give the right side the whole window, for example to copy from it. |
| `n` | Go to the next job that needs you. |
| `?` | Show all keys and marks. |
| `q`, Esc | Go back. At the top, `q` leaves. |
| Ctrl-L, Ctrl-Z, Ctrl-C | Draw the window again, suspend it, or leave it. |

`*` marks a role at work, `!` one that needs you, `~` one that waits for a usage limit, and `.` a
turn that has not started. In the list, `!` marks a job that is held, paused or without a driver, or
that waits for your decision. The terminal rings when that happens while you watch, and when a job
has finished its work.

## Act on a job

Choose a role, or `everyone` for the whole job, and press Enter. The menu lists what can be done
now. An action has the name of its command, does the same and follows the same rules.

| Key | Action | When it is there |
| --- | --- | --- |
| `n` | [`note`](teams.md#steer-a-running-team) | The role has an unfinished turn, or can still get one. |
| `t` | [`steer`](teams.md#steer-a-lead-that-waits) | The role is at work, or it is a lead that waits. The steer is for the turn that you see. |
| `a` | [`ask`](members.md) | The role answers questions. Tab picks one of its other profiles. |
| `i`, `f` | `interrupt`, and with `--force` | The role is at work. Force is there after an interrupt. |
| `s`, `r`, `d` | [`settle`, `retry`, `drop`](recovery.md#settle-retry-or-drop) | The turn is held, or nobody drives it. You can also drop a turn that has not started. |
| `c` | `clear` | A note to the role is open. |
| `e` | [`effort`](teams.md#set-a-workers-effort) | A worker is idle. |
| `p` | `pause`, `resume` | The job is not finished. |
| `g` | `start` | There is work, and no driver. |
| `w`, `y` | `dispatch`, `approve` | You hold the arbiter's seat, and it is your turn. |

* **Every action asks first**, for a text or for a yes. Until then, nothing has happened.
* **You decide about what you see.** What you do about a turn or a candidate is only done to the one
  that was on the screen when you opened the menu. If the job has moved on since, nothing is done
  and you are told. Only a note does not mind. It waits for the role.
* `settle` and `retry` first read the evidence, like `--check`, and show you what it allows.
* Enter starts a new line in a text, and Ctrl-D sends it. If you leave a text with Esc, or if it is
  refused before being recorded, it is still there when you choose the same action on the same job.
  A different job in that directory cannot inherit your draft. Leaving the window discards unsent
  text after a warning.
* If the window says **Already recorded**, check the log and notes before doing anything else.
  For example, a note can be in the journal even if writing to a running agent's inbox failed.

What needs a file, or changes who works on what, has no key here. That includes `create`,
`configure`, `swap`, `upgrade`, `duplicate` and the seats of a desk.

## Good to know

* As in [`messages`](messages.md), the text of a question is never shown, and text with control
  characters or a possible secret is withheld. Your notes only appear in the list of notes.
* All times are UTC. A date is added if it is not today.
* Over SSH, ask for a terminal: `ssh -t host 'cluster-arc tui jobs'`. The window needs at least 40
  columns and 10 rows. From 92 columns, the roles stand beside the messages.
* Nothing depends on color. The variable `NO_COLOR` turns it off.
* You can watch jobs that are pinned to other code. An action is refused wherever its command would
  be, for example until you `upgrade` the job.
* If Cluster Arc is updated while a window is open, open it again before you act.
* The open job is read once a second, or less often if its log is very long. A list of more than 20
  jobs takes a little longer to go round.
* Programs should use `jobs`, `status` and `messages --json`. Without a terminal, `tui` refuses.
