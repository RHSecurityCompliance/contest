import atexit
import re
import subprocess
from pathlib import Path

from conf import partitions
from lib import metadata, results, util, versions, virt

syscalls_groups = [
    ["setxattr", "lsetxattr", "fsetxattr", "removexattr", "lremovexattr", "fremovexattr"],
    ["init_module", "delete_module", "query_module", "finit_module"],
    ["open", "creat", "truncate", "ftruncate", "openat", "open_by_handle_at"],
    ["lchown", "fchown", "chown", "fchownat"],
    ["adjtimex", "settimeofday"],
    ["clock_settime"],
    ["sethostname", "setdomainname"],
]
# fchmodat2 is only available since RHEL 10+ kernels,
# CaC/content rule for renameat2 is only on RHEL 10+
if versions.rhel >= 10:
    syscalls_groups += (
        ["chmod", "fchmod", "fchmodat", "fchmodat2"],
        ["unlink", "unlinkat", "rename", "renameat", "renameat2", "rmdir"],
    )
else:
    syscalls_groups += (
        ["chmod", "fchmod", "fchmodat"],
        ["unlink", "unlinkat", "rename", "renameat", "rmdir"],
    )


def syscalls_pretty_print(syscalls):
    return ",".join(syscalls)


def unselect_all_rules_except_audit(orig_ds, new_ds):
    rule_line = re.compile(r'<[^>]*Rule[^>]*\bid="xccdf_org.ssgproject.content_rule_')
    audit_rules = re.compile(
        r'<.*Rule.*id="xccdf_org.ssgproject.content_rule_audit_rules.*'
        r'(_unsuccessful_file_modification|_dac_modification|'
        r'_file_deletion_events|_kernel_module_loading|'
        r'_networkconfig_modification|_time_adjtimex|'
        r'_time_clock_settime|_time_settimeofday|_time_stime)',
    )

    with open(orig_ds) as orig_ds_f, open(new_ds, "w") as new_ds_f:
        for line in orig_ds_f:
            if rule_line.search(line):
                if audit_rules.search(line):
                    line = line.replace('selected="false"', 'selected="true"')
                else:
                    line = line.replace('selected="true"', 'selected="false"')
            new_ds_f.write(line)


def verify_syscalls_grouped_in_audit_rules(audit_syscalls, audit_rules_lines):
    util.log(f"Searching for audit syscalls group: {syscalls_pretty_print(audit_syscalls)}")
    util.log("Matching audit rules:")
    # create regex patterns for each syscall - match word boundaries to avoid partial matches
    syscall_patterns = [re.compile(fr"\b{syscall}\b") for syscall in audit_syscalls]

    match_found = False
    for line in audit_rules_lines:
        # check if all syscalls from the group are present in the line
        if all(pattern.search(line) for pattern in syscall_patterns):
            match_found = True
            util.log(line.strip())

    if not match_found:
        util.log("No matching audit rules found!")

    return match_found


unselect_all_rules_except_audit(util.get_datastream(), "remediation-ds.xml")

virt.Host.setup()

guest_tag = virt.calculate_guest_tag(metadata.tags())
g = virt.Guest(guest_tag)

if not g.is_installed():
    ks = virt.Kickstart(partitions=partitions.partitions)
    g.install(kickstart=ks)

g.prepare_for_snapshot()
atexit.register(g.cleanup_snapshot)

with g.snapshotted():
    audit_pkgs = ["audit", "audit-rules"] if versions.rhel >= 10 else ["audit"]
    g.ssh("dnf", "-y", "install", *audit_pkgs, check=True)

    g.copy_to("remediation-ds.xml")
    cmd = [
        "oscap", "xccdf", "eval", "--progress", "--remediate", "--report", "report.html",
        "--results-arf", "remediation-arf.xml", "remediation-ds.xml",
    ]
    proc = g.ssh(*cmd)
    if proc.returncode not in [0, 2]:
        raise RuntimeError(f"oscap failed unexpectedly with {proc.returncode}")
    g.copy_from("remediation-arf.xml")
    g.copy_from("report.html")
    results.add_log("remediation-arf.xml", "report.html")

    g.ssh("augenrules", "--load", check=True)

    proc = g.ssh("auditctl", "-l", stdout=subprocess.PIPE, text=True, check=True)
    Path("audit_rules.txt").write_text(proc.stdout)
    results.add_log("audit_rules.txt")
    audit_rules_lines = proc.stdout.splitlines()

for group in syscalls_groups:
    if verify_syscalls_grouped_in_audit_rules(group, audit_rules_lines):
        results.report("pass", syscalls_pretty_print(group))
    else:
        results.report("fail", syscalls_pretty_print(group))

results.report_and_exit()
