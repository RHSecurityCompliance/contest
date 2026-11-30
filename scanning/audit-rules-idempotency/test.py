import difflib
import os
import re
import shutil
import subprocess
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

from lib import results, util

XCCDF = "{http://checklists.nist.gov/xccdf/1.2}"
RULE_PREFIX = "xccdf_org.ssgproject.content_rule_"
AUDIT_GROUP = "xccdf_org.ssgproject.content_group_auditd_configure_rules"
BASH_FIX = "urn:xccdf:fix:script:sh"
AUDIT_DIR = Path("/etc/audit")

def prepare_datastream(datastream):
    tree = ET.parse(datastream)
    group = tree.find(f".//{XCCDF}Group[@id='{AUDIT_GROUP}']")
    if group is None:
        raise RuntimeError("auditd_configure_rules group not found in datastream")

    rules = {}
    for rule in group.iter(f"{XCCDF}Rule"):
        rule_id = rule.get("id")
        name = rule_id.removeprefix(RULE_PREFIX)
        if not name.startswith("audit_rules_"):
            continue
        if any(fix.get("system") == BASH_FIX for fix in rule.findall(f"{XCCDF}fix")):
            rules[name] = rule
    if not rules:
        raise RuntimeError("No Bash audit-rule remediations found in datastream")

    # Generate from the default selection, not a compliance profile. Enable
    # groups so that an ancestor cannot suppress the one selected rule.
    for group in tree.iter(f"{XCCDF}Group"):
        group.set("selected", "true")
    for rule in tree.iter(f"{XCCDF}Rule"):
        rule.set("selected", "false")
    return tree, rules


def run_command(command, log, **kwargs):
    with open(log, "w") as output:
        proc = util.subprocess_run(
            command, stdout=output, stderr=subprocess.STDOUT, timeout=180, **kwargs,
        )
        output.write(f"\nExit code: {proc.returncode}\n")
    if proc.returncode != 0:
        raise RuntimeError(f"{command[0]} exited with {proc.returncode}; see {log.name}")


def generate_script(tree, rule, workdir):
    datastream = Path("selected-ds.xml")
    rule.set("selected", "true")
    try:
        tree.write(datastream, encoding="utf-8", xml_declaration=True)
    finally:
        rule.set("selected", "false")

    script = workdir / "remediation.sh"
    run_command(
        [
            "oscap", "xccdf", "generate", "fix", "--fix-type", "bash",
            "--output", script, datastream,
        ],
        workdir / "generation.log",
    )
    # Check both presence and isolation: a nonempty script can still contain
    # only a header, or accidentally remediate unrelated rules.
    fixes = re.findall(r"^# BEGIN fix .* for '([^']+)'", script.read_text(), re.MULTILINE)
    if fixes != [rule.get("id")]:
        raise RuntimeError(f"Expected only {rule.get('id')} in generated script, got {fixes}")
    return script


def reset_audit_rules():
    # Only the backed-up copy is changed. Keep auditd.conf and other unrelated
    # configuration, but remove all rules left by the preceding remediation.
    rules_dir = AUDIT_DIR / "rules.d"
    if rules_dir.is_symlink():
        rules_dir.unlink()
    elif rules_dir.exists():
        shutil.rmtree(rules_dir)
    rules_dir.mkdir(mode=0o700)
    (rules_dir / "contest.rules").write_bytes(b"")
    audit_rules = AUDIT_DIR / "audit.rules"
    audit_rules.unlink(missing_ok=True)
    audit_rules.write_bytes(b"")


def snapshot(destination):
    files = {AUDIT_DIR / "audit.rules", *(AUDIT_DIR / "rules.d").glob("*.rules")}
    contents = {}
    destination.mkdir()
    for path in sorted(files):
        if not path.exists():
            continue
        name = path.relative_to(AUDIT_DIR).as_posix()
        contents[name] = path.read_bytes()
        saved = destination / name
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(contents[name])
    return contents


