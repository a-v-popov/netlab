import argparse
import pathlib
import typing

import pytest
import yaml
from box import Box

from netsim import augment, providers
from netsim.cli import up
from netsim.providers.clab import utils as clab_utils
from netsim.providers.libvirt import labops
from netsim.utils import log, templates
from netsim.utils import read as _read

# r2 (libvirt) and r3 (clab) are connected with two P2P links (3 and 6) and a user-specified bridge (7)
TOPOLOGY = pathlib.Path(__file__).parents[2] / 'topology' / 'input' / 'libvirt-clab-complex.yml'

@pytest.fixture
def topology() -> Box:
  log.init_log_system(header=False)
  topology = _read.load(str(TOPOLOGY),relative_topo_name=True,user_defaults=[])
  topology.defaults.netmiko.installed = True
  augment.main.transform(topology)
  augment.config.make_paths_absolute(topology.defaults.paths)
  providers.mark_providers(topology)
  providers.get_provider_module(topology,topology.provider).call('pre_output_transform',topology)
  return topology

def render(topology: Box, provider: str) -> str:
  p_module = providers.get_provider_module(topology,provider)
  p_topology = providers.select_topology(topology,provider)
  return templates.render_template(
            data=p_topology.to_dict() | { 'current_provider': provider },
            j2_file=p_module.get_root_template(),
            extra_path=p_module.get_template_search_path(p_topology))

# Get the Vagrantfile network definitions of a VM (without whitespace and forwarded ports)
def vagrant_networks(vagrantfile: str, node: str) -> typing.List[str]:
  n_text = vagrantfile.split(f'vm_name = "{node}"')[1].split('vm_name = ')[0]
  n_list = [ ''.join(net.split()) for net in n_text.split('.vm.network ')[1:] ]
  return [ net for net in n_list if not net.startswith('"forwarded_port"') ]

def test_clab_links(topology: Box) -> None:
  clab = yaml.safe_load(render(topology,'clab'))['topology']
  endpoints = [ l['endpoints'] for l in clab['links'] ]
  assert ['r3:eth1','host:bni0n3i1'] in endpoints           # VM-to-container P2P links
  assert ['r3:eth4','host:bni0n3i4'] in endpoints
  assert ['r3:eth5','br_ext:bni0n3i5'] in endpoints         # User-specified bridge
  assert ['r3:eth2','h2:eth1'] in endpoints                 # Container-only link
  assert { n for n,data in clab['nodes'].items() if data['kind'] == 'bridge' } == { 'input_1', 'input_5', 'br_ext' }

def test_clab_multilab_ifname(topology: Box) -> None:
  topology.defaults.multilab.id = 17
  providers.get_provider_module(topology,'libvirt').call('pre_output_transform',topology)
  assert 'host:bni17n3i1' in render(topology,'clab')
  assert ':dev=>"bni17n3i1"' in vagrant_networks(render(topology,'libvirt'),'r2')[2]

# netlab has to create all the bridges used by containers, including those shared with VMs
def test_bridge_list(topology: Box) -> None:
  c_topology = providers.select_topology(topology,'clab')
  assert clab_utils.list_bridges(c_topology,'clab') == { 'input_1', 'input_5', 'br_ext' }

def test_vagrant_links(topology: Box) -> None:
  lan, tunnel, p2p, p2p_tc, bridge = vagrant_networks(render(topology,'libvirt'),'r2')
  for net,brname in ((lan,'input_1'),(bridge,'br_ext')):
    assert net.startswith(f':public_network,:type=>"bridge",:mode=>"bridge",:dev=>"{brname}"')
  assert ':libvirt__tunnel_type=>"udp"' in tunnel
  assert p2p.startswith(':public_network,:mode=>"passthrough",:dev=>"bni0n3i1"')
  assert p2p_tc.startswith(':public_network,:mode=>"passthrough",:dev=>"bni0n3i4"')
  for net in (lan,tunnel,p2p,p2p_tc,bridge):                # Trust VM receive filters only on P2P links
    assert (':libvirt__trust_guest_rx_filters=>true' in net) == (net in (p2p,p2p_tc))

# Containers create the interfaces used by VMs, but need the libvirt management network
def test_start_order(topology: Box, monkeypatch: pytest.MonkeyPatch) -> None:
  steps: typing.List[str] = []
  def record(step: str) -> typing.Callable:
    return lambda topology,pname,sname: steps.append(f'{sname or pname} {step}')

  monkeypatch.setattr(up,'recreate_secondary_config',lambda topology,pname,sname: steps.append(f'{sname} config'))
  monkeypatch.setattr(up,'PROVIDER_STEPS',[ s._replace(action=record(s.phases[0])) for s in up.PROVIDER_STEPS ])
  args = argparse.Namespace(phases=up.PROVIDER_PHASES)
  up.start_providers(args,topology)
  assert steps == [
    'libvirt pre-start',
    'clab config', 'clab pre-start', 'clab start', 'clab post-start',
    'libvirt start', 'libvirt post-start' ]

  steps.clear()
  topology.libvirt.pop('providers')
  up.start_providers(args,topology)
  assert steps == [ 'libvirt pre-start', 'libvirt start', 'libvirt post-start' ]

# MACVTAP interfaces drop multicasts unless told otherwise. Their names have to be found in sysfs
def test_macvtap_multicast(topology: Box, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
  cmds: typing.List[str] = []
  monkeypatch.setattr(labops.external_commands,'run_command',lambda cmd,**kwargs: cmds.append(' '.join(cmd)) or True)
  monkeypatch.setattr(labops.pathlib,'Path',lambda path: tmp_path / path.split('/')[-1])
  (tmp_path / 'bni0n3i1' / 'upper_macvtap0').mkdir(parents=True)
  (tmp_path / 'bni0n3i4').mkdir()                           # The second link has no MACVTAP interface

  labops.enable_macvtap_multicast(topology.links[2])
  assert cmds == [ 'sudo ip link set dev macvtap0 allmulticast on' ]
  assert not log.pending_errors()

  labops.enable_macvtap_multicast(topology.links[5])
  assert len(cmds) == 1
  assert log.pending_errors()
  log.init_log_system(header=False)
