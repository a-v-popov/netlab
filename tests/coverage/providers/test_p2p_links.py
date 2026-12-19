import pathlib
import typing

import pytest
from box import Box

from netsim import augment, providers
from netsim.cli import external_commands
from netsim.utils import log
from netsim.utils import read as _read

# r2 (libvirt) and r3 (clab) are connected with two P2P links (input_3 and input_6)
TOPOLOGY = pathlib.Path(__file__).parents[2] / 'topology' / 'input' / 'libvirt-clab-complex.yml'

DOMIFLIST = '''
 Interface   Type      Source            Model    MAC
---------------------------------------------------------------------
 vnet1       network   vagrant-libvirt   virtio   52:54:00:00:00:01
 vnet3       network   input_3           virtio   52:54:00:00:00:03
 vnet6       network   input_6           virtio   52:54:00:00:00:06
'''

NETEM = 'qdisc netem 8001: root refcnt 2 limit 1000 delay 10ms  2ms loss 1%\n'
CLSACT = 'qdisc clsact ffff: parent ffff:fff1 \n'

def qdisc_del(intf: str) -> str:
  return f'sudo tc qdisc del dev {intf} clsact'

def qdisc_add(intf: str) -> str:
  return f'sudo tc qdisc add dev {intf} clsact'

def redirect(src: str, dst: str) -> str:
  return f'sudo tc filter add dev {src} ingress protocol all prio 1 matchall action mirred egress redirect dev {dst}'

class CommandRecorder:
  def __init__(self) -> None:
    self.tc: typing.List[str] = []                          # tc commands executed so far
    self.fail: typing.List[str] = []                        # Commands that should fail
    self.domiflist: typing.Union[str,bool] = DOMIFLIST

  def run_command(self, cmd: typing.Union[str,list], **kwargs: typing.Any) -> typing.Union[str,bool]:
    if isinstance(cmd,list) and cmd[:2] == ['virsh','domiflist']:
      return self.domiflist

    assert isinstance(cmd,str) and cmd.startswith('sudo tc ')
    self.tc.append(cmd)
    return cmd not in self.fail

@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> CommandRecorder:
  recorder = CommandRecorder()
  monkeypatch.setattr(external_commands,'run_command',recorder.run_command)
  return recorder

@pytest.fixture
def topology() -> typing.Iterator[Box]:
  log.init_log_system(header=False)
  topology = _read.load(str(TOPOLOGY),relative_topo_name=True,user_defaults=[])
  augment.main.transform(topology)
  providers.mark_providers(topology)
  for link in topology.links:                               # libvirt post_start_lab hook changes link bridge names
    if 'bridge' in link:                                    # ... from libvirt networks to Linux bridges
      link.bridge = f'virbr{link.linkindex}'
  yield topology
  log.init_log_system(header=False)

def test_p2p_redirects(topology: Box, commands: CommandRecorder) -> None:
  providers.connect_p2p_links(topology)

  expected = []
  for vm_intf,c_intf in (('vnet3','bni0n3i1'),('vnet6','bni0n3i4')):
    expected += [
      qdisc_del(vm_intf), qdisc_del(c_intf),
      qdisc_add(vm_intf), redirect(vm_intf,c_intf),
      qdisc_add(c_intf), redirect(c_intf,vm_intf) ]

  assert commands.tc == expected
  assert not log.pending_errors()

# Device quirks (for example, Junos unit 0) can change interface names in node data
def test_p2p_renamed_node_interface(topology: Box, commands: CommandRecorder) -> None:
  for intf in topology.nodes.r2.interfaces:
    intf.ifname += '.0'

  providers.connect_p2p_links(topology)
  assert redirect('vnet3','bni0n3i1') in commands.tc
  assert redirect('vnet6','bni0n3i4') in commands.tc
  assert not log.pending_errors()

def test_p2p_redirect_rollback(topology: Box, commands: CommandRecorder) -> None:
  commands.fail = [ redirect('bni0n3i1','vnet3') ]          # The second redirect on the first link fails
  providers.connect_p2p_links(topology)

  idx = commands.tc.index(commands.fail[0])
  assert redirect('vnet3','bni0n3i1') in commands.tc[:idx]
  assert commands.tc[idx+1:idx+3] == [ qdisc_del('vnet3'), qdisc_del('bni0n3i1') ]
  assert redirect('bni0n3i4','vnet6') in commands.tc        # ... but we still have to connect the second link
  assert len([ line for line in log.get_error_log() if 'Cannot create a P2P link' in line ]) == 1

@pytest.mark.parametrize('domiflist',[ DOMIFLIST.replace('input_','other_'), False ])
def test_p2p_missing_tap(topology: Box, commands: CommandRecorder, domiflist: typing.Union[str,bool]) -> None:
  commands.domiflist = domiflist
  providers.connect_p2p_links(topology)
  assert not commands.tc
  assert len([ line for line in log.get_error_log() if 'Cannot create a P2P link' in line ]) == 2

@pytest.mark.parametrize('qdisc',[ NETEM, NETEM + CLSACT, CLSACT + NETEM ])
def test_tc_show_netem(qdisc: str) -> None:
  assert providers.tc_extract_netem_parameters(qdisc) == ' limit 1000 delay 10ms  2ms loss 1%'

def test_tc_show_no_netem() -> None:
  assert providers.tc_extract_netem_parameters(CLSACT) == ''