def compare_snapshots(first, current, diff_file):
    changed = sorted(name for name in first.keys() | current.keys()
                     if first.get(name) != current.get(name))
    with open(diff_file, "wb") as output:
        for name in changed:
            if name not in first:
                output.write(f"Added file: {name}\n".encode())
            elif name not in current:
                output.write(f"Removed file: {name}\n".encode())
            else:
                output.write(f"Changed file: {name}\n".encode())
            for line in difflib.diff_bytes(
                difflib.unified_diff,
                first.get(name, b"").splitlines(keepends=True),
                current.get(name, b"").splitlines(keepends=True),
                fromfile=f"run-1/{name}".encode(),
                tofile=f"{diff_file.stem}/{name}".encode(),
            ):
                output.write(line)
                if not line.endswith(b"\n"):
                    output.write(b"\n\\ No newline at end of file\n")
    return changed


def offline_environment(workdir):
    # Newer fixes can also load the rules. Present a disabled audit subsystem
    # to those fixes, without editing the generated Bash. Reject any direct
    # loader invocation rather than risking a kernel lock or a panic policy.
    bindir = (workdir / "bin").resolve()
    bindir.mkdir()
    blocked = (workdir / "load-attempted").resolve()
    stub = """#!/bin/bash
if [ "${0##*/}" = auditctl ] && [ "$#" -eq 1 ] && [ "$1" = -s ]; then
    echo 'enabled 0'
    exit 0
fi
echo "Refusing audit rule loading: $0 $*" >&2
touch "$CONTEST_AUDIT_LOAD_ATTEMPT"
exit 1
"""
    for command in ("auditctl", "augenrules"):
        path = bindir / command
        path.write_text(stub)
        path.chmod(0o700)
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{os.environ['PATH']}"
    env["CONTEST_AUDIT_LOAD_ATTEMPT"] = str(blocked)
    return env, blocked


def test_rule(tree, rule, workdir):
    script = generate_script(tree, rule, workdir)
    env, blocked = offline_environment(workdir)
    reset_audit_rules()
    initial = snapshot(workdir / "initial")
    snapshots = []
    for run in range(1, 4):
        # Reuse the very same generated script, without --remediate scans,
        # errexit (which would change remediation semantics), or rule loading.
        try:
            run_command(["bash", "-x", script], workdir / f"run-{run}.log", env=env)
        finally:
            snapshots.append(snapshot(workdir / f"run-{run}"))
        if blocked.exists():
            raise RuntimeError("Remediation attempted to load audit rules; see execution logs")

    if snapshots[0] == initial and all(current == initial for current in snapshots[1:]):
        name = rule.get("id").removeprefix(RULE_PREFIX)
        return [(
            "skip",
            "coverage",
            "No audit-rule content changed on the first run; check execution logs "
            "for applicability guards or missing prerequisites",
        )]

    outcomes = []
    for run, current in enumerate(snapshots[1:], start=2):
        changed = compare_snapshots(snapshots[0], current, workdir / f"run-{run}.diff")
        outcomes.append((
            "fail" if changed else "pass",
            f"run-{run}",
            f"Files differing from run 1: {', '.join(changed)}" if changed else None,
        ))
    return outcomes


def main():
    tree, rules = prepare_datastream(util.get_datastream())
    names = sorted(rules)
    util.log(f"Testing {len(names)} Bash audit-rule remediations")
    Path("selected-rules.txt").write_text("\n".join(names) + "\n")
    results.add_log("selected-rules.txt")

    exercised = 0
    with util.backed_up(AUDIT_DIR):
        for name in names:
            util.log(f"Testing {name}")
            workdir = Path(name)
            workdir.mkdir()
            try:
                outcomes = test_rule(tree, rules[name], workdir)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                outcomes = [("error", "execution", str(error))]

            if any(status in {"pass", "fail"} for status, _, _ in outcomes):
                exercised += 1
            # Bundle each rule's artifacts to preserve directories and avoid
            # basename collisions in Contest's log uploading interfaces.
            if results.extra_logs_wanted() or any(status != "pass" for status, _, _ in outcomes):
                archive = Path(f"{name}.tar.gz")
                with tarfile.open(archive, "w:gz") as tar:
                    tar.add(workdir, arcname=name)
                results.add_log(archive)
            for status, suffix, note in outcomes:
                results.report(status, f"{name}/{suffix}", note)

    if not exercised:
        results.report("error", "coverage", "No audit-rule remediation was exercised")
    results.report_and_exit()


if __name__ == "__main__":
    main()
