"""
Provides utilities for installing, snapshotting and managing Libvirt-based
virtual machines.

Quick Terminology:
 - host: system that runs VMs (a.k.a. hypervisor)
 - guest: the VM itself
 - domain: libvirt's terminology for a VM
 - "host": guest translated to Czech :)

The host-related functionality is mainly installing libvirt + deps.

The guest-related functionality consists of:
  1) Installing guests (virt-install from URL)
  2) Preparing guests for snapshotting (booting up, taking RAM image)
  3) Snapshotting guests (repeatedly restoring, using, throwing away)

There is a Guest() class, which represents a guest with a specific name (used
for its domain name). Aside from doing (1) and (2), an instance of Guest can
be used in two ways, both using a context manager ('g' is an instance):
   - g.snapshotted()
     - Assumes (1) and (2) were done, creates a snapshot and restores the guest
       from its RAM image, waits for ssh.
     - Leaves the guest running on __exit__, the snapshot is discarded by
       the next g.snapshotted() or by g.cleanup_snapshot()
   - g.booted()
     - Assumes (1) was done and just boots and waits for ssh.

Any host yum.repos.d repositories are given to Anaconda via kickstart 'repo'
upon guest installation.

Step (1) can be replaced by importing a pre-existing ImageBuilder image, with
(2) and (3), or Guest() usage, remaining unaffected / compatible.

Step (1) can also be replaced by importing a CentOS Stream 10 cloud image via
g.import_cloud_image(), for helper guests which need a working OS, but not
the one being tested.

Installation customization can be done via g.install() arguments, such as by
instantiating Kickstart() in the test itself, modifying it, and passing the
instance to g.install().

Example using snapshots:

    import atexit
    import subprocess

    from lib import virt

    virt.Host.setup()
    g = virt.Guest('gui')

    # reuse if it already exists from previous tests, reinstall if not
    if not g.is_installed():
        g.install()

    g.prepare_for_snapshot()
    atexit.register(g.cleanup_snapshot)

    with g.snapshotted():
        state = g.ssh('ls', '/root', stdout=subprocess.PIPE)
        print(state.stdout)
        if state.returncode != 0:
            report_failure()

    with g.snapshotted():
        out = g.ssh(...)

Example using plain one-time-use guest:

    from lib import virt

    virt.Host.setup()
    g = virt.Guest()

    ks = virt.Kickstart()
    ks.add_post('some test-specific stuff')
    g.install(kickstart=ks)

    with g.booted():
        g.ssh( ... )
        g.ssh( ... )

Example using a temporary worker guest:

    import atexit
    from lib import virt

    virt.Host.setup()
    worker = virt.Guest(name="contest-worker")
    atexit.register(worker.wipe)
    worker.import_cloud_image()

    with worker.booted():
        worker.wait_for_cloud_init()
        worker.ssh("dnf", "-y", "install", "podman", check=True)
        worker.ssh("podman", "run", "--privileged", ... )

    # free up disk space before using other guests
    worker.wipe()
    atexit.unregister(worker.wipe)
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import requests
import yaml

from lib import dnf, results, util, versions

GUEST_NAME = "contest"
GUEST_LOGIN_PASS = "contest"
GUEST_SSH_USER = "root"

GUEST_IMG_DIR = "/var/lib/libvirt/images"

# CentOS Stream 10 cloud image used by Guest.import_cloud_image(); if 'latest'
# breaks, pin a known-good dated image from the same directory
CLOUD_IMAGE_URL = (
    "https://cloud.centos.org/centos/10-stream/x86_64/images/"
    "CentOS-Stream-GenericCloud-10-latest.x86_64.qcow2"
)

# Address on which services are bound in the test runner's network namespace.
NETWORK_HOST = "127.0.0.1"
# Address of the test runner as seen from QEMU user networking (SLIRP).
NETWORK_GUEST = "10.0.2.2"

# installing from HTTP URL leads to Anaconda downloading stage2
# to RAM, leading to notably higher memory requirements during
# installation
INSTALL_TIME_RAM = 4096  # in MBs

# as byte-strings
INSTALL_FAILURES = [
    br"org\.fedoraproject\.Anaconda\.Addons\.OSCAP\.*: The installation should be aborted",
    br"The installation should be aborted.",
    br"\.common\.OSCAPaddonError:",
    br"The installation was stopped due to an error",
    br"There was an error running the kickstart script",
    br"Aborting the installation",
    br"Something went wrong during the final hardening",
    br"Non interactive installation failed",
    # Anaconda died due to oscap crashing (or other reasons)
    br"Kernel panic - not syncing",
    br"The installer will now terminate",
    br"Failed to start .*the anaconda installation program",
    br"Press any key to enter the Boot Manager Menu.",
    br"failed to fetch stage2 from ",
    br"Could not boot.",
    br"error: Disconnected from qemu:///system due to end of file",
]

PIPE = subprocess.PIPE
DEVNULL = subprocess.DEVNULL


class Host:
    """
    Utilities for host system preparation.
    """
    @staticmethod
    def check_virt_capability():
        """
        Return True if the host has HW-accelerated virtualization support (HVM).
        Else return False.
        """
        with open("/proc/cpuinfo") as f:
            cpuinfo = f.read()
        for virt_type in ["vmx", "svm"]:
            if re.search(fr"\nflags\t+:.* {virt_type}( |$)", cpuinfo):
                return True
        return False

    @staticmethod
    def create_sshvm(dest):
        dest = Path(dest)
        script = util.dedent(r"""
            #!/bin/bash
            function list { virsh -q list "$@" | sed -rn 's/^ *[-0-9]+ +([^ ]+).*/\1/p'; }
            function get_sshkey { f="%SSHKEY_DIR%/$1.sshkey"; [[ -f $f ]] && echo "$f"; }
            function get_port {
                # TCP[HOST_FORWARD]  12  127.0.0.1  54321  *  22  0  0
                virsh -q qemu-monitor-command "$1" --hmp 'info usernet' | awk \
                    '$1 == "TCP[HOST_FORWARD]" && $3 == "127.0.0.1" && $6 == "22" { print $4 }'
            }
            if [[ $1 ]]; then
                vm=$1 sshkey=$(get_sshkey "$vm")
                [[ $(virsh -q domstate "$vm") != running ]] && virsh start "$vm"
            else
                # try running VMs first, fall back to shut off ones
                for vm in $(list); do sshkey=$(get_sshkey "$vm") && break; done
                [[ -z $sshkey ]] && for vm in $(list --inactive); do
                    sshkey=$(get_sshkey "$vm") && virsh start "$vm" && break
                done
            fi
            [[ -z $sshkey ]] && { echo "no valid VM found" >&2; exit 1; }
            # The forward may already exist if the VM was running.
            ipaddr=127.0.0.1
            port=$(get_port "$vm")
            if [[ -z $port ]]; then
                virsh -q qemu-monitor-command "$vm" --hmp \
                    'hostfwd_add tcp:127.0.0.1:0-:22' >/dev/null || {
                    echo "could not add QEMU SSH port mapping for $vm" >&2
                    exit 1
                }
                port=$(get_port "$vm")
            fi
            if [[ ! $port =~ ^[0-9]+$ ]]; then
                echo "could not get the active QEMU user-mode networking port for $vm" >&2
                exit 1
            fi
            echo "waiting for ssh on $vm: root@$ipaddr:$port"
            # -w only limits connecting. The SSH endpoint keeps an accepted
            # connection open while waiting for a client banner, so bound each
            # receive attempt with ncat's idle I/O timeout instead.
            while ! ncat --recv-only --idle-timeout 1 "$ipaddr" "$port" 2>/dev/null \
                | grep -q '^SSH-'; do
                sleep 0.1
            done
            ssh -q -p "$port" -i "$sshkey" -o StrictHostKeyChecking=no \
                -o UserKnownHostsFile=/dev/null -o ServerAliveInterval=1 \
                "root@$ipaddr"
        """)
        script = script.replace("%SSHKEY_DIR%", GUEST_IMG_DIR)  # f-strings cannot have \
        dest.write_text(script)
        dest.chmod(0o755)

    @staticmethod
    def _set_libvirt_options(conf, settings):
        """
        Append missing key=value pairs to a libvirt config file.
        """
        def _key_exists(f, key):
            f.seek(0)
            return any(line.lstrip().startswith((f"{key} ", f"{key}=")) for line in f)

        changed = False
        with open(conf, "a+") as f:
            for key, value in settings.items():
                if not _key_exists(f, key):
                    changed = True
                    util.log(f"setting {key} = {value} in {conf}")
                    f.write(f"\n{key} = {value}\n")
        return changed

    @classmethod
    def setup_qemu_conf(cls):
        return cls._set_libvirt_options("/etc/libvirt/qemu.conf", {
            # disable core dumps - raising RLIMIT_CORE back to unlimited
            # requires CAP_SYS_RESOURCE in the init user namespace
            "max_core": 0,
            # don't use xattrs to remember original disk image owner
            "remember_owner": 0,
            # don't create a private mount namespace for qemu,
            # avoids "/dev/urandom File exists" on RHEL-8
            "namespaces": "[]",
            # don't impose cgroup resource limits on qemu
            "cgroup_controllers": "[]",
        })

    @classmethod
    def setup_libvirtd_conf(cls):
        opts = {
            # disable keepalive timeouts that may fire on a busy host
            "keepalive_interval": -1,
        }
        if versions.rhel == 8:
            return cls._set_libvirt_options("/etc/libvirt/libvirtd.conf", opts)
        else:
            return cls._set_libvirt_options("/etc/libvirt/virtqemud.conf", opts)

    @classmethod
    def setup(cls):
        if not cls.check_virt_capability():
            raise RuntimeError("host has no HVM virtualization support")

        conf_changed = False
        conf_changed = cls.setup_qemu_conf() or conf_changed
        conf_changed = cls.setup_libvirtd_conf() or conf_changed

        if versions.rhel == 8:
            # monolothic daemon, always restart it if config changed,
            # or start if it wasn't running (no-op if it was already)
            action = "restart" if conf_changed else "start"
            util.subprocess_run(["systemctl", action, "--quiet", "libvirtd"], check=True)

        else:
            # modular libvirtd daemons - always start sockets, restart service
            # if already running (config applies next time it's socket-started)
            for daemon in ["virtqemud", "virtstoraged", "virtlogd"]:
                util.subprocess_run(
                    ["systemctl", "start", "--quiet", f"{daemon}.socket"],
                    check=True,
                )
            if conf_changed:
                util.subprocess_run(
                    ["systemctl", "try-restart", "--quiet", "virtqemud.service"],
                    check=True,
                )

        cls.create_sshvm("/root/contest-sshvm")


#
# Anaconda Kickstart related customizations
#

class Kickstart:
    TEMPLATE = util.dedent(fr"""
        rootpw {GUEST_LOGIN_PASS}
        timezone --utc Europe/Prague
        bootloader --append="console=ttyS0,115200 mitigations=off"
        reboot
        zerombr
        clearpart --all --initlabel
        reqpart
    """)

    def __init__(self, template=TEMPLATE, packages=None, partitions=None):
        """
        You can override 'template' with your own copy of self.TEMPLATE.

        Partitions should be specified as a list of (mntpoint,size) tuples,
        where None (default) uses one partition for the entire OS and an empty
        list doesn't add any partitions.
        """
        self.ks = template
        self.appends = []
        self.packages = packages or []
        self.partitions = partitions

    def assemble(self):
        output = self.ks
        # partitions
        if self.partitions is not None:
            entries = [f"part {mntpoint} --size={size}" for mntpoint, size in self.partitions]
            if entries:
                output += "\n\n" + "\n".join(entries)
        else:
            output += "\n\npart / --size=1 --grow"
        # packages
        if self.packages:
            output += "\n\n%packages\n" + "\n".join(self.packages) + "\n%end"
        # appends
        if self.appends:
            output += "\n\n" + "\n".join(self.appends)
        return output

    @contextlib.contextmanager
    def to_tmpfile(self):
        final_ks = self.assemble()
        util.log(f"writing:\n{textwrap.indent(final_ks, '    ')}")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".ks.cfg") as f:
            f.write(final_ks)
            f.flush()
            yield Path(f.name)
            # backing file of f is deleted when we exit this scope

    def append(self, content):
        """Append arbitrary string content to the kickstart template."""
        self.appends.append(content)

    def add_pre(self, content):
        new = ("%pre --interpreter=/bin/bash --erroronfail\n"
               "set -xe; exec >/dev/tty 2>&1\n" + content + "\n%end")
        self.append(new)

    def add_post(self, content):
        new = ("%post --interpreter=/bin/bash --erroronfail\n"
               "set -xe; exec >/dev/tty 2>&1\n" + content + "\n%end")
        self.append(new)

    def add_install_only_repo(self, name, baseurl):
        self.appends.append(f"repo --name={name} --baseurl={baseurl}")

    def add_host_repos(self):
        for reponame, config in dnf.repo_configs():
            if "metalink" in config:
                metalink = config["metalink"]
                self.appends.append(f"repo --name={reponame} --metalink={metalink}")
            elif "mirrorlist" in config:
                mirrorlist = config["mirrorlist"]
                self.appends.append(f"repo --name={reponame} --mirrorlist={mirrorlist}")
            else:
                baseurl = config["baseurl"]
                self.appends.append(f"repo --name={reponame} --baseurl={baseurl}")

    def add_oscap_addon(self, keyvals):
        """Append an OSCAP addon section, with key=value pairs from 'keyvals'."""
        lines = "\n".join(f"  {k} = {v}" for k, v in keyvals.items())
        section = "org_fedora_oscap" if versions.rhel < 9 else "com_redhat_oscap"
        self.append(f"%addon {section}\n{lines}\n%end")

    def add_authorized_key(self, pubkey, homedir="/root", owner="root"):
        script = util.dedent(fr"""
            mkdir -m 0700 -p {homedir}/.ssh
            cat >> {homedir}/.ssh/authorized_keys <<EOF
            {pubkey}
            EOF
            chmod 0600 {homedir}/.ssh/authorized_keys
            chown {owner} -R {homedir}/.ssh
        """)
        self.add_post(script)


#
# all user-visible guest operations, from installation to ssh
#

class Guest:
    """
    When instantiated, represents a guest (VM).

    Set a 'tag' (string) to a unique name you would like to share across tests
    that use snapshots - the .is_installed() function will return True
    when it finds an already installed guest using the same tag.
    Tag-less guests can be used only for snapshotting within the same test
    and should not be shared across tests.
    """

    GUEST_REQUIRES = [
        "qemu-guest-agent",
    ]

    def __init__(self, tag=None, *, name=GUEST_NAME):
        self.tag = tag or str(uuid.uuid4())
        self.name = name
        self.ipaddr = NETWORK_HOST
        self.port = None
        self.ssh_keyfile_path = Path(f"{GUEST_IMG_DIR}/{name}.sshkey")
        self.ssh_pubkey = None
        self.disk_path = None
        self.disk_format = None
        self.state_file_path = Path(f"{GUEST_IMG_DIR}/{name}.state")
        self.snapshot_path = Path(f"{GUEST_IMG_DIR}/{name}-snap.qcow2")
        # if it exists, guest was successfully installed
        self.install_ready_path = Path(f"{GUEST_IMG_DIR}/{name}.install_ready")
        # if True, all snapshot preparation processes were successful
        self.snapshot_ready = False

    def install_basic(
        self, location=None, kickstart=None, secure_boot=False, virt_install_args=None,
        kernel_args=None, final_mem=None, disk_format="qcow2",
    ):
        """
        Install a new guest, to a shut down state.

        If 'location' is given, it is passed to virt-install, otherwise a first
        host repo with an Anaconda stage2 image is used.

        If custom 'kickstart' is used, it is passed to virt-install. It should be
        a Kickstart class instance.
        To customize the instance (ie. add code before/after code added by
        member functions), subclass Kickstart and set __init__() or assemble().

        'virt_install_args' are an optional list of extra 'virt-install' arguments
        and 'kernel_args' an optional list to be passed to kernel during installation.

        Specify 'final_mem' in MBs to shrink the guest RAM after installation,
        useful for small snapshots if you don't need too much memory.

        'disk_format' specifies the VM disk image format (default: 'qcow2').
        Use 'raw' for pre-allocated disks or 'qcow2' for thin-provisioned disks.
        """
        util.log(f"installing guest {self.name}")

        # location (install URL) not given, try using first one found amongst host
        # repository URLs that has Anaconda stage2 image
        if not location:
            location = dnf.installable_url()

        if not kickstart:
            kickstart = Kickstart()

        disk_extension = "qcow2" if disk_format == "qcow2" else "img"
        disk_path = Path(f"{GUEST_IMG_DIR}/{self.name}.{disk_extension}")

        # pre-create disk image with qemu-img to allow for preallocation=metadata
        # which provides better performance for qcow2 images
        util.log(f"pre-creating disk image {disk_path}")
        qemu_img_cmd = ["qemu-img", "create", "-f", disk_format]
        if disk_format == "qcow2":
            qemu_img_cmd += ["-o", "preallocation=metadata"]
        # 100 GB gives kickstarts plenty of space for partitions
        qemu_img_cmd += [disk_path, "100G"]
        util.subprocess_run(qemu_img_cmd, check=True, stderr=subprocess.PIPE)

        with kickstart.to_tmpfile() as ksfile:
            virt_install = [
                "pseudotty", "virt-install",
                # installing from HTTP URL leads to Anaconda downloading stage2
                # to RAM, leading to notably higher memory requirements during
                # installation
                "--name", self.name, "--vcpus", "1", "--memory", str(INSTALL_TIME_RAM),
                # Use pre-created disk
                "--disk", f"path={disk_path},format={disk_format},io=threads,cache=none",
                "--network", "user",
                "--location", location,
                "--graphics", "none", "--console", "pty", "--rng", "/dev/urandom",
                # this has nothing to do with rhel8, it just tells v-i to use virtio
                "--initrd-inject", ksfile, "--os-variant", "rhel8-unknown",
                "--extra-args", (
                    f"console=ttyS0 inst.ks=file:/{ksfile.name} "
                    # explicitly add inst.repo= because the automatic addition
                    # is based on random OS name strings, and is unreliable
                    f"inst.repo={location} "
                    "inst.notmux inst.noninteractive inst.noverifyssl inst.sshd "
                    "inst.loglevel=debug systemd.journald.forward_to_console=1"
                    + (" "+" ".join(kernel_args) if kernel_args else "")
                ),
                "--noreboot",
                *(virt_install_args or []),
            ]
            if secure_boot:
                virt_install += ["--boot", "firmware=efi,loader_secure=no"]

            executable = util.libdir / "pseudotty"
            proc = util.subprocess_Popen(virt_install, stdout=PIPE, executable=executable)
            fail_exprs = [re.compile(x) for x in INSTALL_FAILURES]

            log_path = results.register_log("virt-install.log")
            try:
                with open(log_path, "wb") as virt_log:
                    for line in proc.stdout:
                        results.atex_upload_log_data("virt-install.log", line)
                        virt_log.write(line)
                        virt_log.flush()
                        if any(x.search(line) for x in fail_exprs):
                            proc.terminate()
                            proc.wait()
                            raise RuntimeError(
                                f"installation failed: {util.make_printable(line)}",
                            )
                    if proc.wait() > 0:
                        raise RuntimeError("virt-install failed")
            except Exception as e:
                self.destroy()
                self.undefine(incl_storage=True)
                disk_path.unlink(missing_ok=True)
                raise e from None

        # installed system doesn't need as much RAM, alleviate swap pressure
        if final_mem:
            set_domain_memory(self.name, final_mem)

        self.install_ready_path.write_text(self.tag)

        self.disk_path = disk_path
        self.disk_format = disk_format

    def install(self, *, kickstart=None, rpmpack=None, **kwargs):
        """
        Install a new guest, to a shut down state.

        This is a more user-friendly wrapper for install_basic(),
        providing extra herbs and spices useful for a default typical
        Anaconda based installation.

        If custom 'rpmpack' is specified (RpmPack instance), it is used instead
        of a self-made instance.
        """
        # remove any previously installed guest
        self.wipe()

        if not kickstart:
            kickstart = Kickstart()

        kickstart.packages.append("openscap-scanner")
        kickstart.add_host_repos()
        self.generate_ssh_keypair()
        kickstart.add_authorized_key(self.ssh_pubkey)

        # create a custom RPM to run guest setup scripts via RPM scriptlets
        # and install it during Anaconda installation
        pack = rpmpack or util.RpmPack()
        pack.add_host_repos()
        pack.requires += self.GUEST_REQUIRES
        pack.add_sshd_late_start()
        with pack.build_as_repo() as repo:
            # host the custom RPM on a HTTP server, as Anaconda needs a YUM repo
            # to pull packages from
            with util.BackgroundHTTPServer(NETWORK_HOST, 0) as srv:
                srv.add_dir(repo, "repo")
                _, http_port = srv.start()
                # now that we know the address/port of the HTTP server, add it to
                # the kickstart as well
                kickstart.add_install_only_repo(
                    "contest-rpmpack",
                    f"http://{NETWORK_GUEST}:{http_port}/repo",
                )
                kickstart.packages.append(util.RpmPack.NAME)
                # install the OS using our kickstart
                self.install_basic(kickstart=kickstart, **kwargs)

    def import_image(
        self, disk_path, disk_format="qcow2", *, secure_boot=False, virt_install_args=None,
        final_mem=None, vcpus=1,
    ):
        """
        Import an existing disk image, creating a new guest domain from it.

        The image is used as-is, in place. No copy or move is performed.
        Ideally, the image should be located in GUEST_IMG_DIR and named
        after the '.name' attribute of the guest instance.

        'vcpus' specifies the number of virtual CPUs of the guest.
        """
        disk_path = Path(disk_path)
        if not disk_path.exists():
            raise RuntimeError(f"{disk_path} doesn't exist")

        util.log(f"importing {disk_path} as {disk_format}")

        virt_install = [
            "pseudotty", "virt-install",
            "--name", self.name, "--vcpus", str(vcpus), "--memory", str(INSTALL_TIME_RAM),
            "--disk", f"path={disk_path},format={disk_format},io=native,cache=none",
            "--network", "user",
            "--graphics", "none", "--console", "pty", "--rng", "/dev/urandom",
            "--noreboot", "--import",
            # this has nothing to do with rhel8, it just tells v-i to use virtio
            "--os-variant", "rhel8-unknown",
            # don't try to start the imported VM; there are some race conditions
            # inside virt-install when attaching a console of an imported guest
            "--autoconsole", "none",
            *(virt_install_args or []),
        ]
        if secure_boot:
            virt_install += ["--boot", "firmware=efi,loader_secure=yes"]

        executable = util.libdir / "pseudotty"
        util.subprocess_run(
            virt_install, executable=executable, check=True, stderr=subprocess.PIPE,
        )

        # installed system doesn't need as much RAM, alleviate swap pressure
        if final_mem:
            set_domain_memory(self.name, final_mem)

        self.disk_path = disk_path
        self.disk_format = disk_format
        self.install_ready_path.write_text(self.tag)

    def import_cloud_image(self, *, disk_size="100G", **kwargs):
        """
        Create a new guest from a (cached) copy of the CentOS Stream 10 cloud
        image (CLOUD_IMAGE_URL), with root ssh access and the additional CA
        certificates trusted by the host set up by cloud-init on its first
        boot, to a shut down state. This needs internet access to download
        the image.

        The disk image is grown to 'disk_size' (sparse), and cloud-init grows
        the root filesystem on first boot (call wait_for_cloud_init() after
        booting). Any other arguments are passed to import_image().
        """
        util.log(f"creating guest {self.name} from {CLOUD_IMAGE_URL}")
        self.wipe()
        self.generate_ssh_keypair()

        disk_path = Path(f"{GUEST_IMG_DIR}/{self.name}.qcow2")
        try:
            shutil.copyfile(_cached_cloud_image(), disk_path)
            util.subprocess_run(
                ["qemu-img", "resize", "-q", disk_path, disk_size],
                check=True, stderr=subprocess.PIPE,
            )

            # set up root ssh access via a custom user-data file, as virt-install
            # on RHEL-8 doesn't support --cloud-init root-ssh-key=
            user_data = {
                "users": [
                    "default",
                    {"name": "root", "ssh_authorized_keys": [self.ssh_pubkey]},
                ],
            }
            # trust the same additional CA certificates as the host, so that
            # the guest can access the same internal services (ie. repositories
            # redirecting to HTTPS servers with company-internal certificates)
            if ca_certs := list(_host_ca_anchors()):
                user_data["ca_certs"] = {"trusted": ca_certs}

            with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as f:
                f.write("#cloud-config\n" + yaml.safe_dump(user_data, sort_keys=False))
                f.flush()
                self.import_image(
                    disk_path, "qcow2",
                    virt_install_args=["--cloud-init", f"user-data={f.name}"],
                    **kwargs,
                )
        except Exception:
            disk_path.unlink(missing_ok=True)
            raise

    def wait_for_cloud_init(self):
        """
        Wait for cloud-init to finish first-boot setup (ie. growing the root
        filesystem and installing additional CA certificates) inside a booted
        cloud-image guest.
        """
        # 2 means cloud-init finished with recoverable errors
        proc = self.ssh("cloud-init", "status", "--wait", "--long")
        if proc.returncode == 2:
            util.log("cloud-init finished with recoverable errors (see status above)")
        elif proc.returncode != 0:
            raise RuntimeError(f"cloud-init failed with {proc.returncode}")

    def start(self):
        if guest_domstate(self.name) == "shut off":
            virsh("start", self.name, check=True)
        self.port = ensure_domain_port(self.name)

    def destroy(self):
        state = guest_domstate(self.name)
        if state and state != "shut off":
            virsh("destroy", self.name, check=True)
        self.port = None

    def shutdown(self):
        if guest_domstate(self.name) == "running":
            virsh("shutdown", self.name, check=True)
        wait_for_domstate(self.name, "shut off")
        self.port = None

    # we cannot shutdown/start a snapshotted guest as that would start it from
    # the persistent non-snapshotted disk - we must somehow reboot the guest OS
    # without exiting the QEMU process - hard 'reset' or ssh/qemu-ga reboot
    def soft_reboot(self):
        """Reboot by issuing 'reboot' via ssh."""
        util.log("rebooting using qemu-guest-agent")
        self.guest_agent_cmd("guest-shutdown", {"mode": "reboot"}, blind=True)
        wait_for_ssh(self.ipaddr, self.port, to_shutdown=True)
        wait_for_ssh(self.ipaddr, self.port)

    def reset(self):
        util.log("rebooting using 'virsh reset'")
        virsh("reset", self.name, check=True)

    def undefine(self, incl_storage=False):
        if guest_domstate(self.name):
            storage = ["--remove-all-storage"] if incl_storage else []
            virsh(
                "undefine", self.name, "--nvram", "--snapshots-metadata",
                "--checkpoints-metadata", *storage, check=True,
            )

    def is_installed(self):
        if not self.install_ready_path.exists():
            return False
        tag = self.install_ready_path.read_text()
        return tag == self.tag

    def _destroy_snapshotted(self):
        self.destroy()
        self.snapshot_path.unlink(missing_ok=True)

    def _restore_original_disk(self):
        self._destroy_snapshotted()
        self.disk_path, self.disk_format = get_domain_base_image_disk(self.name)
        util.log(f"restoring {self.name} original base image disk: {self.disk_path}")
        self.state_file_path.unlink(missing_ok=True)
        self.snapshot_ready = False

    def prepare_for_snapshot(self):
        if not self.is_installed():
            raise RuntimeError(f"guest {self.name} not installed or installed with different tag")

        # if an external domain is used (not one we installed), make sure it uses its original
        # base image disk and not a snapshot-style disk; this covers cases where domain is left
        # running after a crashed test, or CONTEST_LEAVE_GUEST_RUNNING=1
        if not self.disk_path:
            self._restore_original_disk()

        # do guest first boot, let it settle and finish firstboot tasks
        self.start()
        wait_for_ssh(self.ipaddr, self.port)
        util.log("sleeping for 30sec for firstboot to settle")
        time.sleep(30)
        # then shut it down + start again, to get the lowest possible page cache
        # (resulting in smallest possible RAM image)
        # - disable for now, the ~200M saved RAM is not worth the ~2 minutes
        #util.log(f"waiting for clean shutdown of {self.name}")
        #self.shutdown()  # clean shutdown
        #util.log(f"starting {self.name} back up")
        #self.start()
        #wait_for_ssh(self.ipaddr, self.port)
        #util.log("sleeping for 30sec for second boot to settle, for imaging")
        #time.sleep(30)  # fully finish booting (ssh starts early)

        # save a running domain (RAM, but not disk state) to a state file
        # so that it can be restored later
        virsh("save", self.name, self.state_file_path, check=True)

        # modify domain's built-in XML to point to a snapshot-style disk path
        set_image_disk_in_state_file(self.state_file_path, self.snapshot_path, "qcow2")

        self.snapshot_ready = True

    def _restore_snapshotted(self):
        self._destroy_snapshotted()

        cmd = [
            "qemu-img", "create", "-q", "-f", "qcow2",
            "-b", self.disk_path, "-F", self.disk_format,
            self.snapshot_path,
        ]
        subprocess.run(cmd, check=True)

        virsh("restore", self.state_file_path, check=True)
        self.port = ensure_domain_port(self.name)

    def cleanup_snapshot(self):
        if os.environ.get("CONTEST_LEAVE_GUEST_RUNNING") == "1":
            self._log_leave_running_notice()
            return

        self._restore_original_disk()

    @staticmethod
    def _log_leave_running_notice():
        out = textwrap.dedent("""\n
            Leaving guest running, the test might break!
            To ssh into it, log in (ssh) into the VM host first, then do:
                ./contest-sshvm
            """)
        util.log(textwrap.indent(out, "    "), skip_frames=1)

    @contextlib.contextmanager
    def snapshotted(self):
        """
        Create a snapshot, restore the guest, ready it for communication.
        """
        if not self.is_installed():
            raise RuntimeError(f"guest {self.name} not installed or installed with different tag")
        if not self.snapshot_ready:
            raise RuntimeError(
                f"guest {self.name} not prepared for snapshotting, "
                "prepare_for_snapshot() needs to be used first",
            )
        self._restore_snapshotted()
        wait_for_ssh(self.ipaddr, self.port)
        yield self

    @contextlib.contextmanager
    def booted(self, *, safe_shutdown=False):
        """
        Just boot the guest, ready it for communication.

        With 'safe_shutdown', guarantee that the guest shuts down cleanly.
        This is useful for setup-style use cases where the test wants to modify
        the guest before taking a snapshot.
        """
        try:
            self.start()
            wait_for_ssh(self.ipaddr, self.port)
            yield self
        finally:
            if safe_shutdown:
                util.log(f"shutting down {self.name} (safely)")
                self.shutdown()
            else:
                if os.environ.get("CONTEST_LEAVE_GUEST_RUNNING") == "1":
                    self._log_leave_running_notice()
                else:
                    try:
                        util.log(f"shutting down {self.name}")
                        self.shutdown()
                    except TimeoutError:
                        util.log(f"shutdown timed out, destroying {self.name}")
                        self.destroy()

    def _do_ssh(self, *cmd, func=util.subprocess_run, **run_args):
        ssh_cmdline = [
            "ssh", "-q", "-p", str(self.port), "-i", self.ssh_keyfile_path,
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            f"{GUEST_SSH_USER}@{self.ipaddr}", "--", *cmd,
        ]
        if run_args.get("check") and run_args.get("stderr") is None:
            run_args["stderr"] = subprocess.PIPE
        return func(ssh_cmdline, **run_args)

    def ssh(self, *cmd, **kwargs):
        """Run a command via ssh(1) inside the guest."""
        return self._do_ssh(*cmd, **kwargs)

    def ssh_stream(self, *cmd, **kwargs):
        return self._do_ssh(*cmd, func=util.subprocess_stream, **kwargs)

    def _do_scp(self, *args):
        cmd = [
            "scp", "-q", "-P", str(self.port), "-i", self.ssh_keyfile_path,
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            *args,
        ]
        return util.subprocess_run(cmd, check=True, stderr=subprocess.PIPE)

    def copy_from(self, remote_file, local_file="."):
        self._do_scp(f"{GUEST_SSH_USER}@{self.ipaddr}:{remote_file}", local_file)

    def copy_to(self, local_file, remote_file="."):
        self._do_scp(local_file, f"{GUEST_SSH_USER}@{self.ipaddr}:{remote_file}")

    def _do_rsync(self, *args):
        ssh = (
            f"ssh -q -p {self.port} -i {self.ssh_keyfile_path}"
            " -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
        )
        return util.subprocess_run(
            ["rsync", "-a", "-e", ssh, *args], check=True, stderr=subprocess.PIPE,
        )

    def rsync_from(self, remote_path, local_path=".", rsync_opts=()):
        if isinstance(remote_path, (tuple,list)):
            remote_args = (f"{GUEST_SSH_USER}@{self.ipaddr}:{x}" for x in remote_path)
        else:
            remote_args = (f"{GUEST_SSH_USER}@{self.ipaddr}:{remote_path}",)
        self._do_rsync(*rsync_opts, *remote_args, local_path)

    def rsync_to(self, local_path, remote_path=".", rsync_opts=()):
        if isinstance(local_path, (tuple,list)):
            local_args = local_path
        else:
            local_args = (local_path,)
        self._do_rsync(
            *rsync_opts, *local_args, f"{GUEST_SSH_USER}@{self.ipaddr}:{remote_path}",
        )

    def generate_ssh_keypair(self):
        private = self.ssh_keyfile_path
        # don't use .with_suffix() as it would destroy anything after first '.'
        public = Path(f"{private}.pub")
        for filepath in [private, public]:
            filepath.unlink(missing_ok=True)
        util.ssh_keygen(private)
        self.ssh_pubkey = public.read_text().rstrip("\n")

    def guest_agent_cmd(self, cmd, args=None, blind=False):
        """
        Execute an arbitrary qemu-guest-agent command.

        If 'blind' is specified, the command is executed without waiting for
        completion and nothing is returned.
        """
        request = {"execute": cmd}
        if args:
            request["arguments"] = args
        ret = virsh("qemu-agent-command", self.name, json.dumps(request), check=not blind,
                    text=True, stdout=PIPE, stderr=DEVNULL if blind else None)
        if blind:
            return
        return json.loads(ret.stdout)["return"]

    def wipe(self):
        """
        Remove all previous data and metadata of a domain.

        Useful to clean up an unclean state from a previous use of Guest(),
        or just to remove any leftovers after using a one-time guest.
        """
        self.destroy()
        self.undefine(incl_storage=True)
        files = [
            self.ssh_keyfile_path, Path(f"{self.ssh_keyfile_path}.pub"),
            self.snapshot_path, self.state_file_path, self.install_ready_path,
        ]
        for f in files:
            f.unlink(missing_ok=True)
        self.port = None


#
# CentOS Stream 10 cloud image
#

def _host_ca_anchors():
    """
    Yield PEM contents of additional CA certificates (ie. company-internal
    ones) trusted by the host, see update-ca-trust(8).
    """
    for anchors in ["/etc/pki/ca-trust/source/anchors", "/usr/share/pki/ca-trust-source/anchors"]:
        for path in sorted(Path(anchors).glob("*")):
            if not path.is_file():
                continue
            content = path.read_bytes()
            # cloud-init supports only PEM, not DER
            if b"-----BEGIN CERTIFICATE-----" in content:
                yield content.decode()


def _cached_cloud_image():
    """
    Return a path to a local copy of CLOUD_IMAGE_URL, verified against
    its published sha256 checksum, downloading it only if needed.
    """
    reply = requests.get(f"{CLOUD_IMAGE_URL}.SHA256SUM")
    reply.raise_for_status()
    # SHA256 (CentOS-Stream-GenericCloud-10-latest.x86_64.qcow2) = c2667193...
    match = re.search(r"^SHA256 \(.+\) = ([0-9a-f]{64})$", reply.text, flags=re.MULTILINE)
    if not match:
        raise RuntimeError(f"could not find a sha256 checksum in:\n{reply.text}")
    sha256 = match.group(1)

    cached = Path(GUEST_IMG_DIR) / CLOUD_IMAGE_URL.rpartition("/")[2]
    if cached.exists():
        with open(cached, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == sha256:
                util.log(f"using cached {cached}")
                return cached
    util.download(CLOUD_IMAGE_URL, cached, sha256=sha256)
    return cached


#
# guest state checks
#

def guest_domstate(name):
    ret = virsh("domstate", name, stdout=PIPE, stderr=DEVNULL, text=True)
    if ret.returncode != 0:  # not defined
        return ""
    return ret.stdout.strip()


def wait_for_domstate(name, state, timeout=300):
    """
    Wait until the guest reaches a specified libvirt domain state
    ('running', 'shut off', etc.).
    """
    util.log(f"waiting for {name} to be {state} for {timeout}sec")
    end_time = datetime.now() + timedelta(seconds=timeout)
    while datetime.now() < end_time:
        if guest_domstate(name) == state:
            return
    raise TimeoutError(f"wait for {name} to be in {state} timed out")


def get_domain_port(name):
    """Return the active localhost SSH port, or None if no mapping exists."""
    ret = virsh(
        "qemu-monitor-command", name, "--hmp", "info usernet",
        stdout=PIPE, check=True, text=True,
    )
    ports = []
    for line in ret.stdout.splitlines():
        fields = line.split()
        if (
            len(fields) >= 6 and fields[0] == "TCP[HOST_FORWARD]"
            and fields[2] == NETWORK_HOST and fields[5] == "22"
        ):
            ports.append(int(fields[3]))
    if len(ports) > 1:
        raise RuntimeError(
            f"expected one active localhost SSH port for {name}, found {len(ports)}",
        )
    return ports[0] if ports else None


def ensure_domain_port(name):
    """Create a localhost mapping to guest SSH if the running VM lacks one."""
    if (port := get_domain_port(name)) is None:
        virsh(
            "qemu-monitor-command", name, "--hmp",
            f"hostfwd_add tcp:{NETWORK_HOST}:0-:22",
            stdout=PIPE, check=True, text=True,
        )
        if (port := get_domain_port(name)) is None:
            raise RuntimeError(f"QEMU did not report a localhost SSH port for {name}")
    return port


#
# ssh related helpers, generally used from Guest()
#

def wait_for_ssh(host, port=22, *, to_shutdown=False):
    util.wait_for_tcp(host, port, compare=b"SSH-", to_shutdown=to_shutdown)


#
# misc helpers
#

def virsh(*virsh_args, **run_args):
    # --quiet just skips the buggy trailing newline
    cmd = ["virsh", "--quiet", *virsh_args]
    return subprocess.run(cmd, **run_args)


def translate_ssg_kickstart(ks_file):
    """
    Parse (and tweak) a kickstart shipped with the upstream content
    into class Kickstart instance.
    """
    ks_text = ""
    with open(ks_file) as f:
        for line in f:
            line = line.rstrip("\n")

            # use our own password
            if re.match(r"^rootpw ", line):
                line = f"rootpw {GUEST_LOGIN_PASS}"

            # don't hardcode interface name because we use network installs,
            # which fill in the booted-from device automatically
            elif re.match(r"^network ", line):
                line = re.sub(r" --device[= ][^ ]+", "", line)

            ks_text += f"{line}\n"

    # remove %addon oscap, we'll add our own
    ks_text = re.sub(r"\n%addon .+?_oscap\n.+?\n%end[^\n]*", "", ks_text, flags=re.DOTALL)

    # leave original %packages - Anaconda can handle multiple %packages sections
    # just fine (when we later add ours during installation)
    return Kickstart(template=ks_text, partitions=[])


def translate_oscap_kickstart(lines, datastream):
    """
    Parse (and tweak) a kickstart generated via 'oscap xccdf generate fix'.
    """
    bootloader_seen = False
    bootloader_append = "console=ttyS0,115200 mitigations=off"

    ks_text = ""
    for line in lines:
        # use our own password
        if re.match(r"^rootpw ", line):
            line = f"rootpw {GUEST_LOGIN_PASS}"

        # append some optimizations to the existing bootloader line,
        # see Kickstart.TEMPLATE
        elif re.match(r"^bootloader", line):
            bootloader_seen = True
            if "--append" in line:
                line = re.sub(r'--append="([^"]+)"', fr'--append="\1 {bootloader_append}"', line)
            else:
                line = f'{line} --append="{bootloader_append}"'

        # STIG uses 10 GB audit because of DISA requiring large partitions,
        # checked by 'auditd_audispd_configure_sufficiently_large_partition'
        # (see https://github.com/ComplianceAsCode/content/pull/7141)
        # - reducing this to 512 makes the rest of the partitions align
        #   perfectly at 20448 MB, same as other kickstarts
        elif re.match(r"^logvol /var/log/audit .*--size=10240", line):
            line = re.sub(r"--size=[^ ]+", "--size=512", line)

        # replace datastream path for the 'oscap' in %post
        elif re.match(r"^oscap xccdf eval --remediate", line):
            line = re.sub(r"/usr/share/xml/scap[^ ]+\.xml", datastream, line)

        ks_text += f"{line}\n"

    if not bootloader_seen:
        ks_text += f'bootloader --append="{bootloader_append}"\n'

    # leave original %packages - Anaconda can handle multiple %packages sections
    # just fine (when we later add ours during installation)
    return Kickstart(template=ks_text, partitions=[])


def calculate_guest_tag(tags):
    """
    Return a string representing a unified form of a Guest tag string,
    calculated from fmf metadata based test tags passed as 'tags'.

    May return None (which is still a valid Guest tag).
    """
    if "snapshottable" not in tags:
        return None

    # these must be appended in specific deterministic order across tests
    # so that multiple tests with identical requirements can share snapshots
    name = "default"
    if "with-gui" in tags:
        name += "_gui"
    if "uefi" in tags:
        name += "_uefi"
    if "fips" in tags:
        name += "_fips"
    return name


#
# libvirt domain (guest) XML operations
#

def domain_xml_diskinfo(xmlstr):
    domain = ET.fromstring(xmlstr)
    devices = domain.find("devices")
    disk = devices.find("disk")
    driver = disk.find("driver")
    source = disk.find("source")
    if driver is None or source is None:
        raise RuntimeError("invalid disk specification")
    return (domain, devices, disk, driver, source)


def get_image_disk_from_state_file(state_file):
    """Get path/format of the first <disk> definition in a RAM image state file."""
    ret = virsh("save-image-dumpxml", state_file, stdout=PIPE, check=True, text=True)
    _, _, _, driver, source = domain_xml_diskinfo(ret.stdout)
    image_format = driver.get("type")
    source_file = Path(source.get("file"))
    return (source_file, image_format)


def get_domain_base_image_disk(domain):
    ret = virsh("dumpxml", domain, "--inactive", stdout=PIPE, check=True, text=True)
    _, _, disk, driver, _ = domain_xml_diskinfo(ret.stdout)
    backing_store = disk.find("backingStore")
    if backing_store:
        base_image = backing_store.find("source").get("file")
        base_image_format = backing_store.find("format").get("type")
    else:
        base_image = disk.find("source").get("file")
        base_image_format = driver.get("type")
    return (Path(base_image), base_image_format)


def set_image_disk_in_state_file(state_file, source_file, image_format):
    """Set a disk path/format inside a saved guest RAM image state file to 'source_file'."""
    ret = virsh("save-image-dumpxml", state_file, stdout=PIPE, check=True, text=True)
    domain, _, disk, driver, source = domain_xml_diskinfo(ret.stdout)
    driver.set("type", image_format)
    source.set("file", str(source_file))
    # saved state images have empty <backingStore/> for some weird reason,
    # breaking our snapshotting hack -- just remove it
    backing_store = disk.find("backingStore")
    if backing_store is not None:
        disk.remove(backing_store)
    with tempfile.NamedTemporaryFile(mode="wb", suffix=".xml") as f:
        f.write(ET.tostring(domain))
        f.flush()
        virsh("save-image-define", state_file, f.name, check=True)


def set_domain_memory(domain, amount, unit="MiB"):
    """Set the amount of RAM allowed for a defined guest."""
    ret = virsh("dumpxml", domain, stdout=PIPE, check=True, text=True)
    domain = ET.fromstring(ret.stdout)
    for name in ["memory", "currentMemory"]:
        mem = domain.find(name)
        mem.set("unit", unit)
        mem.text = str(amount)
    with tempfile.NamedTemporaryFile(mode="wb", suffix=".xml") as f:
        f.write(ET.tostring(domain))
        f.flush()
        virsh("define", f.name, check=True)
