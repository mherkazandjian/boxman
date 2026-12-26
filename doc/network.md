# Networking

How boxman attaches VMs to networks, what each mode does, and what boxman
configures on the host beyond what libvirt does by itself.

- [Choosing an attachment](#choosing-an-attachment)
- [Per-cluster networks](#per-cluster-networks)
  - [`mode: nat`](#mode-nat)
  - [`mode: route`](#mode-route)
  - [`mode: bridge`](#mode-bridge)
  - [`mode: isolated`](#mode-isolated)
- [Namespacing: why two clusters never collide](#namespacing-why-two-clusters-never-collide)
- [The routed-network isolation contract](#the-routed-network-isolation-contract)
- [Reconciliation: changing a network after it exists](#reconciliation-changing-a-network-after-it-exists)
- [`shared_networks`: host bridges for hybrid labs](#shared_networks-host-bridges-for-hybrid-labs)
- [`is_global`: attaching to a network boxman does not own](#is_global-attaching-to-a-network-boxman-does-not-own)
- [Troubleshooting](#troubleshooting)
- [Where the code lives](#where-the-code-lives)

## Choosing an attachment

There are six ways to get a NIC into a VM, and picking the wrong one is the
single most common networking mistake with boxman. What separates them is who
owns what:

- **`nat`, `route`, `bridge` and `isolated`** are all boxman-owned libvirt
  networks, declared per cluster, defined on provision and removed on destroy.
  They differ in what sits *underneath*: for `nat`, `route` and `isolated`
  libvirt creates the Linux bridge and deletes it again, while `bridge` wraps a
  host bridge that boxman never creates, touches or removes.
- **`shared_networks`** is a host Linux bridge that boxman creates but never
  destroys.
- **`is_global`** is a bare reference to something boxman does not manage at
  all.

```mermaid
flowchart TD
    Q0["I need a NIC on this VM"] --> Q1{"Does the L2 domain already<br/>exist outside boxman?"}

    Q1 -->|"No, boxman should create it"| Q3{"Must non-boxman things share it?<br/>containerlab, docker, another project"}
    Q3 -->|"Yes"| SN["top-level shared_networks:<br/>boxman creates a host Linux bridge"]
    Q3 -->|"No, boxman VMs only"| Q4{"How should the guests<br/>reach the outside?"}
    Q4 -->|"NAT, behind the host address"| NAT["clusters.c.networks.n<br/>mode: nat"]
    Q4 -->|"Routed, and sealed off from the host"| RT["clusters.c.networks.n<br/>mode: route"]
    Q4 -->|"Not at all: guests only,<br/>no host address, no DHCP"| ISO["clusters.c.networks.n<br/>mode: isolated"]

    Q1 -->|"Yes, a libvirt network"| G["network_adapters[].is_global: true<br/>network_source: default"]
    Q1 -->|"Yes, a host Linux bridge"| Q2{"Reference it by a stable<br/>libvirt network name?"}
    Q2 -->|"Yes, e.g. for live migration"| BR["clusters.c.networks.n<br/>mode: bridge"]
    Q2 -->|"No, just attach to it"| G2["network_adapters[].is_global: true<br/>+ source_type: bridge"]

    style NAT fill:#2ecc71,color:#fff,stroke:none
    style RT fill:#e67e22,color:#fff,stroke:none
    style ISO fill:#34495e,color:#fff,stroke:none
    style BR fill:#9b59b6,color:#fff,stroke:none
    style SN fill:#3498db,color:#fff,stroke:none
    style G fill:#95a5a6,color:#fff,stroke:none
    style G2 fill:#95a5a6,color:#fff,stroke:none
```

At a glance:

| Attachment | Declared under | boxman creates it | `boxman destroy` removes it | Namespaced per cluster | Guest reaches host |
|---|---|---|---|---|---|
| `mode: nat` | `clusters.<c>.networks` | yes | yes | yes | yes |
| `mode: route` | `clusters.<c>.networks` | yes | yes | yes | **no** (DHCP only) |
| `mode: bridge` | `clusters.<c>.networks` | the libvirt network only | the libvirt network only | yes | depends on the bridge |
| `mode: isolated` | `clusters.<c>.networks` | yes | yes | yes | **no host address** (see [caveats](#mode-isolated)) |
| `shared_networks` | top level | yes (the Linux bridge) | **no** | no | depends on the bridge |
| `is_global: true` | on the adapter | no | no | no | depends |

## Per-cluster networks

A network declared under `clusters.<cluster>.networks.<name>` is a libvirt
network that boxman defines, starts, autostarts and — on `boxman destroy` —
removes. `mode:` accepts exactly four values (`nat`, `route`, `bridge`,
`isolated`); anything else is rejected at validation time with `unsupported
forward mode`.

```yaml
clusters:
  cluster_1:
    networks:
      nat1:
        mode: nat
        bridge: { name: virbr9, stp: 'on', delay: '0' }   # name optional
        mac: '52:54:00:0c:00:01'
        ip:
          address: '192.168.10.1'
          netmask: '255.255.255.0'
          dhcp:
            range: { start: '192.168.10.2', end: '192.168.10.99' }
            hosts:
              - { mac: '52:54:00:0c:01:01', ip: '192.168.10.101', name: node01 }
    vms:
      node01:
        network_adapters:
          - { name: adapter_1, network_source: nat1, link_state: 'up' }
```

If `bridge.name` is omitted, boxman picks the first free `virbrX`.

Static reservations are validated up front, because libvirt accepts several
spellings that then define cleanly and hand out an address that cannot work.
Each reservation must carry both a `mac` and an `ip`; the address must be inside
the network and must not be the gateway, the network address or the broadcast
address; and no `mac`, `ip` or `name` may repeat. A reservation *inside* the
DHCP range is fine — dnsmasq excludes a reserved address from dynamic
allocation. The optional `name` becomes the dnsmasq hostname, so the guest also
resolves by name on that network.

### `mode: nat`

libvirt creates the bridge, runs dnsmasq on it, and installs its own masquerade
and `FORWARD` rules when the network starts. **boxman adds nothing** — no
iptables rules of its own. Guests reach the internet through the host's
address, reach the host, and reach each other.

```mermaid
flowchart LR
    subgraph HOST["host"]
        direction TB
        BR["virbr9  192.168.10.1<br/>dnsmasq: DHCP + DNS"]
        NAT["libvirt MASQUERADE<br/>nat table, libvirt-installed"]
        BR --- NAT
    end
    V1["node01<br/>192.168.10.101"] --- BR
    V2["node02<br/>192.168.10.102"] --- BR
    NAT --> NET(("internet"))

    style BR fill:#2ecc71,color:#fff,stroke:none
    style NAT fill:#7f8c8d,color:#fff,stroke:none
```

Use it for anything that just needs to work: guests pull packages, you SSH in
from the host, and nothing outside the host can reach them unsolicited.

### `mode: route`

libvirt forwards the guest subnet **without** NAT, so guest addresses appear on
the wire as themselves. That makes the subnet reachable from elsewhere only if
your upstream router has a route back to it — nothing on the host arranges
that for you.

On top of libvirt's forwarding, boxman applies an **isolation contract**: the
host and the guests may not talk to each other at all, while guests on the same
bridge talk freely. This is the mode's main reason to exist in boxman, and it is
described in full in [its own section](#the-routed-network-isolation-contract).

```mermaid
flowchart LR
    subgraph GUESTS["guests on the bridge"]
        V1["node01<br/>10.0.14.101"]
        V2["node02<br/>10.0.14.102"]
        V1 <-->|"allowed"| V2
    end
    subgraph HOST["host"]
        BR["virbr10  10.0.14.1<br/>dnsmasq: DHCP only"]
        HS["host IP stack<br/>sshd, services, DNS"]
        FWD["FORWARD<br/>routed, no NAT"]
    end
    V1 --- BR
    V2 --- BR
    BR -."BLOCKED both ways,<br/>except UDP 67/68".- HS
    BR --- FWD
    FWD --> UP(("upstream<br/>needs a route back"))

    style BR fill:#e67e22,color:#fff,stroke:none
    style HS fill:#c0392b,color:#fff,stroke:none
```

Consequences worth knowing before you choose this mode:

- **No DNS from the host.** libvirt's dnsmasq serves DNS on the bridge address,
  which the isolation makes unreachable. Guests need an externally reachable
  resolver. boxman actively stops dnsmasq from advertising the unusable one
  (see below).
- **No SSH from the host to the guest**, so `boxman ssh` cannot reach a VM
  whose only NIC is on a routed network. Give such a VM a second adapter on a
  `nat` network if you want management access.
- **A default route is not handed out**, so a guest with only this NIC has no
  gateway unless you configure one.

### `mode: bridge`

Points a libvirt network at an **already existing** host Linux bridge. boxman
defines and removes the libvirt network; it never creates or deletes the bridge
underneath, and installs no firewall rules.

```yaml
networks:
  migration:
    mode: bridge
    bridge:
      name: br-migration     # must already exist and be administratively up
vms:
  node01:
    network_adapters:
      - { name: adapter_1, network_source: migration }
```

The block is deliberately narrow: `ip`, `mac`, `bridge.stp` and `bridge.delay`
are **rejected**, because addressing and link policy belong to the host bridge,
not to a network that merely references it.

For a libvirt URI with no authority (`qemu:///system`, a local unix socket),
boxman probes `/sys/class/net/<bridge>/bridge` and the interface's `IFF_UP` flag
before defining anything. `operstate` is deliberately not consulted: an up
bridge with no attached ports commonly reports `unknown`. For any
authority-bearing URI — including `qemu://localhost/system` and
`qemu+ssh://hv/system` — the client's `/sys` is not authoritative, so the check
is skipped and the endpoint's own libvirt daemon validates the bridge at
`net-start`.

Use it when several hypervisors should map one stable network name onto their
own local bridge, which is what live migration wants. Use `shared_networks`
instead when you want boxman to *create* the bridge on this host.

The two combine: a `mode: bridge` network may name a bridge that a top-level
`shared_networks:` entry in the same `conf.yml` creates, because
`ensure_shared_bridges()` runs before `define_networks()` on every `provision`
and `up`. That gives direct-boot (ISO/PXE) VMs — whose first NIC is a
`networks: [{name: …}]` entry resolved as a libvirt network, not an adapter —
a way onto a host bridge. `boxes/proxmox-nested-ceph-cluster/` uses it to
stretch one L2 across two hypervisors: hpe1 runs a `mode: nat` network whose
dnsmasq holds `dhcp.hosts` reservations for *every* node's pinned
`networks[].mac`, hpe2 runs a `shared_networks` bridge + `mode: bridge`
network, and a VXLAN enslaved to both bridges (outside boxman) joins them.

> **Ownership warning.** Moving a network between `nat`/`route`/`isolated` and
> `bridge` crosses bridge ownership: libvirt deletes a bridge it manages, and preserves
> one it does not. Use different bridge names across that transition, or omit
> the managed side's `bridge.name` so boxman reserves a fresh automatic one.

### `mode: isolated`

An **address-free** L2 segment for labs: guests on the bridge reach each other,
and nothing else is configured. boxman renders the network with no `<forward>`
element and no `<ip>` element:

```yaml
networks:
  test:
    mode: isolated
    bridge: { stp: 'off', delay: '0' }   # all optional; stp is off unless set
```

```xml
<network>
  <name>bprj__…__test</name>
  <uuid>…</uuid>
  <bridge name='virbr12' stp='off' delay='0'/>
  <mac address='52:54:00:0a:0b:0c'/>
</network>
```

libvirt creates the Linux bridge, and deletes it with the network, just as for
`nat` and `route`. Without an `<ip>` the host holds no address on the bridge,
so libvirt has nothing to run DHCP or DNS from and no gateway to hand out.
Guests configure their own addresses: statically, or from a DHCP server that
runs inside one of the guests. **boxman installs no firewall rules** for this
mode. Whatever libvirt itself does for a network without `<forward>` still
applies.

Accepted keys: `bridge.name`, `bridge.stp`, `bridge.delay` and `mac`, with the
same meaning as for `nat`, except that `bridge.stp` is `off` unless the config
sets it (`on` for `nat` and `route`): the host holds no address on this bridge,
so it has no reason to take part in the guests' spanning tree. Their values are
checked before anything is written or defined: `bridge.name` must be a valid
Linux bridge name (at most 15 of `A-Z a-z 0-9 _ . -`), `bridge.delay` a
non-negative integer and `mac` six colon-separated hex groups. Any other key
(`netmask`, `forward`, `dns`, a misspelt `bridge.stpp`) is refused in the same
one error, where the other modes ignore it. These keys are **rejected** for a
reason of their own, because they contradict an address-free network:

| Key | Why |
|---|---|
| `ip` (any form, even an empty `ip:`) | the address, the netmask and every DHCP setting live under it; use `nat` or `route` for an addressed network |
| `dhcp` | libvirt serves no DHCP here; run a DHCP server in a guest if you need one |
| `ipv6` | guest-to-guest IPv6 via `<network ipv6='yes'>` is not supported yet |

This is narrower than libvirt's own "isolated network", which may also carry a
host address. That addressed variant is not supported. When boxman reads back
a live network that has no `<forward>`, it reports its mode as `isolated`. A
live forward-less network that does hold an `<ip>` is drift from the
address-free configuration, and so is one whose root carries
`<network ipv6='yes'>` (a missing attribute and `ipv6='no'` both match). So is
a change between `isolated` and any other mode. All of these are structural,
so they need `--recreate-networks`. A host address of either family counts: an
IPv6 `<ip>` is drift too.

Consequences worth knowing before you choose this mode:

- **The host cannot reach the guests over this network.** `boxman ssh` and the
  generated `ssh_config` need another route in: a second adapter on a network
  the host has an address on (`nat`, say), or console access (`virsh console`).
  With `ip.dhcp` (a `range` or `hosts`) on that network, boxman reaches the VM
  through that NIC, by its MAC. Without it (a static plan), boxman takes the
  first address a lease, the ARP table or the guest agent reports, passing over
  the NICs on isolated networks: an address there is never the one it uses.
- **A VM whose every adapter is on an isolated network is not reached at all.**
  boxman knows from the config that the host has no route to it, so it does not
  wait for its address, adds no ssh key to it (with or without an `admin_pass`,
  and not as a failure), and writes no `ssh_config` entry for it, whatever
  address its guest agent reports. The inventory still lists it. The connection
  summary at the end of `provision`, `up` and `update` says so in place of its
  ssh lines: `connect via ssh: not from this host, every adapter is on a mode:
  isolated network, which the host has no address on`. `env.sh`'s
  `GATEWAYHOST`, where `boxman ssh` with no name goes, is the first VM the host
  can reach (the first VM when it can reach none).
- **An address-free bridge is not, by itself, a containment boundary.** Linux
  can still accept a frame that arrives on the bridge and is addressed to one
  of the host's *other* addresses. If the lab depends on guests not reaching the
  host, check the host's own settings (reverse-path filtering, routes, IPv6 on
  the bridge) before relying on it. libvirt still installs its own rules for a
  network without `<forward>` (it rejects forwarding into and out of the bridge
  and lets guests talk to each other), and on a firewalld host it puts the
  bridge in its `libvirt` zone. Under the docker runtime the bridge lives in the
  runtime container's network namespace: "the host" is then that container,
  which runs the jump host's sshd and has iptables and nftables but no
  firewalld, so the zone does not apply; the machine itself does not see the
  bridge. boxman runs the same virsh commands under both runtimes and no
  firewall command under either.

#### Example: a two-VM lab on two address-free networks

`tx` and `rx` share the `test` segment. `rx` also has a NIC on a second
segment, `outside`. Neither network has a host address or libvirt DHCP. The
guests' addresses come from the image or from cloud-init, not from boxman.
Credentials and the image source belong in the usual `templates:` section and
are omitted here.

Neither VM has an adapter the host can reach, so `boxman up` does not wait for
their addresses, adds no key, and leaves them out of `ssh_config`; `boxman ssh`
has nowhere to go. To manage them from the host, give one of them a first
adapter on a small `nat` network with `ip.dhcp`, and reach the other from it.

```yaml
clusters:
  lab:
    base_image: lab-base             # a template from the templates: section
    networks:
      test:
        mode: isolated
        bridge: { stp: 'off', delay: '0' }
      outside:
        mode: isolated
        bridge: { stp: 'off', delay: '0' }
    vms:
      tx:
        hostname: dev-tx
        cpus: { sockets: 1, cores: 1, threads: 1 }
        memory: 1024
        network_adapters:
          - { name: test, network_source: test, mac: '52:54:00:00:00:01', link_state: up }
      rx:
        hostname: dev-rx
        cpus: { sockets: 1, cores: 1, threads: 1 }
        memory: 1024
        network_adapters:
          - { name: test, network_source: test, mac: '52:54:00:00:00:02', link_state: up }
          - { name: outside, network_source: outside, mac: '52:54:00:00:00:03', link_state: up }
```

## Namespacing: why two clusters never collide

A per-cluster network's libvirt name is built from the project and cluster:

```
bprj__<project>__bprj__clstr__<cluster>__clstr__<network>
```

So `nat1` in `cluster_1` and `nat1` in `cluster_2` are two different libvirt
networks, with their own bridges, address ranges and DHCP scopes — even inside
one `conf.yml`, and certainly across projects. They are isolated at L2 and
cannot see each other's traffic.

```mermaid
flowchart TB
    subgraph P["project: myproject"]
        subgraph C1["cluster_1"]
            N1["nat1 -> bprj__myproject__bprj__clstr__cluster_1__clstr__nat1<br/>virbr9  192.168.10.0/24"]
            A["node01"] --- N1
        end
        subgraph C2["cluster_2"]
            N2["nat1 -> bprj__myproject__bprj__clstr__cluster_2__clstr__nat1<br/>virbr10  192.168.20.0/24"]
            B["node01"] --- N2
        end
    end
    N1 -. "no L2 path" .- N2

    style N1 fill:#2ecc71,color:#fff,stroke:none
    style N2 fill:#3498db,color:#fff,stroke:none
```

This is why "my two clusters can talk to each other" is almost always a
misdiagnosis. If you *want* them to, give both a `shared_networks` bridge.

Adapter `network_source` is resolved in this order:

1. names a top-level `shared_networks` key → rewritten to that host bridge, and
   `source_type: bridge` is set for you;
2. otherwise `is_global: true` → left exactly as written;
3. otherwise → namespaced with the rule above.

Writing `source_type: bridge` by hand without `is_global: true` does not work:
step 3 still namespaces the value and the attach fails on a bridge that does not
exist. Prefer `shared_networks:`, which sets both correctly.

## The routed-network isolation contract

Only `mode: route` gets this. `nat` and `bridge` networks are untouched.

**The contract:** guests on the bridge may talk to each other; the host and the
guests may not talk at all — except DHCP, and only when the network declares a
`dhcp:` block of its own.

The DHCP exception is not a convenience. libvirt runs dnsmasq **on the host**,
bound to the bridge address, so DHCP terminates on the host and travels `INPUT`
and `OUTPUT` — exactly the chains being blocked. Without a hole, a routed
network could never hand out the addresses it advertises.

### The rules boxman installs

Two chains per bridge, one per direction, hooked from `INPUT` and `OUTPUT`:

```text
  guest ──▶ [ INPUT  -i virbr10 ] ──▶ BXM_ISO_I_virbr10
                                        -p udp --dport 67 -j ACCEPT  ◀╮
                                        -j DROP                       │ present
                                                                      │ only if
  host  ──▶ [ OUTPUT -o virbr10 ] ──▶ BXM_ISO_O_virbr10               │ DHCP is
                                        -p udp --dport 68 -j ACCEPT  ◀╯ declared
                                        -j DROP

  guest ──▶ [ FORWARD ] -i virbr10 -o virbr10 -j ACCEPT   ◀ guest-to-guest
```

Three details that are load-bearing:

- **They live in dedicated chains, not loose in `INPUT`/`OUTPUT`.** Reconciling
  is then "flush and refill in order" rather than "insert and hope the ordering
  survived" — `iptables -I` pushes to the top, so a DROP re-inserted after an
  ACCEPT silently lands above it and re-breaks DHCP.
- **The chain prefix is short on purpose.** iptables caps a chain name at 28
  characters and an interface name may be 15, so `BXM_ISO_I_` leaves just enough
  room. Non-alphanumeric characters in the bridge name are replaced with `_`.
- **The hole is UDP 67/68 only.** DNS on port 53 stays blocked, which is why
  the DNS advertisement has to go too.

Older boxman versions wrote these rules directly into `INPUT`/`OUTPUT`. Those
are detected and deleted on every apply, so a host does not accumulate them.

### Why the DHCP offer is trimmed

Opening the firewall for DHCP is only *safe* once dnsmasq has stopped
advertising things the isolation makes unreachable. libvirt's dnsmasq hands out
the bridge address as both router (DHCP option 3) and DNS server (option 6).
Both are unreachable by construction here, and the router option is actively
harmful: it installs a default route at metric 0, which outranks the guest's
real NIC and black-holes all of its traffic.

So for a routed network with DHCP, boxman emits a dnsmasq override in the
network XML that suppresses both options — an empty `dhcp-option=N` tells
dnsmasq to omit that option entirely:

```xml
<network xmlns:dnsmasq='http://libvirt.org/schemas/network/dnsmasq/1.0'>
  ...
  <dnsmasq:options>
    <dnsmasq:option value='dhcp-option=3'/>
    <dnsmasq:option value='dhcp-option=6'/>
  </dnsmasq:options>
</network>
```

The guest gets an address and a netmask, and nothing it cannot use.

**The two halves are interlocked.** Before punching the firewall hole, boxman
reads the *live* definition with `net-dumpxml` and checks the suppression is
actually there. A network defined by an older boxman still advertises the bad
options, so opening DHCP for it would produce exactly the breakage the trimming
prevents. In that case the hole stays shut and you get:

```
network <name>: keeping DHCP blocked because the live definition still
advertises a router and DNS server that this network's isolation makes
unreachable. Reconcile plans this as a structural change, so `boxman up
--recreate-networks` will migrate it; DHCP is allowed once it has.
```

That migration path exists because `dhcp_options_trimmed` is a
[structural field](#reconciliation-changing-a-network-after-it-exists) — libvirt
cannot change dnsmasq options on a live network, and leaving them unmodelled
would have made such a network plan as "no change" and stay unmigratable
forever.

### Self-healing

Isolation rules are **host iptables state, not libvirt state**. A reboot, an
`iptables -F`, or a docker restart that rebuilds the filter table removes them,
while the libvirt network itself autostarts perfectly happily without them —
leaving a routed network that is up, working, and no longer isolated.

So the rules are re-asserted on **every** `boxman up` and `boxman update`, not
only when the network is first defined. The check is exact: the chain must be
hooked, and its contents must match the expected rule list in length, order and
body. Extras count as drift too — a broad `-j ACCEPT` above the drop would
satisfy a loose "ends with a DROP" check while isolating precisely nothing.

Per network, the outcome is one of:

| Outcome | Meaning |
|---|---|
| `skipped` | not a routed network |
| `absent` | the network is not defined; its own failure is reported elsewhere |
| `ok` | rules were already present and correct |
| `repaired` | rules were missing or wrong and have been re-applied (logged as a **warning** — the network was unprotected until now) |
| `drifted` | as `repaired`, but this was a dry run so nothing was touched |
| `failed` | the rules could not be applied |

A `failed` isolation fails the whole run. Exiting 0 while guests can still reach
the host would report containment that does not exist.

### Privileges, and what a failed query means

`iptables` needs `CAP_NET_ADMIN` even to *read* a chain — an unprivileged
`iptables -C` fails with `Permission denied (you must be root)` rather than
answering. So every isolation command is issued as a **privileged** command:
boxman prefixes `sudo` unless the command already runs as root *where it
executes*. Under the local runtime that is the boxman process; under the
docker-compose runtime every command is already `docker exec --user root`, so
no prefix is added there — the host user's identity is irrelevant, and the
container may not ship `sudo` at all. This is not governed by
`provider.libvirt.use_sudo`, for the reason given under
[`shared_networks`](#shared_networks-host-bridges-for-hybrid-labs): that flag
describes *virsh*, and `false` is the right value for a libvirt-group user whose
`iptables` still needs root. The explicit per-command lists are honoured —
`sudo_skip_commands: [iptables]` suppresses the prefix, `force_sudo_commands`
forces it.

Nothing is inferred from a failed command. Every question — is this rule
present, does this chain exist — is answered from the contents of one
`iptables -S` listing that **succeeded**; the exit status of a probe is never
read as an answer. `iptables -C` reports a missing rule with exit 1, but so
does `sudo` when it is refused for that particular command, `docker exec` when
the container is not running, and a shell that cannot find the binary — and a
launcher's refusal read as "absent" is how a removal once reported success
having deleted nothing. If the listing fails, the run fails with
`cannot read the firewall — 'iptables -S' exited N: <stderr>`; if a change is
refused, the run fails on that command with its status and stderr. Neither
path is transactional: the changes made before the refusal are kept, nothing
is rolled back, and what the run could not read or change stays exactly where
it was. The next privileged `boxman up` reconciles the isolation and the next
`boxman destroy` finishes the removal.

## Reconciliation: changing a network after it exists

Edit a network in `conf.yml` and the next `boxman up` or `boxman update` picks
it up — no re-provision. What happens depends on *what* changed, because libvirt
only permits some sections to be edited in place.

```mermaid
flowchart TD
    A["compare conf.yml against<br/>virsh net-dumpxml"] --> B{"defined in libvirt?"}
    B -->|"no"| C["create<br/>net-define + net-start + net-autostart"]
    B -->|"yes"| D{"what differs?"}
    D -->|"nothing"| E["none"]
    D -->|"dhcp range / reservations only"| F["live<br/>virsh net-update"]
    D -->|"a structural field"| G{"--recreate-networks given?"}
    G -->|"no"| H["report the drift,<br/>apply nothing"]
    G -->|"yes"| I["destroy + define again,<br/>then reconnect the guests"]

    style C fill:#2ecc71,color:#fff,stroke:none
    style F fill:#3498db,color:#fff,stroke:none
    style H fill:#f39c12,color:#fff,stroke:none
    style I fill:#c0392b,color:#fff,stroke:none
```

| Changed | Applied how | Disruptive |
|---|---|---|
| `ip.dhcp.hosts` | `virsh net-update --live --config` | no — dnsmasq reloads, the bridge stays up |
| `ip.dhcp.range` | same, as delete + add (libvirt refuses `modify` on a range) | no |
| network defined but stopped | started | no |
| network absent | defined and started | no |
| `mode`, `ip.address`, `ip.netmask`, `mac`, `bridge.name`, `bridge.stp`, `bridge.delay`, DHCP option suppression; for `mode: isolated`, a host address (`<ip>` of either family) or `<network ipv6='yes'>` on the live network | destroy + define again | **yes**, needs `--recreate-networks` |

`bridge.name` is only compared when the config pinned one; otherwise boxman
assigned it and libvirt is authoritative.

A guest holding a lease keeps its old address until renewal, so a new
reservation takes hold at the next renewal or an `ifdown`/`ifup` in the guest.

**Why a recreate is disruptive.** libvirt answers *"can't update 'ip' section of
network"* for these fields, so the only way to apply them is to destroy the
network — which deletes the bridge and leaves every attached guest with a dead
NIC. libvirt does **not** reconnect them. With `--recreate-networks`, boxman
prompts with the affected VMs (skip with `-y`) and afterwards reconnects each
one: a hot detach/attach where the machine type supports PCI hotplug, otherwise
a graceful reboot.

Two values are normalised so they do not read as permanent drift: an unquoted
`stp: on` (YAML makes that the boolean `True`; libvirt stores `on`), and a
short-form network `mac:` like `52:54:0:a:b:c`, which libvirt zero-pads. A
reservation `mac:` is *not* padded — libvirt keeps those verbatim.

> **A reservation `name:` may not contain `&`, `<`, `>`, `"` or `'`.** libvirt
> writes the name back out unescaped internally, so such a network defines fine
> and then fails at `net-start` with `EntityRef: expecting ';'`. boxman rejects
> the name up front instead.

## `shared_networks`: host bridges for hybrid labs

A top-level `shared_networks:` entry is a plain Linux bridge on the host — not
a libvirt network, and **not namespaced**. Both sides of a hybrid topology
attach to the same bridge, so a boxman VM and an emulated switch can trade
LLDP, DHCP, 802.1Q and STP as if they were cabled into the same physical switch.

```yaml
shared_networks:
  app_bridge:
    bridge: br-app
    mtu: 9500          # containerlab veths default to 9500; bridges to 1500
    stp: false
```

```mermaid
flowchart TB
    subgraph HOST["host"]
        BR["br-app (Linux bridge)"]
    end
    VM1["boxman VM<br/>interface type='bridge'"] --- BR
    VM2["boxman VM<br/>(another cluster)"] --- BR
    CL["containerlab node<br/>host:br-app endpoint"] --- BR
    DK["docker-compose box<br/>macvlan"] --- BR

    style BR fill:#3498db,color:#fff,stroke:none
```

`ensure()` is idempotent for a single declaration: create if missing, bring up,
apply MTU and STP when declared — plus, on a bridge it had to create, STP off as
a defined starting point. There is **no teardown** — `boxman destroy` leaves shared
bridges alone, because another project may still be using one. Removing them is
an explicit user action.

**Privileges.** Creating a bridge, setting its MTU or STP, installing the accept
rule and writing `bridge-nf-call-iptables` are netlink and sysfs writes that need
`CAP_NET_ADMIN` — root, in practice. No group membership substitutes for it: a
user in the `libvirt` group still gets `RTNETLINK answers: Operation not
permitted` from `ip link add`. So boxman prefixes these commands with `sudo`
unless it is already running as root, where the prefix would be not just
redundant but a liability — a container image frequently has no `sudo` at all.

Being root is not sufficient — and, strictly, not necessary either. What the
kernel checks is `CAP_NET_ADMIN` in the process's *effective* set. uid 0
normally carries it, but a container started without `--cap-add=NET_ADMIN` is
refused even as uid 0, and `sudo` cannot recover a capability that the bounding
set excludes. Conversely a non-root process that has been granted the capability
directly does not need `sudo` at all — boxman does not detect that case and will
still add the prefix.

A seccomp profile is a third, separate restriction: it filters the syscall
itself, so granting the capability does not lift it.

This is deliberately **not** governed by `provider.libvirt.use_sudo`. That
setting answers a different question — whether *virsh* needs sudo — and `false`
is the correct answer for a libvirt-group user whose `ip link` nonetheless needs
root. The presence probe `ip link show` reads netlink and is never privileged, so
a host running boxman unprivileged for read-only work still works.

A command the host refuses ends the run in one line, exit 2: the entry, the
command and what it printed. The bridges done so far stay.

`boxman update --dry-run` makes and sets none of them: it says what it would do.

> **That "boxman will not tear it down" is the only sense in which a shared
> bridge is safe across projects.** Bridge names are global and not namespaced,
> and every run re-writes the settings it declares onto whatever bridge the name
> resolves to, so two projects that declare the same bridge differently get
> last-run-wins.
> Every project sharing a bridge must agree on its settings. Two entries of one
> project that name one bridge and set it differently are refused before
> anything is made.

A setting you *do* declare is written on every run, so it is the declarations
that collide — not the omissions:

| Setting | On every `ensure()` | If a project omits it |
|---|---|---|
| bridge exists, link `up` | re-applied | — |
| `mtu` | applied only when declared | the existing MTU is left alone |
| `stp` | applied only when declared | left alone; a bridge boxman *creates* starts with STP off |
| `disable_netfilter` | acts only when `true` | the host-global sysctl is **not** restored to `1` |

So the way to stay out of a co-tenant's way is to leave a key out entirely.
Declaring `stp: false` is not the same as omitting it — the first is an opinion
that gets written over anyone who asked for `true`, the second leaves the bridge
as it is.

`disable_netfilter` is the one that cannot be undone this way: once any project
has set it, `bridge-nf-call-iptables` stays at `0` until a reboot or kubelet puts
it back. No later boxman run restores it.

`stp` and `disable_netfilter` accept the same spellings as a libvirt network's
`bridge.stp` — booleans, or `on`/`true`/`yes`/`1` and `off`/`false`/`no`/`0`.
Anything else is rejected, and a key written with no value at all is an error
rather than a silent "leave it alone": quoting matters here, because a bare
truthiness test would read `"off"` as on.

By default boxman also installs a **scoped** per-bridge accept rule so bridged
lab frames survive a docker-style `FORWARD` DROP policy:

```
-i br-app -o br-app -m physdev --physdev-is-bridged -j ACCEPT
```

inserted into `FORWARD`, and into `DOCKER-USER` as well when that chain exists
— docker recreates but does not flush `DOCKER-USER`, so that copy survives a
daemon restart. Only the IPv4 table is covered; a host with a restrictive IPv6
`FORWARD` policy needs the analogous `ip6tables` rule, which boxman does not
install yet.

The alternative, `disable_netfilter: true`, sets the host-global
`bridge-nf-call-iptables=0` instead. It is a discouraged opt-in: it weakens
docker and kubernetes bridge filtering **host-wide**, and is reverted by any
reboot or by kubelet. Prefer the default.

Bridge names must match `^[a-zA-Z0-9_.-]{1,15}$` — the kernel's `IFNAMSIZ` is 16
bytes including the trailing NUL.

## `is_global`: attaching to a network boxman does not own

`is_global: true` on an adapter disables namespacing entirely, so
`network_source` is taken as a literal libvirt network name:

```yaml
network_adapters:
  - name: adapter_1
    network_source: default      # the stock libvirt network
    is_global: true
```

Add `source_type: bridge` to name a host Linux bridge instead of a libvirt
network. boxman will not create, validate or remove any of it — that is the
point of the escape hatch.

## Troubleshooting

**Guests get an address and reach the host, but nothing past it.** Docker and
libvirt are fighting over the shared `filter` table; docker leaves the `FORWARD`
policy at `DROP` and libvirt's rules are collateral damage. This is common
enough to have its own write-up with the full fix — see
[Docker and libvirt fight over the same firewall table](../README.md#docker-and-libvirt-fight-over-the-same-firewall-table)
in the main README. `python3 scripts/installer/check_prerequisites.py` detects
both the acute and the latent form.

**A routed guest has an address but no connectivity at all.** Check whether the
network was defined by an older boxman that still advertises the unreachable
gateway: `virsh net-dumpxml <name> | grep dhcp-option`. If nothing comes back,
migrate it with `boxman up --recreate-networks`.

**A routed guest cannot resolve names.** Expected: DNS on the bridge is
unreachable by design. Configure an externally reachable resolver in the guest.

**`boxman ssh` cannot reach a VM.** If its only adapter is on a `mode: route`
network, the host cannot reach it at all. Add a second adapter on a `nat`
network.

**`bridge '<name>' is already in use by another active network`.** Two networks
want the same bridge. Either pin distinct `bridge.name` values or omit them and
let boxman allocate free `virbrX` names.

**`ip link ...` fails with `RTNETLINK answers: Operation not permitted`.**
Possible causes include insufficient privileges and syscall restrictions. They
look identical from the error and need different fixes:

- *Not root, and `sudo` unavailable or unauthorised.* Give the invoking user a
  working `sudo`; for an unattended run, a passwordless rule covering `ip`,
  `iptables`, and `tee` as well if any entry sets `disable_netfilter: true`.
- *Already root, but `CAP_NET_ADMIN` is not in the bounding set* — typically a
  container started without `--cap-add=NET_ADMIN`. Adding `sudo` changes
  nothing, because it cannot grant a capability the bounding set excludes;
  grant it to the container instead.
- *The capability is present but a seccomp profile blocks the syscall.* A
  different fix again — granting `CAP_NET_ADMIN` does not lift a syscall
  filter; relax or replace the profile.

`provider.libvirt.use_sudo` is unrelated to all three and will not fix any of
them — see **Privileges** above.

**`cannot read the firewall — 'iptables -S' exited N: …`** or
**`failed to execute 'iptables -D …': …`** during a routed network's setup or
teardown. The isolation code could not read or change the firewall and reports
that instead of assuming the rules absent. The changes it made before the
refusal are kept, and a privileged `boxman up` or `boxman destroy` finishes the
job — see [what a failed query
means](#privileges-and-what-a-failed-query-means). The tail of the message
says which launcher or backend refused:

- `sudo: a password is required`, or `… is not in the sudoers file` (exit 1):
  `sudo` refused before `iptables` ran. Give the invoking user a passwordless
  rule for `iptables`; an unattended run cannot answer a prompt.
- `Permission denied (you must be root)` (exit 4): `iptables` itself ran
  unprivileged — `iptables` is listed in `sudo_skip_commands`, or the process
  is root without `CAP_NET_ADMIN` (see the `ip link` entry above).
- `container … is not running` (exit 1): the docker runtime's container is
  down; `boxman up` starts it again.
- `command not found` (exit 127): no `sudo` or no `iptables` where the command
  executes.

`use_sudo` will not fix any of these, for the same reason as above.

**A network change appears to do nothing.** It is probably structural, and
boxman reports the drift but applies nothing without `--recreate-networks`. Run
with `-v` to see the plan lines (`network <c>/<n>: forward mode ... (needs
recreate)`).

## Where the code lives

| Concern | File |
|---|---|
| Network definition, modes, iptables isolation | `src/boxman/providers/libvirt/net.py` |
| Desired-vs-live diff and the reconcile plan (pure functions) | `src/boxman/providers/libvirt/net_reconcile.py` |
| The libvirt session's network members: plan, define, apply live, remove | `src/boxman/providers/libvirt/net_session.py` |
| Reconcile orchestration, isolation self-healing, failure reporting | `src/boxman/manager_parts/networks.py` |
| Name qualification and adapter resolution | `src/boxman/manager_parts/naming.py` |
| Host Linux bridges for shared L2 | `src/boxman/hostnet/shared_bridges.py` |
| Network XML template | `src/boxman/assets/network.xml.j2` |
| Adapter XML template | `src/boxman/assets/network_interface.xml.j2` |

Related documents: the [tutorial](tutorial/README.md) walks a NAT network
end to end, and the docker-compose provider has its
[own networking model](docker-compose-provider/config-schema.md) (cluster
-internal docker networks plus macvlan onto a `shared_networks` bridge).
