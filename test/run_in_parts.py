"""Runs all tests, one folder at a time in a process of its own, several at once: python test/run_in_parts.py [--at-once 4] [--reports FOLDER]

Many old tests leave something behind (an event loop, a class with changed attributes) that a test of another folder does not
expect, or silently relies on. A process for each folder keeps them apart, and uses all processors.

Meant for the workflow `CI Tests`, which starts it in a container without a network. It ends with 0 only if every process
ended well and ran a test, and if at least MINIMUM tests ran in all: a run that finds no tests must not look like a good one.
It names the files that it leaves out.
"""
import argparse
import collections
import concurrent.futures
import glob
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MINIMUM = 11000
SECONDS_FOR_A_FOLDER = 1500
IGNORED = (
    "test/mock/",
    "test/hummingbot/connector/derivative/dydx_v4_perpetual/",  # its packages are in an environment of their own
)
LIVE = ("_live_api.py", "_smoke.py")  # they need an exchange
WITHOUT_TESTS = ("test/hummingbot/connector/exchange",)  # its only file is an empty one for an editor


def folders():
    """The files by folder, but never deeper than for example test/hummingbot/connector/exchange/nonkyc, and those left out."""
    found, left_out = collections.defaultdict(list), []
    for path in sorted(glob.glob(os.path.join(ROOT, "test", "**", "test_*.py"), recursive=True)):
        name = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if name.startswith(IGNORED) or name.endswith(LIVE):
            left_out.append(name)
        else:
            found["/".join(name.split("/")[:-1][:5])].append(name)
    return found, left_out


def run(folder, files, reports):
    report = os.path.join(reports, folder.replace("/", ".") + ".xml")
    if os.path.exists(report):
        os.remove(report)  # of an earlier run
    command = [sys.executable, "-W", "ignore", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "test.open_event_loop", "-m", "not live_api",
               "--tb=short", "-rfE", "--timeout=120", "-o", "junit_family=xunit1", f"--junitxml={report}", *files]
    environment = {**os.environ, "PYTHONPATH": ROOT, "PYTHONDONTWRITEBYTECODE": "1"}
    begin = time.monotonic()
    try:
        done = subprocess.run(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=SECONDS_FOR_A_FOLDER)
        code, output = done.returncode, done.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as stuck:
        code, output = "too long", (stuck.stdout or b"").decode("utf-8", "replace")
    ran = skipped = 0
    if os.path.isfile(report):
        cases = list(ElementTree.parse(report).getroot().iter("testcase"))
        skipped = sum(case.find("skipped") is not None for case in cases)
        ran = len(cases) - skipped
    is_good = code == 5 if folder in WITHOUT_TESTS else code == 0 and ran > 0  # 5: pytest found no test
    return folder, is_good, code, ran, skipped, time.monotonic() - begin, output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--at-once", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--reports", default=None)
    options = parser.parse_args()
    reports = options.reports or tempfile.mkdtemp(prefix="reports-")
    os.makedirs(reports, exist_ok=True)
    # the folders with the most files first, so that no long one is left alone at the end
    found, left_out = folders()
    jobs = sorted(found.items(), key=lambda job: -len(job[1]))
    print(f"{sum(len(files) for _, files in jobs)} files in {len(jobs)} folders, {options.at_once} at once", flush=True)
    print("Left out:", *left_out, sep="\n    ", flush=True)
    bad, total, not_run = [], 0, 0
    with concurrent.futures.ThreadPoolExecutor(options.at_once) as pool:
        for ended in concurrent.futures.as_completed([pool.submit(run, *job, reports) for job in jobs]):
            folder, is_good, code, ran, skipped, seconds, output = ended.result()
            total += ran
            not_run += skipped
            print(f"{'ok  ' if is_good else 'FAIL'} {ran:5} ran {skipped:4} skipped {seconds:5.0f} s  {folder}", flush=True)
            if not is_good:
                bad.append((folder, code, output))
    for folder, code, output in bad:
        print(f"\n===== {folder}: ended with {code}\n{output[-12000:]}", flush=True)
    print(f"\n{total} tests ran, {not_run} skipped, {len(bad)} of {len(jobs)} folders with a failure", flush=True)
    if total < MINIMUM:
        print(f"Fewer than {MINIMUM} tests ran, so this proves nothing.")
    return 1 if bad or total < MINIMUM else 0


if __name__ == "__main__":
    sys.exit(main())
