#
# Vagrant/libvirt provider module
#

import argparse
import os
import typing

from box import Box

from ...augment import devices
from ...augment.links import get_link_by_index
from ...cli import external_commands
from ...utils import linuxbridge, log, strings
from .. import (
  _Provider,
  add_default_config_mode,
  get_provider_forwarded_ports,
  node_add_forwarded_ports,
  tc_netem_set,
  validate_mgmt_ip,
)
from . import labops, stats


class Libvirt(_Provider):

  """
  pre_transform hook: select links that have to use a Linux bridge
  """
  def pre_transform(self, topology: Box) -> None:
    if not 'links' in topology:
      _Provider.pre_transform(self,topology)
      return

    for l in topology.links:                                     # Set 'uplink' attribute on 'public' links
      if not l.get('libvirt.public',False):                      # Skip links without 'public' attribute
        continue
      if l.get('libvirt.uplink',''):                             # Skip links with 'uplink' attribute
        continue
      l.libvirt.uplink = 'eth0'                                  # Default uplink name is eth0

    _Provider.pre_transform(self,topology)

    p2p_bridge = topology.defaults.get('providers.libvirt.p2p_bridge',False)
    for l in topology.links:
      labops.check_clab_uplink(l,topology)
      if l.get('libvirt.uplink',None):                           # Set 'public' attribute if the link has an uplink
        if not 'public' in l.libvirt:                            # ... but no 'public' libvirt attr
          l.libvirt.public = 'bridge'                            # ... default mode is bridge (MACVTAP)

      """
      The libvirt links could be modeled as P2P links (using UDP tunnels) or LAN
      links using a Linux bridge. It's better to use the UDP tunnels, but we
      must us the Linux bridge if:

      * The link type is 'lan' or 'stub' (set/used elsewhere, also includes
        hosts connected to links)
      * The system defaults say P2P links should be modeled as bridges (used for
        traffic capture)
      * The link or any of the interfaces has the 'tc' parameter

      The links with non-libvirt nodes (they have the libvirt.provider attribute)
      never use UDP tunnels. P2P links between VMs and containers use vEth pairs
      (see pre_output_transform) and can have 'tc' parameters. These links have to
      be LAN links only if they use an uplink or a user-specified bridge.

      However, we should never set the link type for virtual links. Currently,
      that would be tunnel and loopback links; VLAN/SVI links are created later.
      """
      if l.get('type','') in ['tunnel','loopback']:
        continue

      must_be_lan = p2p_bridge and l.get('type','p2p') == 'p2p'
      if l.get('libvirt.provider',None):
        if 'vlan' not in l.get('type',''):
          must_be_lan = must_be_lan or 'bridge' in l or l.get('libvirt.uplink',None)
      else:
        must_be_lan = must_be_lan or 'tc' in l or [ intf for intf in l.interfaces if 'tc' in intf ]
      if must_be_lan:
        l.type = 'lan'
        if not 'bridge' in l:
          l.bridge = "%s_%d" % (topology.name[0:10],l.linkindex)

  """
  Add default provider forwarded ports to node data
  """
  def augment_node_data(self, node: Box, topology: Box) -> None:
    node_fp = get_provider_forwarded_ports(node,topology)
    if node_fp:
      node_add_forwarded_ports(node,node_fp,topology)

  def node_post_transform(self, node: Box, topology: Box) -> None:
    if node.get('_set_ifindex'):
      labops.pad_node_interfaces(node,topology)
    validate_mgmt_ip(node,required=True,v4only=True,provider='libvirt',mgmt=topology.addressing.mgmt)

    # The device defaults should include libvirt.node.cpu and libvirt.node.memory (used in define-domain.j2)
    # unless the node is not a real VM ('none' device and its descendants use 'none' image)
    #
    if node.box != 'none':
      for kw in ('cpu','memory'):
        if kw not in node.libvirt and kw not in node:
          log.error(
            f'Device {node.device} used by node {node.name} does not define the default libvirt VM {kw}',
            category=log.MissingValue,
            module='libvirt',
            more_hints=f'Set defaults.devices.{node.device}.libvirt.node.{kw} or nodes.{node.name}.libvirt.{kw}',
            doc_url='labs/libvirt/#libvirt-vm-settings')

    # libvirt does not support provider-specific netlab_config_mode parameter (it can work with 'netmiko),
    # but we have to make it work with "none" device to pass CI/CD integration tests.
    #
    ncm = devices.get_node_group_var(node,'netlab_config_mode',topology.defaults)
    if not ncm:
      return

    # Backward compatibility: sh/cp_sh config modes were used to deploy netmiko-based scripts
    # on Linux VMs. Replace them with netmiko and tell the user to fix their settings.
    # TODO: remove in a future release
    #
    if ncm in ('sh','cp_sh') and \
        'netmiko' in devices.get_device_features(node,topology.defaults).get('initial.config_mode',[]):
      log.warning(
        text=f'netlab_config_mode {ncm} is deprecated on {node.device} virtual machines, using netmiko instead',
        more_hints=[
          "Use 'netlab defaults --user --regex config_mode' to find user default settings that might need fixing",
          "Set the netlab_config_mode to 'netmiko' to deploy configuration scripts with netmiko"],
        module='libvirt',
        once=True,
        doc_url='platforms/#platform-config-mode')
      node.netlab_config_mode = ncm = 'netmiko'

    if ncm not in topology.defaults.providers.libvirt.config_mode and node.device != 'none':
      log.error(
        f'netlab_config_mode {ncm} does not work with libvirt provider',
        category=log.IncorrectAttr,
        doc_url='platforms/#platform-config-mode')
      return

    add_default_config_mode(node,topology)

  def transform_node_images(self, topology: Box) -> None:
    self.node_image_version(topology)

  def pre_output_transform(self, topology: Box) -> None:
    _Provider.pre_output_transform(self,topology)
    for link in topology.links:                                     # Adjust links to deal with subprovider gotchas
      lv_data = link.get('libvirt',{})                              # Get libvirt-related link data
      if 'uplink' in lv_data or 'public' in lv_data:                # Is this an uplink?
        labops.check_uplink_name(link)                              # ... check it has a valid interface name
        link.pop('bridge',None)                                     # ... remove bridge name (there's no bridge)

      if not labops.is_clab_link(link):                             # Skip links that are not connecting VMs with containers
        continue

      link.setdefault('clab',{})
      host_ifname = labops.get_host_ifname(link,topology)
      if host_ifname:                                               # P2P link: containerlab creates a vEth pair with one end
        link.clab.host_ifname = host_ifname                         # ... in the host namespace
      elif link.type == 'lan':
        link.node_count = 999                                       # Fake link count to force clab to use a bridge
        if 'bridge' in link and lv_data.get('permanent',False):     # The link uses an existing libvirt network
          link.clab.external_bridge = True                          # ... so netlab must not create its bridge

    for node in topology.nodes.values():                            # Now find P2P tunnel links and create interface data needed for Vagrantfile
      for intf in node.interfaces:
        if not intf.get('linkindex',None):                          # Cannot get interface index, skip it
          continue
        if intf.get('virtual_interface',None):                      # Virtual interface, skip it
          continue

        link = get_link_by_index(topology,intf.linkindex)           # Get the link object based on intf linkindex
        if link is None:                                            # Weird, cannot find the link, skip it
          continue

        if not 'libvirt' in link.provider:                          # Not a libvirt link? skip it
          continue

        if 'bridge' in link:                                        # Copy link bridge name into interface for P2P links
          intf.bridge = link.bridge                                 # that became stubs due to unmanaged node removal

        if labops.is_clab_link(link) and 'uplink' not in link.get('libvirt',{}):
          intf.setdefault('libvirt',{})
          if 'host_ifname' in link.clab:                            # P2P link with a container: connect the VM directly to the
            intf.libvirt.type = 'veth'                              # ... host end of the vEth pair (created by containerlab)
            intf.libvirt.public = 'passthrough'
            intf.libvirt.uplink = link.clab.host_ifname
          elif 'bridge' in link and 'external_bridge' not in link.clab:   # LAN link with containers: use the Linux bridge created by
            intf.libvirt.type = 'bridge'                            # ... netlab before the containers are started

        if 'libvirt' in link:                                       # Do we have libvirt-specific data on the link?
          intf.libvirt = link.libvirt + intf.libvirt                # ... then add it to the interface data
          continue                                                  # ... and move on -- links with libvirt attributes
                                                                    # ... are not tunnels
        if len(link.provider) > 1:                                  # Skip multi-provider links
          continue

        if len(link.interfaces) == 2 and link.type == 'p2p':
          intf.libvirt.type = "tunnel"                              # ... found a true libvirt-only P2P link, set type to tunnel

        if intf.get('libvirt.type') != 'tunnel':                    # The current link is not a tunnel link, move on
          continue

        link.pop("bridge",None)                                     # And now the real work starts. Pop the bridge attribute first

        remote_if_list = [ rif for rif in link.interfaces if rif.node != node.name or rif.ifindex != intf.ifindex ]
        if len(remote_if_list) != 1:                                # There should be only one remote interface attached to this link
          log.error(
            f'Cannot find remote interface for P2P link from node {node.name}',
            more_data=[f'interface: {intf}',f'link: {link}',f'iflist {remote_if_list}'],
            category=log.FatalError,
            module='libvirt')
          return

        remote_if = remote_if_list[0]                               # Get remote interface
        intf.remote_ifindex = remote_if.ifindex                     # ... and copy its ifindex
        intf.remote_id = topology.nodes[remote_if.node].id          # ... and node ID
        if not intf.remote_id:
          log.error(
            f'Cannot find remote node ID on a P2P link from node {node.name}',
            more_data=[f'interface {intf}',f'link {link}'],
            category=log.FatalError,
            module='libvirt')
          return

  def pre_start_lab(self, topology: Box) -> None:
    log.print_verbose('pre-start hook for libvirt')
    # Starting from vagrant-libvirt 0.7.0, the destroy actions deletes all the networking
    #  including the "vagrant-libvirt" management network.
    #  Let's re-create it if missing!
    os.environ["LIBVIRT_DEFAULT_URI"] = "qemu:///system"            # Create system-wide libvirt networks
    labops.create_vagrant_network(topology)
    if topology.libvirt.providers:                                  # Secondary providers are started before the VMs
      labops.start_vagrant_network(topology)                        # ... and need a working management network
      for link in topology.links:
        if labops.is_clab_link(link) and 'bridge' in link:          # ... and the bridges of existing libvirt networks
          labops.prepare_shared_network(link)
    labops.create_vagrant_batches(topology)

  def pre_stop_lab(self, topology: Box) -> None:
    log.print_verbose('pre-stop hook for libvirt')
    os.environ["VAGRANT_DEFAULT_PROVIDER"] = "libvirt"              # Force Vagrant to use libvirt as the provider

  """
  A restarted container gets new vEth pairs, and the running VMs lose their P2P links with it. Do not
  restart containers when resuming a lab with running VMs, or give up if the links are already broken.
  """
  def keep_secondary_nodes(self, topology: Box, s_provider: str) -> bool:
    if s_provider != 'clab':
      return False

    vm_links = labops.get_running_vm_links(topology,self.get_node_name)
    broken = [ l._linkname for l in vm_links if not labops.find_macvtap(l.clab.host_ifname) ]
    if broken:
      log.fatal(
        'Running virtual machines have lost their links with containers',
        module='libvirt',
        more_data=[ f'Broken links: {", ".join(broken)}' ],
        more_hints="Use 'netlab down' followed by 'netlab up' to restart the lab",
        doc_url='labs/multi-provider/#multi-provider-links')

    return bool(vm_links)

  def post_start_lab(self, topology: Box) -> None:
    log.print_verbose('libvirt lab has started, fixing Linux bridges')
    os.environ["LIBVIRT_DEFAULT_URI"] = "qemu:///system"            # post-start can run in another process (netlab up --phase)
    broken_links = False
    for l in topology.links:
      if 'host_ifname' in l.get('clab',{}):                         # P2P link with a container, no bridge to fix
        broken_links = not labops.enable_macvtap_multicast(l,topology) or broken_links
        continue

      brname = l.get('bridge',None)
      if not brname:                                                # Link not using a Linux bridge
        continue
      if not 'libvirt' in l.provider:                               # Not a libvirt link, skip it
        continue
      if labops.is_clab_link(l):                                    # The bridge was configured before starting containers
        continue

      if log.debug_active('libvirt'):
        print(f'libvirt post_start_lab: fixing Linux bridge {brname} for link {l._linkname}',flush=True)

      linux_bridge = labops.get_linux_bridge_name(brname)
      if linux_bridge is None:
        continue

      l.bridge = linux_bridge
      log.print_verbose(f"... network {brname} maps into {linux_bridge}")
      labops.configure_network_bridge(linux_bridge)

    if broken_links:
      log.fatal('Some links between virtual machines and containers do not work, aborting',module='libvirt')

  def get_lab_status(self,collect_status: dict) -> Box:
    return stats.get_lab_status(collect_status)

  def get_node_name(self, node: str, topology: Box) -> str:
    return f'{ topology.name.split(".")[0] }_{ node }'

  def validate_node_image(self, node: Box, topology: Box) -> None:
    box_list = getattr(self,'box_list',None)
    if not box_list:                                        # Create an box cache on first call
      box_list = external_commands.run_command(             # Get the list of Vagrant boxes
                      ['vagrant', 'box', 'list'],
                      check_result=True, ignore_errors=True, return_stdout=True, run_always=True)
      box_list = box_list if isinstance(box_list,str) else ''
      self.box_list = box_list.split('\n')

    log.print_verbose(f'libvirt: validating node {node.name} image {node.box}')
    box_specs = node.box.split(':')
    box_name = box_specs[0]
    box_version = box_specs[1] if len(box_specs) > 1 else ''

    for box_line in self.box_list:                          # Iterate over Vagrant boxes
      if '(libvirt' not in box_line:                        # Ignore non-libvirt boxes
        continue
      if box_name + ' ' in box_line and box_version + ')' in box_line:
        return                                              # Matching box name and version

    log.print_verbose(f'libvirt: image {node.box} is not installed')
    dp_data = devices.get_provider_data(node,topology.defaults)
    if 'build' not in dp_data:                              # We have no build recipe, let's hope it's downloadable
      return

    log.error(
      f'Vagrant box {node.box} used by node {node.name} is not installed',
      category=log.IncorrectValue,
      module='libvirt',
      more_hints=[ 
        f"This box is not available on Vagrant Cloud and has to be installed locally.",
        f"If you have the Vagrant box available in a private repository, use the",
        f"'vagrant box add <url>' command to add it, or use this recipe to build it:",
        dp_data.build ],
      doc_url='labs/libvirt/#libvirt-vagrant-boxes')

  def get_linux_intf(
        self,
        node: Box,
        topology: Box,
        ifname: str,
        op: str,
        hint: str,
        report_error: bool = True,
        exit_on_error: bool = True) -> typing.Optional[str]:

    intf = [ intf for intf in node.interfaces if intf.ifname == ifname ][0]
    if_source = intf.get('libvirt.uplink',None) or intf.get('bridge',None)
    if not if_source:                                               # Snapshot file does not contain vEth names, find the link
      link = get_link_by_index(topology,intf.get('linkindex',0))    # ... and get the vEth name from link data
      if link:                                                      # ... or the bridge name when the peer is unmanaged
        if_source = labops.get_host_ifname(link,topology) or link.get('bridge',None)
    if intf.get('libvirt.type',None) == 'tunnel' or not if_source:
      if report_error:
        log.error(
          f'Cannot perform {op} on libvirt point-to-point links',
          category=log.FatalError,
          module='libvirt',
          skip_header=True,
          exit_on_error=exit_on_error,
          hint=hint,
          doc_url='labs/libvirt/#libvirt-capture' if hint == 'capture' else 'links/#links-netem')
      return None

    domiflist = external_commands.run_command(
                  ['virsh','domiflist',f'{topology.name}_{node.name}'],
                  check_result=True,
                  return_stdout=True)
    if not isinstance(domiflist,str):
      log.error(
        f'Cannot get the list of libvirt interface for node {node.name}',
        category=log.FatalError,
        module='libvirt',
        skip_header=True,
        exit_on_error=exit_on_error)
      return None

    for intf_line in domiflist.split('\n'):
      intf_data = strings.string_to_list(intf_line)
      if len(intf_data) != 5:
        continue
      if intf_data[2] == if_source:
        return intf_data[0]

    log.error(
      f'Cannot find the interface on node {node.name} attached to {if_source}',
      category=log.FatalError,
      module='libvirt',
      skip_header=True,
      exit_on_error=exit_on_error)
    return None

  def capture_command(self, node: Box, topology: Box, args: argparse.Namespace) -> typing.Optional[list]:
    ifname = self.get_linux_intf(node,topology,args.intf,op='packet capture',hint='capture')
    if not ifname:
      return None

    cmd = strings.string_to_list(topology.defaults.netlab.capture.command)
    cmd = strings.eval_format_list(cmd,{'intf': ifname})
    return ['sudo'] + cmd

  def set_tc(self, node: Box, topology: Box, intf: Box, error: bool = True) -> None:
    vm_intf = self.get_linux_intf(
                node,topology,ifname=intf.ifname,
                op='traffic control',hint='tc',report_error=error, exit_on_error=False)
    if not vm_intf:
      return

    status = tc_netem_set(intf=vm_intf,tc_data=intf.tc)
    if status is False:
      log.error(
        text=f'Failed to deploy tc policy on {node.name} interface {intf.ifname} (Linux interface {vm_intf})',
        module='libvirt',
        skip_header=True,
        category=log.ErrorAbort,
        doc_url='links/#links-netem')
    elif status:
      log.info(text=f'Traffic control on {node.name} {intf.ifname}:{status}')
