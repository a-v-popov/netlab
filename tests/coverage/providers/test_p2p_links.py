import argparse
import pathlib
import typing

import pytest
from box import Box

from netsim import augment, providers
from netsim.cli import _phases, external_commands, up
from netsim.utils import log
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

DOMIFLIST = '''
 Interface   Type      Source            Model    MAC
---------------------------------------------------------------------
 vnet1       network   vagrant-libvirt   virtio   52:54:00:00:00:01
 vnet3       network   input_3           virtio   52:54:00:00:00:03
 vnet4       network   input_4           virtio   52:54:00:00:00:04
 vnet6       network   input_6           virtio   52:54:00:00:00:06
'''

def port_mask(intf: str) -> str:
  return f'sudo ip link set dev {intf} type bridge_slave group_fwd_mask 0xfffd'

class CommandRecorder:
  def __init__(self) -> None:
    self.cmds: typing.List[str] = []                        # Commands executed so far
    self.fail: typing.List[str] = []                        # Commands that should fail
    self.domiflist: typing.Union[str,bool] = DOMIFLIST

  def run_command(self, cmd: typing.Union[str,list], **kwargs: typing.Any) -> typing.Union[str,bool]:
    if isinstance(cmd,list):
      cmd = ' '.join(cmd)
    if cmd.startswith('virsh domiflist'):
      return self.domiflist

    self.cmds.append(cmd)
    return cmd not in self.fail

@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> CommandRecorder:
  recorder = CommandRecorder()
  monkeypatch.setattr(external_commands,'run_command',recorder.run_command)
  return recorder

def get_topology(fname: pathlib.Path) -> Box:
  topology = _read.load(str(fname),relative_topo_name=True,user_defaults=[])
  augment.main.transform(topology)
  providers.mark_providers(topology)
  for link in topology.links:                               # libvirt post_start_lab hook changes link bridge names
    if 'bridge' in link:                                    # ... from libvirt networks to Linux bridges
      link.bridge = f'virbr{link.linkindex}'
  return topology

@pytest.fixture
def clean_log() -> typing.Iterator[None]:
  log.init_log_system(header=False)
  yield
  log.init_log_system(header=False)

@pytest.fixture
def topology(clean_log: None) -> Box:
  return get_topology(TOPOLOGY)

def get_lag_topology(tmp_path: pathlib.Path) -> Box:
  fname = tmp_path / 'topology.yml'
  fname.write_text(LAG_TOPOLOGY)
  return get_topology(fname)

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
  assert commands.cmds == [ port_mask(intf) for intf in ('vnet3','bni0n3i1','vnet6','bni0n3i4') ]
  assert not log.pending_errors()

# Device quirks (for example, Junos unit 0) can change interface names in node data
def test_p2p_renamed_node_interface(topology: Box, commands: CommandRecorder) -> None:
  for intf in topology.nodes.r2.interfaces:
    intf.ifname += '.0'

  providers.configure_p2p_links(topology)
  assert port_mask('vnet3') in commands.cmds
  assert port_mask('vnet6') in commands.cmds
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

@pytest.mark.parametrize('domiflist',[ DOMIFLIST.replace('input_','other_'), False ])
def test_p2p_missing_tap(topology: Box, commands: CommandRecorder, domiflist: typing.Union[str,bool]) -> None:
  commands.domiflist = domiflist
  providers.configure_p2p_links(topology)
  assert not commands.cmds

# The lab should not start if LACP does not work, but we still have to configure all the other links
def test_lacp_failure(
      tmp_path: pathlib.Path,
      clean_log: None,
      commands: CommandRecorder,
      monkeypatch: pytest.MonkeyPatch) -> None:
  topology = get_lag_topology(tmp_path)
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
  topology = get_lag_topology(tmp_path)
  for node in off_nodes:
    for intf in topology.nodes[node].interfaces:
      if intf.type == 'lag':
        intf.lag.lacp = 'off'

  commands.fail = [ port_mask('bni0n2i2') ]
  assert lab_started(topology,monkeypatch) is started
