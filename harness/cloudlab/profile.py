"""CloudLab profile for the host contention study.

Requests N bare-metal nodes of one hardware type on a private link
(10.10.1.1, 10.10.1.2, ...). Node 0 is the device under test (DUT); node 1 is
the traffic source for network P2M experiments (TCP / RDMA / latency probe).

Upload this file as a new profile in the CloudLab portal (Experiments ->
Create Experiment Profile -> Source: upload). Pick the hardware type at
instantiation time; check the CloudLab hardware page for which types have
local NVMe and RDMA-capable NICs, and which are Intel vs AMD.

Disk image: "default" picks Ubuntu 24.04 on x86 (kernel/perf 6.8, needed for AMD
Zen 4 counters) and Ubuntu 22.04 ARM on m400. Any image URN can be typed instead
(the Utah ARM image's URN uses a single colon: ...+image+emulab-ops:UBUNTU22-64-ARM).
Changes to this file only take effect after re-uploading it to the portal profile.

No software is installed automatically: `python3 -m hcs remote <session> bootstrap`
(or harness/scripts/setup_node.sh on each node) does that.
"""

import geni.portal as portal
import geni.rspec.pg as pg

pc = portal.Context()
pc.defineParameter('hwtype', 'Hardware type (e.g. an Intel and an AMD type with NVMe)',
                   portal.ParameterType.NODETYPE, 'c6525-100g')
pc.defineParameter('nodes', 'Number of nodes (1 = storage-only experiments)',
                   portal.ParameterType.INTEGER, 2)
X86_IMAGE = 'urn:publicid:IDN+emulab.net+image+emulab-ops//UBUNTU24-64-STD'
ARM_IMAGE = 'urn:publicid:IDN+utah.cloudlab.us+image+emulab-ops:UBUNTU22-64-ARM'  # ARM images live at Utah, not emulab.net
ARM_TYPES = ('m400',)
pc.defineParameter('image', 'Disk image URN. "default" = Ubuntu 24.04 on x86 (kernel/perf 6.8 is needed for '
                   'AMD Zen 4 counters), or the ARM Ubuntu image on ARM types (m400)',
                   portal.ParameterType.STRING, 'default')
pc.defineParameter('linkspeed', 'Link speed in Kbps (0 = any)', portal.ParameterType.INTEGER, 0,
                   advanced=True)
pc.defineParameter('tempstore_gb', 'Size of a temporary filesystem at /mydata in GB, 0 = none '
                   '(check it is not placed on an NVMe device you want to test)',
                   portal.ParameterType.INTEGER, 0, advanced=True)
params = pc.bindParameters()

if params.nodes < 1:
    pc.reportError(portal.ParameterError('need at least one node', ['nodes']))
pc.verifyParameters()

request = pc.makeRequestRSpec()
link = request.LAN('lan') if params.nodes > 2 else (request.Link('link') if params.nodes == 2 else None)
if link is not None and params.linkspeed > 0:
    link.bandwidth = params.linkspeed

for i in range(params.nodes):
    node = request.RawPC('node%d' % i)
    node.hardware_type = params.hwtype
    if params.image != 'default':
        node.disk_image = params.image
    else:
        node.disk_image = ARM_IMAGE if params.hwtype in ARM_TYPES else X86_IMAGE
    if params.tempstore_gb > 0:
        bs = node.Blockstore('bs%d' % i, '/mydata')
        bs.size = '%dGB' % params.tempstore_gb
    if link is not None:
        iface = node.addInterface('if1')
        iface.addAddress(pg.IPv4Address('10.10.1.%d' % (i + 1), '255.255.255.0'))
        link.addInterface(iface)

pc.printRequestRSpec(request)
