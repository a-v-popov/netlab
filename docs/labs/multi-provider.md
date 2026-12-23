(labs-multi-provider)=
# Combining Virtualization Providers

You can use multiple virtualization providers within the same lab topology. One of them is the _primary_ provider specified in the **provider** topology attribute, other(s) are _secondary_ providers specified with **provider** attribute on individual nodes.

```{warning}
You MUST use **[netlab up](../netlab/up.md)** to start the lab and **[netlab down](../netlab/down.md)** to stop the lab when using a combination of virtualization providers. _netlab_ has to do some heavy lifting behind the scenes to make it work.
```

For example, you could have a topology that implements routers as virtual machines (using _libvirt_ primary provider) and end hosts as containers (using _clab_ secondary provider):

```
provider: libvirt

nodes:
  h1:
    device: linux
    provider: clab
  r1:
    device: iosv
    module: [ ospf ]
  r2:
    device: iosv
    module: [ ospf ]
  h2:
    device: linux
    provider: clab

links:
- h1-r1
- r1-r2
- r2-h2
```

_netlab_ supports the following combinations of primary/secondary virtualization providers:

| Primary provider | Secondary provider(s) |
| ---------------- | --------------------- |
| libvirt          |  clab                 |

(multi-provider-links)=
## Links Between Virtual Machines and Containers

A link between two routers is a *[p2p](links-types)* link even when one of them is a virtual machine and the other one a container. _netlab_ uses a vEth pair to implement it: *containerlab* creates the vEth pair and leaves one end of it in the host network namespace, and the virtual machine is connected to that interface with a MACVTAP interface in *passthrough* mode. There is no Linux bridge between the two devices, so the link transports all layer-2 control-plane protocols, including LACP.

The container does not notice when the virtual machine is stopped: its end of the link stays up. Routing protocols and LACP detect the failure when their timers expire, but static routes and link aggregation groups without LACP keep using the link.

These links are *lan* links using a Linux bridge:

* Links with more than two nodes or with [hosts attached to them](links-types)
* Links with **type** set to **lan**
* Links using a user-specified [**bridge**](links-bridge)
* Two-node links when the **defaults.providers.libvirt.p2p_bridge** parameter is set to *True*

Links with an [uplink](libvirt-network-external) are also *lan* links. They use MACVTAP and macvlan interfaces attached to the uplink instead of a Linux bridge. Set the uplink with the **libvirt.uplink** attribute; _netlab_ copies it to the containers and rejects a **clab.uplink** attribute specified without it.

_netlab_ creates the Linux bridges for *lan* links between virtual machines and containers before starting the lab devices, and removes them when you stop the lab. The **bridge** attribute of these links is thus the name of a Linux bridge, not the name of a *libvirt* network:

* If the bridge already exists, _netlab_ uses it and does not remove it when you stop the lab.
* To use an existing *libvirt* network, set the **bridge** attribute to the network name and **libvirt.permanent** to **True**. _netlab_ connects the containers to the Linux bridge of that network. The network must exist before you start the lab.

```{warning}
The virtual machines are connected to interfaces created by *containerlab*. If you recreate the containers (for example, with **containerlab deploy \-\-reconfigure**) while the virtual machines are running, the *p2p* links between them stop working. Restart the whole lab with **netlab down** followed by **netlab up**.

**netlab up \-\-snapshot** does not restart the containers when some virtual machines connected to them are already running. It stops with an error if those virtual machines have lost their links with the containers.

If you stop and start a virtual machine without using **netlab up** (rebooting it is fine), it gets new MACVTAP interfaces. That works for virtual machines using *virtio* network interfaces, as they tell the MACVTAP interfaces which multicast packets they want to receive. Other virtual machines (for example, those using *e1000* network interfaces) rely on **netlab up** to enable the reception of all multicast packets; after such a restart, routing protocols and LACP stop working on their *p2p* links with containers.
```

(multi-provider-static)=
### Static Addresses

The nodes connected to *p2p* links get their addresses [in a different way](links-default-pools) than the nodes connected to *lan* links. If you use a static address on one end of a link between a virtual machine and a container, the address _netlab_ assigns to the other end could be the same, resulting in a *duplicate address* error. To fix that error, use one of these options:

* Specify static addresses on both ends of the link.
* Set the **prefix.allocation** link attribute to **sequential** to assign addresses in the order the nodes are listed on the link.
* Set the **prefix.allocation** link attribute to **id_based** if the link prefix is large enough for the node IDs (the default /30 prefix usually is not).
* Set the link **type** to **lan** to get the addresses assigned by earlier _netlab_ releases. LACP does not work on such a link.
