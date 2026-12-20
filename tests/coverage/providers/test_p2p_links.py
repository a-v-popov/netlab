import argparse
import pathlib
import typing

import pytest
from box import Box

from netsim import augment, cli, providers
from netsim.cli import _phases, external_commands, up
from netsim.utils import linuxbridge, log
from netsim.utils import read as _read

# r2 (libvirt) and r3 (clab) are connected with two P2P links (input_3 and input_6)
TOPOLOGY = pathlib.Path(__file__).parents[2] / 'topology' / 'input' / 'libvirt-clab-complex.yml'

# The LAG is not the first link to ensure its link index differs from the LAG interface index
LAG_TOPOLOGY = '''
name: input
provider: libvirt
defaults.device: eos
module: [ lag ]
nodes:
  r2:
  r3:
    provider: clab
links:
- r2-r3
- lag.members: [ r2-r3, r2-r3 ]
'''

# Used by the traffic control step of 'netlab up'
DOMIFLIST = '''
 Interface   Type      Source            Model    MAC
---------------------------------------------------------------------
 vnet1       network   vagrant-libvirt   virtio   52:54:00:00:00:01
 vnet6       network   input_6           virtio   52:54:00:00:00:06
'''

def port_mask(intf: str) -> str:
  return f'sudo ip link set dev {intf} type bridge_slave group_fwd_mask 0xfffd'

class CommandRecorder:
  def __init__(self) -> None:
    self.cmds: typing.List[str] = []                        # Commands executed so far
    self.fail: typing.List[str] = []                        # Commands that should fail
    self.ports: typing.Dict[str,typing.List[str]] = {}      # Linux bridge ports

  def run_command(self, cmd: typing.Union[str,list], **kwargs: typing.Any) -> typing.Union[str,bool]:
    if isinstance(cmd,list):
      cmd = ' '.join(cmd)
    if cmd.startswith('virsh domiflist'):
      return DOMIFLIST

    self.cmds.append(cmd)
    return cmd not in self.fail

  def bridge_ports(self, brname: str) -> typing.List[str]:
    return sorted(self.ports.get(brname,[]))

@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> CommandRecorder:
  recorder = CommandRecorder()
  monkeypatch.setattr(external_commands,'run_command',recorder.run_command)
  monkeypatch.setattr(linuxbridge,'bridge_ports',recorder.bridge_ports)
  return recorder

# Transform the topology and attach VM taps (vnet<linkindex>) and container vEth interfaces to the bridges
def get_topology(fname: pathlib.Path, commands: CommandRecorder) -> Box:
  topology = _read.load(str(fname),relative_topo_name=True,user_defaults=[])
  augment.main.transform(topology)
  providers.mark_providers(topology)
  for link in topology.links:                               # libvirt post_start_lab hook changes link bridge names
    if 'bridge' not in link:                                # ... from libvirt networks to Linux bridges
      continue
    link.bridge = f'virbr{link.linkindex}'
    for intf in link.interfaces:
      node = topology.nodes[intf.node]
      port = f'vnet{link.linkindex}' if node.provider == 'libvirt' else f'bni0n{node.id}i{intf.ifindex}'
      commands.ports.setdefault(link.bridge,[]).append(port)
  return topology

@pytest.fixture
def clean_log() -> typing.Iterator[None]:
  log.init_log_system(header=False)
  yield
  log.init_log_system(header=False)

@pytest.fixture
def topology(clean_log: None, commands: CommandRecorder) -> Box:
  return get_topology(TOPOLOGY,commands)

def get_lag_topology(tmp_path: pathlib.Path, commands: CommandRecorder) -> Box:
  fname = tmp_path / 'topology.yml'
  fname.write_text(LAG_TOPOLOGY)
  return get_topology(fname,commands)

