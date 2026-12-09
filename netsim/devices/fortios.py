#
# FortiOS quirks
#
from box import Box

from ..augment import devices as a_devices
from ..augment import nodes as a_nodes
from ..data import removed_attributes
from ..utils import log
from ..utils import routing as _routing
from . import _Quirks
from ._common import check_indirect_static_routes


def check_bgp_gr_restart_time(node: Box) -> None:
  for rp_data,_,vname in _routing.rp_data(node,'bgp'):
    if rp_data.get('gr.restart_time',None) != 0:
      continue

    vrf_info = f' in VRF {vname}' if vname else ''
    log.error(
      f'FortiOS does not support bgp.gr.restart_time value 0{vrf_info} on node {node.name}',
      log.IncorrectValue,
      'fortios',
      doc_url='caveats/#caveats-fortios')


def check_ospf_gr(node: Box) -> None:
  for o_data,_,vname in _routing.rp_data(node,'ospf'):
    gr = o_data.get('gr',None)
    if not isinstance(gr,dict):
      continue

    restart_on = 'restart' in gr
    helper_on = 'helper' in gr
    helper_off = removed_attributes(o_data,'gr.helper')
    vrf_info = f' in VRF {vname}' if vname else ''

    # FortiOS has one OSPF GR switch. Restart implies helper on FortiOS,
    # but helper-only input must not enable forwarding-state preservation.
    if helper_on and not restart_on:
      log.error(
        f'FortiOS cannot enable the OSPF graceful-restart helper role without restart '
        f'(set ospf.gr.restart) on node {node.name}{vrf_info}',
        log.IncorrectValue,
        'fortios',
        doc_url='caveats/#caveats-fortios')
    elif restart_on and helper_off:
      log.error(
        f'FortiOS cannot enable OSPF graceful-restart restart while ospf.gr.helper is disabled '
        f'on node {node.name}{vrf_info}',
        log.IncorrectValue,
        'fortios',
        doc_url='caveats/#caveats-fortios')

    helper_data = gr.get('helper',{})
    if isinstance(helper_data,dict) and 'grace_period' in helper_data:
      log.warning(
        text=f'FortiOS cannot limit OSPF graceful-restart helper grace period on node {node.name}{vrf_info}',
        flag='gr_helper_grace',
        module='ospf',
        doc_url='caveats/#caveats-fortios')


def explicit_mtu(node: Box, intf: Box) -> int | None:
  """
  MTU specified for the interface: link/interface MTU or the VLAN MTU. A node-level VLAN MTU of
  a VLAN without a global MTU reaches only routed interfaces, so the VLAN MTU of bridged members
  comes from node VLAN data.
  """
  if 'mtu' in intf:
    return intf.mtu
  vname = intf.get('vlan.access',None) or intf.get('vlan.native',None)
  return None if vname is None else node.vlans[vname].get('mtu',None)


def fix_mtu(node: Box, implicit_mtu: int) -> None:
  """
  Configure the requested interface MTUs within FortiOS constraints:

  * A subinterface MTU cannot exceed the MTU of its parent interface
  * A subinterface without MTU configuration follows the MTU of its parent interface
  """
  node_mtu = node.get('mtu',None)

  def requested_mtu(intf: Box) -> int | None:
    mtu = explicit_mtu(node,intf)
    return mtu if mtu is not None else node_mtu

  ports = { intf.ifindex: intf for intf in node.interfaces if not intf.get('virtual_interface',False) }
  subifs: dict[int,list[Box]] = { ifindex: [] for ifindex in ports }
  for intf in node.interfaces:
    if 'parent_ifindex' not in intf:
      continue
    if intf.parent_ifindex not in subifs:
      log.error(
        f'VLAN subinterface {intf.ifname} on node {node.name} has a virtual parent interface',
        log.IncorrectValue,
        'fortios',
        more_hints='netlab supports FortiOS VLAN trunks only on physical interfaces',
        doc_url='caveats/#caveats-fortios')
      continue
    subifs[intf.parent_ifindex].append(intf)

  for ifindex,parent in ports.items():
    need = max([ mtu for mtu in map(requested_mtu,subifs[ifindex]) if mtu is not None ],default=0)
    p_explicit = explicit_mtu(node,parent)
    if p_explicit is not None and need > p_explicit:
      log.error(
        f'Interface {parent.ifname} on node {node.name} has MTU {p_explicit}, but its VLAN subinterfaces need {need}',
        log.IncorrectValue,
        'fortios',
        more_hints='A FortiOS VLAN subinterface cannot have a larger MTU than its parent interface',
        doc_url='caveats/#caveats-fortios')
      continue

    if p_explicit is None and node_mtu is not None and need > node_mtu:
      log.warning(
        text=f'MTU of interface {parent.ifname} on node {node.name} raised from node MTU {node_mtu} to {need}' + \
             ' to fit its VLAN subinterfaces',
        module='fortios',
        doc_url='caveats/#caveats-fortios')

    p_requested = requested_mtu(parent)
    if p_requested is not None:
      parent.mtu = max(p_requested,need)
    elif need > implicit_mtu:
      parent.mtu = need

    for subif in subifs[ifindex]:
      mtu = requested_mtu(subif)
      if mtu is not None:
        subif.mtu = mtu
      elif parent.get('mtu',implicit_mtu) > implicit_mtu:
        subif.mtu = implicit_mtu                                    # Keep it from following the parent MTU


def check_mtu(node: Box, topology: Box, implicit_mtu: int) -> None:
  """
  Check the MTU every interface will use with the core checks, including the MTUs FortiOS
  derives without MTU configuration
  """
  features = a_devices.get_device_features(node,topology.defaults).initial
  intf_by_index = { intf.ifindex: intf for intf in node.interfaces }

  def effective_mtu(intf: Box) -> int | None:
    if intf.get('type',None) == 'svi':                              # A software switch uses the MTUs of its members;
      members = [ m for m in node.interfaces                        # ... the smallest one covers every member in checks
                    if intf.vlan.name in (m.get('vlan.access',None),m.get('vlan.native',None)) ]
      return min([ mtu for mtu in map(effective_mtu,members) if mtu is not None ],default=None)
    if 'mtu' in intf:
      return intf.mtu
    if 'parent_ifindex' in intf:                                    # A subinterface follows its parent MTU
      return effective_mtu(intf_by_index[intf.parent_ifindex])
    return None if intf.get('virtual_interface',False) else implicit_mtu

  for intf in node.interfaces:
    mtu = effective_mtu(intf)
    if mtu is not None:
      a_nodes.check_interface_mtu(node,intf,mtu,features)


class FortiOS(_Quirks):

  @classmethod
  def device_quirks(self, node: Box, topology: Box) -> None:
    check_indirect_static_routes(node)
    check_bgp_gr_restart_time(node)
    check_ospf_gr(node)
    implicit_mtu = a_devices.get_consolidated_device_data(node,topology.defaults).implicit_mtu
    fix_mtu(node,implicit_mtu)
    check_mtu(node,topology,implicit_mtu)
