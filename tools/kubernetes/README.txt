SONiC Kubernetes builder

This builder uses Ubuntu 22.04 userspace and a dedicated Docker daemon inside
one privileged amd64 pod. It does not mount the node's Docker socket, containerd
socket, /dev, or host filesystem. No Kubernetes API token is mounted. Run source
builds as the unprivileged builder user. Privilege is needed for nested containers,
mounts and SONiC image assembly; use a dedicated build namespace and trusted source.

The manifests are templates. Render them with the generic defaults below, or
override the environment variables for a site:

  SONIC_BUILD_NAMESPACE       namespace to create/use (sonic-build)
  SONIC_BUILD_PVC             persistent workspace claim (sonic-work)
  SONIC_BUILD_STORAGE_CLASS   StorageClass (unset: cluster default)
  SONIC_BUILD_NODE            optional hostname nodeSelector entry (unset: none)
  SONIC_BUILD_WORKSPACE_GIB   PVC/emptyDir size and in-pod budget
                              (builder.yaml defaults to 300; ephemeral and
                              preflight default to 150)

Provision:
  tools/kubernetes/render.sh tools/kubernetes/builder.yaml | kubectl apply -f -
  kubectl wait -n "${SONIC_BUILD_NAMESPACE:-sonic-build}" --for=condition=Ready pod/sonic-builder --timeout=300s

The manifest requests 4 CPUs / 32 GiB RAM and limits 8 CPUs / 48 GiB RAM.
It uses a ReadWriteOnce PVC sized by SONIC_BUILD_WORKSPACE_GIB. The persistent
builder defaults to 300 GiB so a staged checkout and Docker layers leave
headroom above the 150 GiB minimum that full-image builds require to remain.
Leave SONIC_BUILD_STORAGE_CLASS unset to use the cluster default StorageClass.
Each manifest writes its mode and the same workspace budget to
/etc/sonic-build-workspace.conf, which survives sudo environment filtering.
Recreate existing pods to install this metadata before image builds. Worktree,
artifacts and Docker layers persist across pod replacement. Delete only the pod
to restart it; deleting the PVC can remove the complete workspace. Bootstrap
package versions follow Ubuntu updates; record resolved image and package
versions when measuring repeatability.

Docker's bridge MTU must match the pod eth0 MTU, otherwise large transfers inside
nested containers can stall. The daemon reads that value at startup. Keep overlay2
on a filesystem supporting d_type; do not put /var/lib/docker on overlayfs or NFS.

The manifests require the unified cgroup v2 hierarchy to be visible in the
privileged pod. Docker's cgroup parent is set to the Kubernetes pod cgroup so
nested build containers inherit its aggregate CPU and memory limits. Otherwise
Docker can create siblings outside the pod and escape those aggregate limits.
The bootstrap verifies the parent before starting the daemon.

Stage source at /work/src/sonic-buildimage, owned by UID 1000:
  git clone --recurse-submodules <repository-url> /work/src/sonic-buildimage

Run:
  kubectl exec -n "${SONIC_BUILD_NAMESPACE:-sonic-build}" sonic-builder -- \
    sudo -u builder bash -lc \
    'cd /work/src/sonic-buildimage; tools/kubernetes/build.sh'

PLATFORM defaults to marvell-teralynx. Pass PLATFORM=broadcom or PLATFORM=mellanox
in the pod environment for other targets. Use a separate PVC, checkout and daemon
for each simultaneous platform build. Do not share writable target directories or
Docker daemons across parallel jobs.

Full-image targets (including explicit TARGETS=target/sonic-*.bin and debug
images) require mode=persistent and at least 150 GiB remaining. The persistent
builder defaults to a 300 GiB budget so the checkout and Docker layers do not
consume the required 150 GiB remainder. The guard runs
before init/configure and checks that the checkout, /work and /var/lib/docker
share a filesystem. Remaining capacity is the smaller of filesystem available
space and the configured budget minus filesystem used space. This intentionally
counts any other data on that filesystem against the budget. A node's large
backing filesystem cannot grant a temporary workspace permission to build images.
Missing or malformed metadata fails closed for image builds. An alternate trusted
configuration file can be selected with SONIC_WORKSPACE_CONFIG.

Component example (run inside the pod as builder):
  TARGETS='target/debs/trixie/platform-modules-midstone-200i_0.2.2_amd64.deb target/python-wheels/trixie/sonic_host_services-1.0-py3-none-any.whl' \
    tools/kubernetes/build.sh

