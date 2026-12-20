import os
import typing

from ..cli import external_commands
from . import log

"""
configure_bridge_forwarding - Enables LLDP (and some other L2 protocols) forwarding on the given Linux bridge

Note that STP or LACP forwarding cannot be enabled this way (in regular Linux kernels). Use
configure_port_forwarding on all bridge ports if you need it.
See https://interestingtraffic.nl/2017/11/21/an-oddly-specific-post-about-group_fwd_mask/ for details
"""
def configure_bridge_forwarding(brname: str) -> bool:
  status = external_commands.run_command(
      ['sudo','sh','-c',f'echo 65528 >/sys/class/net/{brname}/bridge/group_fwd_mask'],
      check_result=True,
      return_stdout=True)
  if status is False:
    return False
  log.print_verbose( f"Enable LLDP forwarding on Linux bridge '{brname}': {status}" )
  return True

"""
configure_port_forwarding - Enable forwarding of L2 control-plane protocols received on a Linux bridge port

Unlike the bridge group_fwd_mask, the port mask can include LACP. The only bit the kernel rejects is bit 1
(Ethernet pause frames). The mask applies to received packets, so it has to be set on all bridge ports.
"""
def configure_port_forwarding(ifname: str) -> bool:
  return bool(external_commands.run_command(
      ['sudo','ip','link','set','dev',ifname,'type','bridge_slave','group_fwd_mask','0xfffd']))

"""
bridge_ports - Returns the interfaces attached to a Linux bridge (an empty list if the bridge does not exist)
"""
def bridge_ports(brname: str) -> typing.List[str]:
  try:
    return sorted(os.listdir(f'/sys/class/net/{brname}/brif'))
  except OSError:
    return []

"""
bridge_exists - Checks whether a Linux bridge with the given name exists

The kernel creates the 'bridge' sysfs directory only for bridge interfaces
"""
def bridge_exists(brname: str) -> bool:
  return os.path.isdir(f'/sys/class/net/{brname}/bridge')