# Execute the post-start part of 'netlab up', return True if the lab has been marked as started
def lab_started(topology: Box, monkeypatch: pytest.MonkeyPatch) -> bool:
  status: typing.List[str] = []
  monkeypatch.setattr(up,'lab_status_change',lambda topology,text: status.append(text))
  monkeypatch.setattr(up._status,'is_directory_locked',lambda: False)
  monkeypatch.setattr(up.stats,'update_topo_stats',lambda topology: None)
  steps = [ step for step in up.UP_STEPS if step.name in ('post-start','done') ]
  try:
    _phases.run_steps(steps,['post-start'],argparse.Namespace(),topology)
  except (SystemExit,log.ErrorAbort):
    assert not status
    return False

  return status == ['started']

def test_p2p_port_masks(topology: Box, commands: CommandRecorder) -> None:
  providers.configure_p2p_links(topology)
  assert commands.cmds == [ port_mask(intf) for intf in ('bni0n3i1','vnet3','bni0n3i4','vnet6') ]
  assert not log.pending_errors()

def test_p2p_dry_run(topology: Box, commands: CommandRecorder, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(cli,'is_dry_run',lambda: True)
  providers.configure_p2p_links(topology)
  assert not commands.cmds
  assert not log.pending_errors()

def test_p2p_unmanaged_node(topology: Box, commands: CommandRecorder) -> None:
  topology.nodes.r3.unmanaged = True
  providers.configure_p2p_links(topology)
  assert not commands.cmds
  assert not log.pending_errors()

# A failure on an ordinary link is not fatal, and does not affect the other links
def test_p2p_mask_failure(
      topology: Box,
      commands: CommandRecorder,
      monkeypatch: pytest.MonkeyPatch,
      capsys: pytest.CaptureFixture) -> None:
  commands.fail = [ port_mask('vnet3') ]
  assert lab_started(topology,monkeypatch)
  assert port_mask('bni0n3i4') in commands.cmds
  assert not log.pending_errors()
  assert 'Cannot enable forwarding of layer-2 control-plane protocols' in capsys.readouterr().err

# Do not touch a bridge that does not have exactly two ports (missing bridge, missing endpoint, extra port)
@pytest.mark.parametrize('ports',[ [], ['vnet3'], ['vnet3','bni0n3i1','vnet99'] ])
def test_p2p_port_count(
      topology: Box,
      commands: CommandRecorder,
      capsys: pytest.CaptureFixture,
      ports: typing.List[str]) -> None:
  commands.ports['virbr3'] = ports
  providers.configure_p2p_links(topology)
  assert commands.cmds == [ port_mask('bni0n3i4'), port_mask('vnet6') ]
  assert f'Linux bridge virbr3 has {len(ports)} ports instead of two' in capsys.readouterr().err

# The lab should not start if LACP does not work, but we still have to configure all the other links
def test_lacp_failure(
      tmp_path: pathlib.Path,
      clean_log: None,
      commands: CommandRecorder,
      monkeypatch: pytest.MonkeyPatch) -> None:
  topology = get_lag_topology(tmp_path,commands)
  commands.fail = [ port_mask('vnet3') ]                    # First LAG member
  assert not lab_started(topology,monkeypatch)
  assert port_mask('vnet4') in commands.cmds                # Second LAG member
  assert len([ line for line in log.get_error_log() if 'LACP will not work' in line ]) == 1

@pytest.mark.parametrize('off_nodes,started',[ (['r2','r3'],True), (['r2'],False), ([],False) ])
def test_lacp_off(
      tmp_path: pathlib.Path,
      clean_log: None,
      commands: CommandRecorder,
      monkeypatch: pytest.MonkeyPatch,
      off_nodes: typing.List[str],
      started: bool) -> None:
  topology = get_lag_topology(tmp_path,commands)
  for node in off_nodes:
    for intf in topology.nodes[node].interfaces:
      if intf.type == 'lag':
        intf.lag.lacp = 'off'

  commands.fail = [ port_mask('bni0n2i2') ]
  assert lab_started(topology,monkeypatch) is started
