"""A fake `gh` for tests. It answers `gh api` calls from the files of a directory and records every call.

A test creates a FakeGh, adds answers and patches the engine's GH with `command`; the engine then runs this file as
the gh program. A rule matches "<METHOD> <path>", where path is the part after repos/<owner>/<repo>/, with a glob
pattern; the rule added last wins. Each matching call takes the next answer of the rule, and the last one repeats.

An answer is a dict with any of: `json` (printed as JSON), `text` (printed as it is), `stderr`, `code` (exit code)
and `sleep` (seconds to wait first). Like gh 2.102.0, the fake prints nothing for a text with escape sequences
unless the call has --allow-escape-sequences. With `old=True` it does not know that flag: like gh, it names the
flag first and then prints its long usage text.
"""

import fnmatch
import glob
import json
import os
import sys
import time

ESCAPE_FLAG = "--allow-escape-sequences"
USAGE = "\nUsage:  gh api <endpoint> [flags]\n\nFlags:\n" + "  -X, --method string   The HTTP method for the request\n" * 20


def _read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class FakeGh:

    def __init__(self, directory, old=False):
        self.directory = directory
        self.command = [sys.executable, os.path.abspath(__file__), directory]
        _write(os.path.join(directory, "settings.json"), {"old": old})

    def answer(self, pattern, *answers, fail=0):
        """Answer the calls that match `pattern`, after failing the first `fail` of them."""
        number = len(glob.glob(os.path.join(glob.escape(self.directory), "rule-*.json")))
        failures = [{"code": 1, "stderr": "gh: Server Error (HTTP 502)"}] * fail
        _write(os.path.join(self.directory, "rule-%04d.json" % number),
               {"pattern": pattern, "answers": failures + list(answers), "used": 0})

    def calls(self):
        """The arguments of each call, in order."""
        path = os.path.join(self.directory, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f]


def main(directory, args):
    with open(os.path.join(directory, "calls.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")
    old = _read(os.path.join(directory, "settings.json"))["old"]
    if old and ESCAPE_FLAG in args:
        sys.stderr.write("unknown flag: %s\n%s" % (ESCAPE_FLAG, USAGE))
        return 1
    method = args[args.index("-X") + 1] if "-X" in args else "GET"
    path = next((a.split("/", 3)[-1] for a in args if a.startswith("repos/")), "")
    call = "%s %s" % (method, path)
    for name in sorted(glob.glob(os.path.join(glob.escape(directory), "rule-*.json")), reverse=True):
        rule = _read(name)
        if fnmatch.fnmatchcase(call, rule["pattern"]):
            break
    else:
        sys.stderr.write("fake gh: no answer for %s\n" % call)
        return 1
    answer = rule["answers"][min(rule["used"], len(rule["answers"]) - 1)]
    rule["used"] += 1
    _write(name, rule)
    time.sleep(answer.get("sleep", 0))
    text = json.dumps(answer["json"]) if "json" in answer else answer.get("text", "")
    if old or ESCAPE_FLAG in args or "\x1b" not in text:
        sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stderr.write(answer.get("stderr", ""))
    return answer.get("code", 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
