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

_netlab_ attaches virtual machines and containers connected to the same link to a Linux bridge (links using [uplinks](libvirt-network-external) are connected directly to the server interface). A link between a virtual machine and a container is a *[p2p](links-types)* link if it connects two routers. The following links are *lan* links:

* Links with more than two nodes or with [hosts attached to them](links-types) (unless you set the link **type** to **p2p** on a link with two nodes)
* Links with **type** set to **lan**
* Links using an uplink or a user-specified [**bridge**](links-bridge)
* All links when the **defaults.providers.libvirt.p2p_bridge** parameter is set to *True*

Linux bridges drop some layer-2 control-plane protocols (for example, LACP). **netlab up** changes the settings of the Linux bridge ports on *p2p* links between virtual machines and containers to forward all those protocols apart from Ethernet pause frames. If that fails on a link that needs LACP, **netlab up** reports an error and stops; on other links, it displays a warning.

```{warning}
**netlab up** configures the Linux interfaces that exist when the lab is started. If you recreate a virtual machine or a container without using _netlab_ commands, it might get new Linux interfaces. The link would still work, but LACP would not until you restart the lab.
```

(multi-provider-static)=
### Static Addresses

The nodes connected to *p2p* links get their addresses [in a different way](links-default-pools) than the nodes connected to *lan* links. If you use a static address on one end of a link between a virtual machine and a container, the address _netlab_ assigns to the other end could be the same, resulting in a *duplicate address* error. To fix that error, specify static addresses on both ends of the link, set the link **type** to **lan**, or set the **prefix.allocation** link attribute to **id_based**.