Bookworm build passes are disabled for this initial Trixie component validation.
Validate any required Bookworm images separately before treating a full hardware
image as release-ready. Tests remain enabled. INCLUDE_FIPS=n preserves the CI
policy using conventional cryptography packages. SONIC_CONFIG_BUILD_JOBS controls
concurrent packages; SONIC_CONFIG_MAKE_JOBS controls concurrency within each package.
The initial 2 x 4 setting gives large packages four compiler jobs while keeping
total compilation concurrency within the pod's eight-CPU limit.

The script uses SONIC_CONFIG_USE_NATIVE_DOCKERD_FOR_BUILD=y so slave builds use
the pod daemon rather than starting another nested daemon. The Docker socket
shared with the slave belongs only to this pod. This also keeps all build network
traffic behind the correctly sized Docker bridge.

Makefile.work defaults SONIC_BUILD_NOFILE to 1048576 for both the slave's Docker
soft/hard nofile limits and the build-user soft limit. Image assembly starts
Docker in a chroot and requests that value; a lower slave hard limit fails there
even when the Kubernetes pod and node already allow 1048576. Override the variable
in rules/config.user or on the make command line when a different limit is needed.
The slave also starts with unlimited nproc because the image's Docker startup
requests it in the chroot. Setting it at container creation keeps native-daemon
builds working without adding CAP_SYS_RESOURCE to the slave.

SONiC package logging detaches recipes from the container terminal (stdin is
/dev/null, no controlling tty). Libyang's yanglint Tcl suites used to execute
zero tests under those conditions while CTest reported success; the harness
is patched in src/libyang3/patch/0002-yanglint-tests-without-controlling-tty.patch
so that the suite runs and fails properly without a terminal. Check the
yanglint_interactive counts in the package log when touching libyang3.
Native builds unmask container system paths so libnl's user/network namespace
tests can mount a fresh read-only sysfs.

The default SONiC slave image build deliberately uses --no-cache. For iterative
local work, append DOCKER_NO_CACHE_FLAG= to the script invocation to reuse Docker
layers; use a fresh build for release validation. Debian artifact caches are keyed
by SONiC build dependencies and persist in /work/cache.

To restore a previously saved toolchain into a new pod before configuring the
source:
  gzip -dc <saved-slave-image.tar.gz> | \
    kubectl exec -i -n "${SONIC_BUILD_NAMESPACE:-sonic-build}" sonic-builder -- docker load

The archive checksum and image ID are saved alongside it. It is a build environment
image, not a switch installer. Make verifies the computed slave tag and reuses the
loaded image only while the Dockerfile and pinned inputs match. A cold build is not evidence
of an incremental build speedup; measure both after the first successful image.

preflight.yaml provides a separate temporary workspace sized by
SONIC_BUILD_WORKSPACE_GIB (default 150 GiB) to diagnose runtime and component
compilation while persistent storage is unavailable. It is not an image-build
workspace. Deleting that pod deletes its source, logs and build cache.

ephemeral-builder.yaml provides a local emptyDir workspace on the node selected by
SONIC_BUILD_NODE (or any Linux/amd64 node when unset). It uses the same
workspace budget (default 150 GiB) and 750m CPU / 24 GiB memory requests with
8 CPU / 48 GiB memory limits.
This is a fallback for component builds when the PVC cannot mount. Like the
preflight pod, it is rejected for full-image targets because its workspace is not
persistent. Check node filesystem space and existing requests before using it.
Kubernetes may evict it under disk pressure; copy logs and final artifacts out
promptly. The persistent manifest remains the preferred configuration for
repeatable builds and incremental caches.

For GitHub Actions, define repository variables with the names above and pass
them to the render step, for example SONIC_BUILD_NAMESPACE from
${{ vars.SONIC_BUILD_NAMESPACE }}.

Checking an installer: scripts/verify_installer.py runs read-only checks on any
platform's installer without executing it: the exit_marker boundary, payload
size and SHA-1, trailing bytes, the outer tar, the fs.zip CRCs, a full read of
dockerfs and platform.tar.gz to the end of the compression stream (gzip CRC,
zstd exit status), and, for each expected platform, platforms_asic, its
platform package and the vermagic of every kernel module in it (plus its device
directory in fs.squashfs when unsquashfs is installed). By default the expected
platforms are the release platforms of the installer's ASIC:
  python3 scripts/verify_installer.py --workdir /work/tmp target/sonic-broadcom.bin
Use --platform to name others, --allow-trailing for a signed image and --strict
to fail checks skipped for a missing tool (zstd, unsquashfs). The extraction
needs about twice the installer size under --workdir (default $TMPDIR).
