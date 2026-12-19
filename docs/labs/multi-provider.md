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

_netlab_ attaches virtual machines and containers connected to the same link to a Linux bridge. Linux bridges drop some layer-2 control-plane protocols (for example, LACP), so **netlab up** uses **tc** redirects to send the traffic on point-to-point links straight from the virtual machine interface to the container interface (and vice versa). You can still use the **[netlab capture](netlab-capture)** and **[netlab tc](netlab-tc)** commands on those links.

By default, the following links use the Linux bridge without the redirects:

* Links with more than two nodes or with [hosts attached to them](links-types) (unless you set the link **type** to **p2p** on a link with two nodes)
* Links with **type** set to **lan**
* Links using an uplink or a user-specified [**bridge**](links-bridge)
* All links when the **defaults.providers.libvirt.p2p_bridge** parameter is set to *True*

```{warning}
**netlab up** creates the redirects between the Linux interfaces that exist when the lab is started. If you recreate a virtual machine or a container without using _netlab_ commands, it might get new Linux interfaces. The other end of the link would still send its traffic to the old interface, and the link would not work until you restart the lab.
```
