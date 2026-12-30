"""Wait for one detached program and record how it ended. See process.py.

Runs isolated from the package, so it uses only the standard library.
"""
import json
import os
import subprocess
import sys


def save(folder, name, value):
    staged = os.path.join(folder, "." + name)
    with open(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o400), "wb") as out:
        out.write(json.dumps(value, sort_keys=True).encode() + b"\n")
        out.flush()
        os.fsync(out.fileno())
    os.rename(staged, os.path.join(folder, name))
    place = os.open(folder, os.O_DIRECTORY)
    os.fsync(place)
    os.close(place)


def main(folder, lock):
    with open(os.path.join(folder, "process.json"), "rb") as source:
        spec = json.load(source)
    with (open(os.path.join(folder, "input"), "rb") as stdin,
          open(os.path.join(folder, "output"), "ab") as stdout,
          open(os.path.join(folder, "errors"), "ab") as stderr):
        # Saved before the program exists. Without this record it never began.
        save(folder, "begun.json", {"supervisor": os.getpid()})
        try:
            program = subprocess.Popen(spec["argv"], stdin=stdin, stdout=stdout, stderr=stderr,
                                       cwd=spec["cwd"], pass_fds=(lock,), start_new_session=True)
        except OSError as exc:
            # The program never ran. 127 is what a shell reports for this.
            save(folder, "exit.json", {"exit": 127, "error": type(exc).__name__})
            return
        save(folder, "pid.json", {"pid": program.pid})
        code = program.wait()
        os.fsync(stdout.fileno())
    save(folder, "exit.json", {"exit": code})


if __name__ == "__main__":
    os.umask(0o077)
    main(sys.argv[1], int(sys.argv[2]))
